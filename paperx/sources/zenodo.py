"""Zenodo -- CERN's all-discipline open repository.

Read access to Zenodo's REST API needs no key; an access token only raises the
rate ceiling and unlocks restricted records. So the token here is optional by
design: 'search' must work on a bare install.

Ported from paper-search-mcp with the usual three changes. 'download_pdf' and
'read_paper' are gone, and with them '_extract_record_id' and '_find_pdf_url',
which only served them -- the record's file links are already surfaced through
''Paper.pdf_url' for the fetch layer.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from ..core.model import Paper
from .base import BaseSource, get_env, parse_year_range

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ES_FIELD_RE = re.compile(r"(?:^|\s)[A-Za-z_][A-Za-z0-9_.-]*:")
_ES_BOOL_RE = re.compile(r"(?:^|\s)(AND|OR|NOT)(?:\s|$)")
_ES_SYNTAX_RE = re.compile(r'["()\[\]]|(?:^|\s)[+-]\S')


class ZenodoSearcher(BaseSource):
    """Search Zenodo's public record index."""

    name = "zenodo"
    BASE_URL = "https://zenodo.org/api"
    ACCEPT = "application/json"

    #: Zenodo caps a page at 10k records; past a few hundred nobody is reading.
    MAX_RESULTS = 200

    def __init__(
        self,
        access_token: Optional[str] = None,
        *,
        registry: Any = None,
        session: Any = None,
    ) -> None:
        super().__init__(registry=registry, session=session)
        self.access_token = (access_token or get_env("ZENODO_ACCESS_TOKEN", "")).strip()
        if self.access_token:
            self.session.headers.update({"Authorization": f"Bearer {self.access_token}"})
            logger.info("Zenodo: using an access token for authenticated requests.")
        else:
            logger.debug("Zenodo: no access token; using the public API.")

    @classmethod
    def _build_search_query(cls, query: str) -> str:
        """Join plain multi-word prose with AND while preserving Elasticsearch syntax."""
        normalized = " ".join((query or "").split())
        if not normalized:
            return ""
        if (
            _ES_FIELD_RE.search(normalized)
            or _ES_BOOL_RE.search(normalized)
            or _ES_SYNTAX_RE.search(normalized)
        ):
            return normalized
        if " " in normalized:
            return " AND ".join(normalized.split())
        return normalized

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search Zenodo records.

        Args:
            query: Free-text or Elasticsearch query string.
            limit: 1-200 records.
            **kwargs: 'type' (default 'publication'), 'subtype', 'access_right',
                'year', 'sort' (default 'bestmatch').

        Raises:
            requests.RequestException: on transport or HTTP failure.
        """
        wanted = max(1, min(int(limit), self.MAX_RESULTS))
        built_query = self._build_search_query(query)
        params: dict[str, Any] = {
            "q": built_query,
            "size": wanted,
            "sort": kwargs.get("sort", "bestmatch"),
        }
        record_type = kwargs.get("type", "publication")
        if record_type:
            params["type"] = record_type
        for key in ("subtype", "access_right"):
            if kwargs.get(key):
                params[key] = kwargs[key]
        year_range = parse_year_range(kwargs.get("year"))
        if year_range is not None:
            lo = f"{year_range.start:04d}-01-01" if year_range.start is not None else "*"
            hi = f"{year_range.end:04d}-12-31" if year_range.end is not None else "*"
            clause = f"publication_date:[{lo} TO {hi}]"
            params["q"] = f"({built_query}) AND {clause}" if built_query else clause

        response = self._get_retrying("/records", params=params, timeout=20)
        self._raise_for_status(response)
        data = response.json()

        papers: list[Paper] = []
        for hit in data.get("hits", {}).get("hits", []):
            paper = self._parse_record(hit)
            if paper is not None:
                papers.append(paper)
            if len(papers) >= wanted:
                break
        return papers

    def _parse_record(self, hit: dict[str, Any]) -> Optional[Paper]:
        """Convert a Zenodo API hit into a Paper. None if it has no title."""
        try:
            meta = hit.get("metadata", {}) or {}
            record_id = str(hit.get("id", "") or "")
            doi = hit.get("doi", "") or meta.get("doi", "") or ""

            title = str(meta.get("title", "") or "").strip()
            if not title:
                return None

            authors = []
            for creator in meta.get("creators", []) or []:
                if not isinstance(creator, dict):
                    continue
                name = creator.get("name", "") or (
                    f"{creator.get('given_name', '')} {creator.get('family_name', '')}".strip()
                )
                if name:
                    authors.append(name)

            # Zenodo descriptions are HTML. Minimal tag strip -- the parse
            # layer owns real HTML handling. Upstream left the whitespace runs
            # that adjacent tags produce; collapsing them is a one-liner and
            # keeps the abstract readable.
            abstract = _WS_RE.sub(" ", _TAG_RE.sub(" ", str(meta.get("description") or ""))).strip()

            published_date = None
            pub_date = str(meta.get("publication_date") or "")
            if pub_date:
                try:
                    published_date = datetime.fromisoformat(pub_date[:10])
                except ValueError:
                    try:
                        published_date = datetime(int(pub_date[:4]), 1, 1)
                    except (TypeError, ValueError):
                        logger.debug("Zenodo: unparseable publication date %r", pub_date)

            pdf_url = ""
            for entry in hit.get("files", []) or []:
                if isinstance(entry, dict) and str(entry.get("key", "")).lower().endswith(".pdf"):
                    links = entry.get("links", {}) or {}
                    pdf_url = links.get("self", "") or links.get("download", "") or ""
                    break

            record_url = (hit.get("links", {}) or {}).get(
                "html", f"https://zenodo.org/record/{record_id}"
            )

            return Paper(
                paper_id=f"zenodo:{record_id}",
                title=title,
                authors=authors,
                abstract=abstract,
                doi=doi,
                published_date=published_date,
                pdf_url=pdf_url,
                url=record_url,
                source=self.name,
                extra={"zenodo_id": record_id},
            )
        except Exception as exc:
            logger.debug("Zenodo: failed to parse record %s: %s", hit.get("id"), exc)
            return None
