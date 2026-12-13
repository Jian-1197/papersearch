"""Crossref -- the metadata backbone, and the search backend for ACM.

Ported from paper-search-mcp. Changes: imports point at paperx.core, the
per-connector 429/2s sleep is gone (the host gate paces api.crossref.org for
both this connector and ACM), and download_pdf/read_paper are gone -- Crossref
never hosted files, it merely pointed at DOIs.

The one behaviour kept verbatim is NON_PAPER_TYPES: Crossref indexes peer
reviews and figure components as first-class works, and a generic paper search
that returns "Review of: ..." rows is worse than useless.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional
from urllib.parse import quote

from .. import __version__
from ..core.dates import parse_date_parts
from ..core.env import get_env
from ..core.model import AuthorName, BiblioMeta, Paper, PreprintInfo, clean_markup_text
from .base import BaseSource, parse_year_range

logger = logging.getLogger(__name__)

_CROSSREF_PUB_TYPES: dict[str, str] = {
    "proceedings-article": "inproceedings",
    "journal-article": "article",
    "posted-content": "preprint",
    "book-chapter": "incollection",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "dissertation": "phdthesis",
    "report": "techreport",
}


class CrossRefSearcher(BaseSource):
    """Searcher for the Crossref REST API."""

    name = "crossref"
    BASE_URL = "https://api.crossref.org"

    #: Crossref's etiquette asks for a contact address in the User-Agent; that
    #: string is what puts us in the "polite" pool instead of the shared one.
    DEFAULT_MAILTO = "paperx@example.org"
    USER_AGENT = f"paperx/{__version__} (mailto:{DEFAULT_MAILTO})"
    ACCEPT = "application/json"

    def __init__(
        self,
        email: Optional[str] = None,
        *,
        registry: Any = None,
        session: Any = None,
    ) -> None:
        self.email = (
            email if email is not None else get_env("CROSSREF_EMAIL", "")
        ).strip() or self.DEFAULT_MAILTO
        self.USER_AGENT = f"paperx/{__version__} (mailto:{self.email})"
        super().__init__(registry=registry, session=session)

    #: Only types that unambiguously describe a review artifact or a piece of
    #: another work. Datasets, reports and standards remain valid citable
    #: research outputs and must not be hidden by a generic paper search.
    NON_PAPER_TYPES = frozenset(
        {
            "peer-review",
            "peer-review-material",
            "component",
            "report-component",
            "figure",
        }
    )

    #: Crossref's max is 1000 rows; nobody wants 1000 by default.
    MAX_ROWS = 1000
    #: Crossref returns many 'component' / 'peer-review' hits near the top of
    #: academic queries; over-fetch in a single request so client-side filtering
    #: does not silently truncate small limits to zero.
    OVERFETCH_FACTOR = 4
    MIN_OVERFETCH_ROWS = 12

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search Crossref works.

        Args:
            query: Free-text query.
            limit: Maximum records to return.
            **kwargs: 'filter', 'sort' and 'order' are passed through as
                Crossref API parameters -- notably 'filter' is how ACM narrows
                this search to its own DOI prefix.

        Raises:
            requests.RequestException: on transport failure or a non-2xx
                response. An empty list means Crossref answered with no hits.
        """
        wanted = self._clamp_limit(limit, self.MAX_ROWS)
        rows = min(max(wanted * self.OVERFETCH_FACTOR, self.MIN_OVERFETCH_ROWS), self.MAX_ROWS)
        params: dict[str, Any] = {
            "query": query,
            "rows": rows,
            "sort": kwargs.get("sort", "relevance"),
            "order": kwargs.get("order", "desc"),
            "mailto": self.email,
        }
        filters: list[str] = []
        if kwargs.get("filter"):
            cleaned_filter = str(kwargs["filter"]).strip().strip(",").strip()
            if cleaned_filter:
                filters.append(cleaned_filter)
        year_range = parse_year_range(kwargs.get("year"))
        if year_range is not None:
            if year_range.start is not None:
                filters.append(f"from-pub-date:{year_range.start:04d}-01-01")
            if year_range.end is not None:
                filters.append(f"until-pub-date:{year_range.end:04d}-12-31")
        if filters:
            params["filter"] = ",".join(f for f in filters if f)

        response = self._get_retrying("/works", params=params)
        self._raise_for_status(response)
        data = response.json()

        papers: list[Paper] = []
        for item in data.get("message", {}).get("items", []):
            try:
                paper = self._parse_crossref_item(item)
            except Exception as exc:  # one bad record must not lose the page
                logger.warning("Error parsing Crossref item: %s", exc)
                continue
            if paper is not None:
                papers.append(paper)
            if len(papers) >= wanted:
                break
        return papers

    def get_paper_by_doi(self, doi: str) -> Optional[Paper]:
        """Look up a single work by DOI.

        Returns None when Crossref does not know the DOI. Transport failures
        still raise -- "not found" and "could not ask" are different answers.
        """
        response = self._get_retrying(
            f"/works/{quote(doi.strip(), safe='/')}", params={"mailto": self.email}
        )
        if response.status_code == 404:
            logger.info("DOI not found in Crossref: %s", doi)
            return None
        self._raise_for_status(response)
        return self._parse_crossref_item(response.json().get("message", {}))

    # -- parsing ----------------------------------------------------------

    def _parse_crossref_item(self, item: dict[str, Any]) -> Optional[Paper]:
        """Map one Crossref work to a Paper, or None for non-paper types."""
        item_type = str(item.get("type") or "").strip().lower()
        if item_type in self.NON_PAPER_TYPES:
            logger.debug(
                "Filtering out non-paper Crossref item (type=%s, DOI=%s)",
                item_type,
                item.get("DOI", "unknown"),
            )
            return None

        doi = item.get("DOI", "") or ""
        title = clean_markup_text(self._extract_title(item))
        if not title:
            return None
        authors, structured_authors = self._extract_authors_with_structure(item)
        abstract = clean_markup_text(item.get("abstract", "") or "")

        published_date = None
        published_date_str = ""
        for date_field in ("published", "issued", "created"):
            dt, raw_str = self._extract_date_info(item, date_field)
            if dt is not None:
                published_date = dt
                published_date_str = raw_str
                break
        # Upstream defaulted a missing date to 1970-01-01, which is a lie that
        # sorts as a real year. None is the honest value.
        url = item.get("URL", "") or (f"https://doi.org/{doi}" if doi else "")

        subjects = item.get("subject", [])
        keywords = list(subjects) if isinstance(subjects, list) else []

        citations = item.get("is-referenced-by-count")
        if isinstance(citations, bool) or not isinstance(citations, int):
            citations = 0

        raw_ref_count = item.get("reference-count")
        if isinstance(raw_ref_count, bool) or not isinstance(raw_ref_count, int):
            raw_ref_count = item.get("references-count")
        reference_count = (
            max(0, raw_ref_count)
            if isinstance(raw_ref_count, int) and not isinstance(raw_ref_count, bool)
            else None
        )

        container_title = clean_markup_text(self._extract_container_title(item))
        event = item.get("event")
        event_name = str(event.get("name", "")).strip() if isinstance(event, dict) else ""
        article_number = str(item.get("article-number") or "").strip()
        relations = self._extract_relations(item)
        pub_type = _CROSSREF_PUB_TYPES.get(item_type, "misc")
        venue = container_title or event_name

        return Paper(
            paper_id=doi,
            title=title,
            authors=authors,
            abstract=abstract,
            doi=doi,
            published_date=published_date,
            pdf_url=self._extract_pdf_url(item),
            url=url,
            venue=venue,
            source=self.name,
            categories=[item.get("type", "")] if item.get("type") else [],
            keywords=keywords,
            citations=citations,
            reference_count=reference_count,
            structured_authors=structured_authors,
            biblio=BiblioMeta(
                publisher=item.get("publisher", ""),
                container_title=container_title,
                volume=item.get("volume", ""),
                issue=item.get("issue", ""),
                pages=item.get("page", ""),
                issn=item.get("ISSN", []),
                isbn=item.get("ISBN", []),
                crossref_type=item.get("type", ""),
                pub_type=pub_type,
                published_date_str=published_date_str,
                event=event_name,
                article_number=article_number,
            ),
            preprint=PreprintInfo(relations=relations),
            extra={
                "member": item.get("member", ""),
                "prefix": item.get("prefix", ""),
            },
        )

    @staticmethod
    def _extract_title(item: dict[str, Any]) -> str:
        titles = item.get("title", [])
        if isinstance(titles, list) and titles:
            return str(titles[0]).strip()
        return str(titles).strip() if titles else ""

    @classmethod
    def _extract_authors(cls, item: dict[str, Any]) -> list[str]:
        authors, _structured = cls._extract_authors_with_structure(item)
        return authors

    @staticmethod
    def _extract_authors_with_structure(
        item: dict[str, Any],
    ) -> tuple[list[str], list[AuthorName]]:
        authors: list[str] = []
        structured: list[AuthorName] = []
        for author in item.get("author", []) or []:
            if not isinstance(author, dict):
                continue
            given = str(author.get("given") or "").strip()
            family = str(author.get("family") or "").strip()
            org_name = str(author.get("name") or "").strip()
            if given and family:
                authors.append(f"{given} {family}")
                structured.append(AuthorName(first_name=given, last_name=family))
            elif family:
                authors.append(family)
                structured.append(AuthorName(last_name=family))
            elif given:
                authors.append(given)
                structured.append(AuthorName(first_name=given))
            elif org_name:
                authors.append(org_name)
                structured.append(AuthorName(name=org_name))
        return authors, structured

    @classmethod
    def _extract_date(cls, item: dict[str, Any], date_field: str) -> Optional[datetime]:
        dt, _raw = cls._extract_date_info(item, date_field)
        return dt

    @staticmethod
    def _extract_date_info(item: dict[str, Any], date_field: str) -> tuple[Optional[datetime], str]:
        date_parts = (item.get(date_field) or {}).get("date-parts") or []
        return parse_date_parts(date_parts)

    @staticmethod
    def _extract_container_title(item: dict[str, Any]) -> str:
        container_titles = item.get("container-title", [])
        if isinstance(container_titles, list) and container_titles:
            return str(container_titles[0])
        return str(container_titles) if container_titles else ""

    @staticmethod
    def _extract_relations(item: dict[str, Any]) -> dict[str, list[str]]:
        """Extract Crossref relation links (e.g. has-preprint / is-preprint-of)."""
        raw = item.get("relation")
        if not isinstance(raw, dict):
            return {}
        out: dict[str, list[str]] = {}
        for rel_name, entries in raw.items():
            if not isinstance(entries, list):
                continue
            ids = [
                str(entry.get("id") or "").strip()
                for entry in entries
                if isinstance(entry, dict) and entry.get("id")
            ]
            if ids:
                out[str(rel_name)] = ids
        return out

    @staticmethod
    def _extract_pdf_url(item: dict[str, Any]) -> str:
        resource = item.get("resource") or {}
        primary = resource.get("primary") or {}
        primary_url = primary.get("URL", "") or ""
        if primary_url.lower().endswith(".pdf"):
            return primary_url
        for link in item.get("link", []) or []:
            if isinstance(link, dict) and "pdf" in str(link.get("content-type", "")).lower():
                return link.get("URL", "") or ""
        return ""
