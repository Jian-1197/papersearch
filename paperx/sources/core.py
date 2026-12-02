"""CORE -- the largest aggregation of open-access repository content.

Read access needs an API key, but the key is optional here in the sense that
matters: 'search' runs without one (a reduced-quota anonymous tier) and simply
gets better with one. A missing key must never be a hard failure, which is what
upstream's 'logger.warning' already implied.

Ported from paper-search-mcp. The retry policy is preserved because it encodes
real API behaviour, but the sleeps now come from 'backoff_delay' in core and
the request itself goes through the shared host gate:

* 429/5xx -> exponential retry (2 s, 4 s, 8 s capped), 3 attempts
* 401/403 *with* a key -> retry once without it. A stale or revoked key must
  not turn a working anonymous search into an error.

download_pdf / read_paper / _get_paper_details are gone.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
import threading
from typing import Any, Iterator, Optional

import requests

from ..core.dates import parse_publication_date
from ..core.http import without_session_auth
from ..core.ids import extract_doi, parse_core
from ..core.model import ExternalIds, Paper
from ..core.quota import scope_fingerprint
from .base import BaseSource, get_env, parse_year_range

logger = logging.getLogger(__name__)


class CORESearcher(BaseSource):
    """Searcher for CORE's v3 works API."""

    name = "core"
    BASE_URL = "https://api.core.ac.uk/v3"
    ACCEPT = "application/json"
    KEY_OPTIONAL = True

    MAX_LIMIT = 100
    MAX_ATTEMPTS = 3
    RETRYABLE_STATUS_CODES = frozenset((429, 500, 502, 503, 504))
    BACKOFF_INITIAL = 2.0
    BACKOFF_MAXIMUM = 8.0

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        registry: Any = None,
        session: Any = None,
    ) -> None:
        self.api_key = (api_key if api_key is not None else get_env("CORE_API_KEY", "")).strip()
        self._anon_local = threading.local()
        super().__init__(registry=registry, session=session)
        if self.api_key:
            self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})
        else:
            logger.debug("No CORE API key; using the reduced-quota anonymous tier.")

    def _quota_scope(self) -> str:
        if getattr(self._anon_local, "active", False):
            return scope_fingerprint("")
        return super()._quota_scope()

    @contextmanager
    def _anonymous_override(self) -> Iterator[None]:
        prev_active = getattr(self._anon_local, "active", False)
        self._anon_local.active = True
        try:
            with without_session_auth(self.session):
                yield
        finally:
            self._anon_local.active = prev_active

    # -- search -----------------------------------------------------------

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search CORE works.

        Args:
            query: Search query.
            limit: Maximum records to return, clamped to 100.
            **kwargs: 'year', 'language', 'repository', 'has_fulltext', plus
                'publishedAfter' / 'publishedBefore' / 'doi' / 'issn' / 'isbn'.

        Raises:
            requests.RequestException: when every attempt failed.
        """
        wanted = self._clamp_limit(limit, self.MAX_LIMIT)
        base_query = (query or "").strip()
        year_range = parse_year_range(kwargs.get("year"))
        effective_query = base_query
        if year_range is not None:
            if year_range.is_single:
                clause = f"yearPublished:{year_range.start:04d}"
            else:
                parts: list[str] = []
                if year_range.start is not None:
                    parts.append(f"yearPublished>={year_range.start:04d}")
                if year_range.end is not None:
                    parts.append(f"yearPublished<={year_range.end:04d}")
                clause = " AND ".join(parts)
            effective_query = f"({base_query}) AND {clause}" if base_query else clause

        params: dict[str, Any] = {"q": effective_query, "limit": wanted, "offset": 0}
        for key in ("language", "repository"):
            if kwargs.get(key):
                params[key] = kwargs[key]
        if "has_fulltext" in kwargs:
            params["has_fulltext"] = str(kwargs["has_fulltext"]).lower()
        for key in ("publishedAfter", "publishedBefore", "doi", "issn", "isbn"):
            if key in kwargs:
                params[key] = kwargs[key]

        data = self._request_works(params)

        papers: list[Paper] = []
        for item in data.get("results", []):
            try:
                paper = self._parse_item(item)
            except Exception as exc:
                logger.warning("Error parsing CORE item: %s", exc)
                continue
            if paper is not None:
                papers.append(paper)
            if len(papers) >= wanted:
                break
        return papers

    def get_paper_by_id(self, identifier: str) -> Optional[Paper]:
        """Look up a single CORE work by 'core:<id>', URL, or numeric ID."""
        raw = (identifier or "").strip()
        if not raw:
            return None
        parsed = parse_core(raw)
        core_id = parsed.value if parsed is not None else (raw if raw.isdigit() else "")
        if not core_id:
            return None
        data = self._request_json(f"/works/{core_id}", allow_404=True)
        if not isinstance(data, dict) or not data:
            return None
        return self._parse_item(data)

    def _build_http_error(self, response: requests.Response) -> requests.HTTPError:
        if response.status_code == 400:
            return super()._build_http_error(response)
        return requests.HTTPError(self._describe_failure(response), response=response)

    def _request_json(
        self,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        allow_404: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Fetch a CORE JSON endpoint with retries and anonymous fallback on 401/403."""
        response = self._get_retrying(path, params=params)
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code in {401, 403} and self.api_key:
            # A rejected key must not turn a working anonymous search into a
            # hard failure, so fall back once without it. Authorization must
            # leave session.headers for the duration of the anonymous retry.
            logger.warning(
                "CORE rejected the API key (status=%s); retrying anonymously once.",
                response.status_code,
            )
            with self._anonymous_override():
                response = self._get_retrying(path, params=params)
                if allow_404 and response.status_code == 404:
                    return None
                self._raise_for_status(response)
                return response.json()
        self._raise_for_status(response)
        return response.json()

    def _request_works(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch /search/works through BaseSource retries, with anonymous fallback on 401/403."""
        return self._request_json("/search/works", params=params) or {}

    def _describe_failure(self, response: Any) -> str:
        """Explain a CORE failure in terms of what the caller can do about it.

        CORE's anonymous tier allows only a handful of requests per minute and
        answers excess traffic with a bare 429 (no Retry-After). Reporting
        "HTTP 429" makes that look like a bug in this client, when the fix is
        either to slow down or to configure a key.
        """
        code = response.status_code
        if code == 429:
            using_key = bool(self.api_key and not getattr(self._anon_local, "active", False))
            if using_key:
                return (
                    "CORE rate limit hit (HTTP 429) despite an API key; "
                    "lower the request rate or check the key's quota"
                )
            return (
                "CORE rate limit hit (HTTP 429) on the anonymous tier, which "
                "allows only a few requests per minute. Set CORE_API_KEY for a "
                "higher quota, or search fewer sources at once"
            )
        if code in (401, 403):
            return (
                f"CORE rejected the request (HTTP {code}); "
                "the API key is missing, invalid, or lacks access"
            )
        return f"CORE returned HTTP {code}"

    # -- parsing ----------------------------------------------------------

    def _parse_item(self, item: dict[str, Any]) -> Optional[Paper]:
        """Map one CORE work to a Paper."""
        core_id = item.get("id", "")
        if not core_id:
            return None

        title = (item.get("title", "") or "").strip()
        if not title:
            return None

        authors: list[str] = []
        for author in item.get("authors", []) or []:
            if isinstance(author, dict):
                name = author.get("name", "")
                if name:
                    authors.append(name)
            elif isinstance(author, str):
                authors.append(author)

        abstract = item.get("abstract", "") or ""
        doi = item.get("doi", "")
        if not doi and abstract:
            doi = extract_doi(abstract)

        pub_date, _ = parse_publication_date(
            item.get("publishedDate"),
            year_hint=item.get("yearPublished"),
        )

        url = item.get("url", "")
        if not url and doi:
            url = f"https://doi.org/{doi}"

        pdf_url = ""
        download_url = item.get("downloadUrl")
        if isinstance(download_url, str) and download_url.lower().endswith(".pdf"):
            pdf_url = download_url
        else:
            for full_text_url in item.get("fullTextUrls", []) or []:
                if isinstance(full_text_url, str) and full_text_url.lower().endswith(".pdf"):
                    pdf_url = full_text_url
                    break

        categories: list[str] = []
        for subject in item.get("subjects", []) or []:
            if isinstance(subject, dict) and subject.get("name"):
                categories.append(subject["name"])
            elif isinstance(subject, str):
                categories.append(subject)

        keywords: list[str] = []
        for tag in item.get("tags", []) or []:
            if isinstance(tag, dict) and tag.get("name"):
                keywords.append(tag["name"])
            elif isinstance(tag, str):
                keywords.append(tag)

        repository = item.get("repository", {})
        repository_name = repository.get("name", "") if isinstance(repository, dict) else ""

        core_str = str(core_id)
        return Paper(
            paper_id=f"core:{core_str}",
            title=title,
            authors=authors,
            abstract=abstract,
            url=url,
            pdf_url=pdf_url,
            published_date=pub_date,
            source=self.name,
            categories=categories[:10],
            keywords=keywords[:10],
            doi=doi,
            citations=item.get("citationCount") or 0,
            repository=repository_name,
            external_ids=ExternalIds(core_id=core_str),
            extra={
                "language": item.get("language", ""),
                "download_count": item.get("downloadCount", 0),
            },
        )
