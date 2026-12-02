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

import logging
from datetime import datetime
from typing import Any, Optional

import requests

from ..core.http import classify_rate_limit
from ..core.ids import extract_doi
from ..core.model import Paper
from ..core.ratelimit import backoff_delay
from .base import BaseSource, get_env, parse_year_range

logger = logging.getLogger(__name__)


class CORESearcher(BaseSource):
    """Searcher for CORE's v3 works API."""

    name = "core"
    BASE_URL = "https://api.core.ac.uk/v3"
    ACCEPT = "application/json"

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
        super().__init__(registry=registry, session=session)
        if self.api_key:
            self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})
        else:
            logger.debug("No CORE API key; using the reduced-quota anonymous tier.")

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
        wanted = max(1, min(int(limit), self.MAX_LIMIT))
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

    def _request_works(self, params: dict[str, Any]) -> dict[str, Any]:
        """Fetch /search/works, retrying the statuses CORE documents as transient."""
        last_error: Optional[Exception] = None
        for attempt in range(self.MAX_ATTEMPTS):
            if self._is_cancelled():
                break
            try:
                response = self._get("/search/works", params=params)
            except requests.RequestException as exc:
                last_error = exc
                if self._is_cancelled():
                    break
                if attempt < self.MAX_ATTEMPTS - 1:
                    if not self._sleep_with_budget(
                        backoff_delay(
                            attempt,
                            initial=self.BACKOFF_INITIAL,
                            maximum=self.BACKOFF_MAXIMUM,
                            jitter=self.BACKOFF_JITTER,
                        )
                    ):
                        break
                continue

            if response.status_code in self.RETRYABLE_STATUS_CODES:
                if response.status_code == 429:
                    quota = classify_rate_limit(response)
                    if quota is not None:
                        self._record_quota(quota)
                        raise quota from None
                # CORE's anonymous tier allows roughly 3-4 requests per
                # minute and answers excess traffic with a bare 429 (no
                # Retry-After), so the backoff below is usually too short to
                # succeed. Retrying once is still kept -- a burst that clears
                # within a couple of seconds is a real case, and the
                # alternative (failing the whole source on the first 429)
                # costs the caller a result column. The message explains the
                # quota so the user knows why it may fail anyway.
                last_error = requests.HTTPError(
                    self._describe_failure(response), response=response
                )
                if attempt < self.MAX_ATTEMPTS - 1:
                    if not self._sleep_with_budget(
                        backoff_delay(
                            attempt,
                            initial=self.BACKOFF_INITIAL,
                            maximum=self.BACKOFF_MAXIMUM,
                            jitter=self.BACKOFF_JITTER,
                        )
                    ):
                        break
                continue

            if response.status_code in {401, 403} and self.api_key:
                # A rejected key must not turn a working anonymous search into
                # a hard failure, so fall back once without it. A per-call
                # 'headers=' argument cannot do this: requests merges session
                # headers with per-call ones, so Authorization has to leave the
                # session for the duration of the retry.
                logger.warning(
                    "CORE rejected the API key (status=%s); retrying anonymously once.",
                    response.status_code,
                )
                rejected = self.session.headers.pop("Authorization", None)
                try:
                    response = self._get("/search/works", params=params)
                finally:
                    if rejected is not None:
                        self.session.headers["Authorization"] = rejected

            self._raise_for_status(response)
            self._record_http_success()
            return response.json()

        if self._is_cancelled():
            raise requests.Timeout(f"{self.name} exceeded search timeout budget") from last_error
        if last_error is not None:
            raise last_error
        raise requests.RequestException("CORE search failed after repeated attempts")

    def _describe_failure(self, response: Any) -> str:
        """Explain a CORE failure in terms of what the caller can do about it.

        CORE's anonymous tier allows only a handful of requests per minute and
        answers excess traffic with a bare 429 (no Retry-After). Reporting
        "HTTP 429" makes that look like a bug in this client, when the fix is
        either to slow down or to configure a key.
        """
        code = response.status_code
        if code == 429:
            if self.api_key:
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

        pub_date = None
        published_date = item.get("publishedDate")
        if published_date:
            published_date = str(published_date)
            try:
                if "T" in published_date:
                    pub_date = datetime.fromisoformat(published_date.replace("Z", "+00:00"))
                else:
                    pub_date = datetime.strptime(published_date, "%Y-%m-%d")
            except ValueError:
                year = published_date[:4]
                if year.isdigit():
                    pub_date = datetime(int(year), 1, 1)
        if pub_date is None:
            year_pub = item.get("yearPublished")
            if isinstance(year_pub, int) and not isinstance(year_pub, bool) and 1 <= year_pub <= 9999:
                pub_date = datetime(year_pub, 1, 1)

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

        return Paper(
            paper_id=str(core_id),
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
            extra={
                "repository": repository_name,
                "language": item.get("language", ""),
                "download_count": item.get("downloadCount", 0),
            },
        )
