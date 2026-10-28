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

from .. import __version__
from ..core.model import Paper
from .base import BaseSource, get_env

logger = logging.getLogger(__name__)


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
            email if email is not None else get_env("UNPAYWALL_EMAIL", "")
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
        rows = max(1, min(int(limit), self.MAX_ROWS))
        params: dict[str, Any] = {
            "query": query,
            "rows": rows,
            "sort": kwargs.get("sort", "relevance"),
            "order": kwargs.get("order", "desc"),
            "mailto": self.email,
        }
        if kwargs.get("filter"):
            params["filter"] = kwargs["filter"]

        response = self._get_retrying("/works", params=params)
        response.raise_for_status()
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
            if len(papers) >= limit:
                break
        return papers

    def get_paper_by_doi(self, doi: str) -> Optional[Paper]:
        """Look up a single work by DOI.

        Returns None when Crossref does not know the DOI. Transport failures
        still raise -- "not found" and "could not ask" are different answers.
        """
        response = self._get_retrying(f"/works/{doi}", params={"mailto": self.email})
        if response.status_code == 404:
            logger.info("DOI not found in Crossref: %s", doi)
            return None
        response.raise_for_status()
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
        title = self._extract_title(item)
        if not title:
            return None
        authors = self._extract_authors(item)
        abstract = item.get("abstract", "") or ""

        published_date = (
            self._extract_date(item, "published")
            or self._extract_date(item, "issued")
            or self._extract_date(item, "created")
        )
        # Upstream defaulted a missing date to 1970-01-01, which is a lie that
        # sorts as a real year. None is the honest value.
        url = item.get("URL", "") or (f"https://doi.org/{doi}" if doi else "")

        subjects = item.get("subject", [])
        keywords = list(subjects) if isinstance(subjects, list) else []

        citations = item.get("is-referenced-by-count")
        if isinstance(citations, bool) or not isinstance(citations, int):
            citations = 0

        return Paper(
            paper_id=doi,
            title=title,
            authors=authors,
            abstract=abstract,
            doi=doi,
            published_date=published_date,
            pdf_url=self._extract_pdf_url(item),
            url=url,
            source=self.name,
            categories=[item.get("type", "")] if item.get("type") else [],
            keywords=keywords,
            citations=citations,
            extra={
                "publisher": item.get("publisher", ""),
                "container_title": self._extract_container_title(item),
                "volume": item.get("volume", ""),
                "issue": item.get("issue", ""),
                "page": item.get("page", ""),
                "issn": item.get("ISSN", []),
                "isbn": item.get("ISBN", []),
                "crossref_type": item.get("type", ""),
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

    @staticmethod
    def _extract_authors(item: dict[str, Any]) -> list[str]:
        authors: list[str] = []
        for author in item.get("author", []) or []:
            if not isinstance(author, dict):
                continue
            given = author.get("given", "")
            family = author.get("family", "")
            if given and family:
                authors.append(f"{given} {family}")
            elif family:
                authors.append(family)
            elif given:
                authors.append(given)
        return authors

    @staticmethod
    def _extract_date(item: dict[str, Any], date_field: str) -> Optional[datetime]:
        date_parts = (item.get(date_field) or {}).get("date-parts") or []
        if not date_parts or not date_parts[0]:
            return None
        parts = date_parts[0]
        try:
            year = parts[0] if len(parts) > 0 and parts[0] is not None else None
            if year is None:
                return None
            month = parts[1] if len(parts) > 1 and parts[1] is not None else 1
            day = parts[2] if len(parts) > 2 and parts[2] is not None else 1
            return datetime(int(year), int(month), int(day))
        except (TypeError, ValueError, IndexError):
            return None

    @staticmethod
    def _extract_container_title(item: dict[str, Any]) -> str:
        container_titles = item.get("container-title", [])
        if isinstance(container_titles, list) and container_titles:
            return str(container_titles[0])
        return str(container_titles) if container_titles else ""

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
