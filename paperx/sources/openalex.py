"""OpenAlex -- the broadest free citation index, and the only one here with
real reference lists.

Ported from paper-search-mcp. Three things changed, plus two deliberate cuts.

Changed:
* imports point at paperx.core / paperx.sources
* the API key is optional (OpenAlex works fully anonymously; a key only lifts
  the rate ceiling) and is sent as a Bearer header, never as a query parameter,
  so it cannot leak into proxy or access logs
* download_pdf / read_paper are gone -- OpenAlex hosts nothing, it only links

Still cut:
* 'search_ssrn' -- SSRN was dropped from the source list, and the method exists
  purely to surface it

Citation lookups ('get_citations' / 'get_references') are back: they live in
'openalex_relations.py' and feed 'paperx graph'.

Kept verbatim because it is the part that is actually hard:
'_parse_work'. Every 'or {}' in it is load-bearing -- OpenAlex returns JSON null
for absent fields, so '.get(key, default)' yields None rather than the default,
and the naive version crashed on any work without an author or an OA location.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Optional

from .. import __version__
from ..core.ids import extract_doi
from ..core.model import Paper
from .base import BaseSource, get_env

logger = logging.getLogger(__name__)

#: OpenAlex edge filters, named from the *returned* work's point of view.
#: 'CITES' answers "who cited the seed"; 'CITED_BY' answers "what did the seed
#: cite". Reading them the other way round is the single easiest mistake here,
#: so they get names instead of literal strings.
CITES = "cites"
CITED_BY = "cited_by"


def _work_id(value: str) -> str:
    """Strip the OpenAlex URL prefix so ids compare and dedupe as bare W-ids."""
    value = value or ""
    for prefix in ("https://openalex.org/", "http://openalex.org/"):
        value = value.removeprefix(prefix)
    return value


class OpenAlexSearcher(BaseSource):
    """Searcher for OpenAlex works."""

    name = "openalex"
    BASE_URL = "https://api.openalex.org/works"
    ACCEPT = "application/json"
    MAX_PER_PAGE = 100

    def __init__(
        self,
        api_key: Optional[str] = None,
        email: Optional[str] = None,
        *,
        registry: Any = None,
        session: Any = None,
    ) -> None:
        # Headers must exist before the session is built, so resolve them first.
        self.api_key = (api_key if api_key is not None else get_env("OPENALEX_API_KEY", "")).strip()
        self.email = (email if email is not None else get_env("OPENALEX_EMAIL", "")).strip()
        if self.email:
            self.USER_AGENT = f"paperx/{__version__} (mailto:{self.email})"
        super().__init__(registry=registry, session=session)
        if self.api_key:
            # Keep credentials out of URLs and proxy/access logs. OpenAlex
            # supports Bearer auth as an alternative to api_key=.
            self.session.headers.update({"Authorization": f"Bearer {self.api_key}"})

    # -- parsing ----------------------------------------------------------

    @staticmethod
    def _reconstruct_abstract(inverted_index: Optional[dict[str, list[int]]]) -> str:
        """Rebuild plain text from OpenAlex's inverted-index abstract.

        OpenAlex ships abstracts as {word: [positions]} to save space; this is
        the inverse. A malformed index must degrade to an empty abstract rather
        than take the whole page down.
        """
        if not inverted_index:
            return ""
        try:
            word_positions: list[tuple[int, str]] = []
            for word, positions in inverted_index.items():
                for position in positions:
                    word_positions.append((position, word))
            word_positions.sort(key=lambda pair: pair[0])
            return " ".join(word for _, word in word_positions)
        except Exception as exc:
            logger.warning("Error reconstructing OpenAlex abstract: %s", exc)
            return ""

    def _parse_work(self, item: dict[str, Any]) -> Optional[Paper]:
        """Map one OpenAlex work to a Paper. None when it has no title."""
        if not isinstance(item, dict):
            return None
        paper_id = _work_id(item.get("id", ""))
        title = item.get("title")
        if not title:
            return None

        authors = [
            (authorship.get("author") or {}).get("display_name", "")
            for authorship in (item.get("authorships") or [])
            if isinstance(authorship, dict)
            and (authorship.get("author") or {}).get("display_name")
        ]

        abstract = self._reconstruct_abstract(item.get("abstract_inverted_index"))

        doi = item.get("doi") or ""
        if doi:
            doi = doi.replace("https://doi.org/", "")
        if not doi and abstract:
            doi = extract_doi(abstract)

        url = ""
        pdf_url = ""
        primary_location = item.get("primary_location") or {}
        if primary_location:
            url = primary_location.get("landing_page_url") or ""
            pdf_url = primary_location.get("pdf_url") or ""
        if not url:
            url = item.get("id", "") or ""

        # best_oa_location points at whichever repository actually hosts an
        # open copy, which is often not the primary location.
        if not pdf_url:
            best_oa = item.get("best_oa_location") or {}
            pdf_url = best_oa.get("pdf_url") or ""
        pdf_is_direct = bool(pdf_url)

        # oa_url is only the "best free link" and is frequently a landing page,
        # so it is used as a last resort and flagged as not-a-file.
        open_access = item.get("open_access") or {}
        if not pdf_url and open_access.get("is_oa"):
            pdf_url = open_access.get("oa_url") or ""

        published_date = None
        pub_date_str = item.get("publication_date")
        if pub_date_str:
            try:
                published_date = datetime.strptime(pub_date_str, "%Y-%m-%d")
            except (TypeError, ValueError):
                published_date = None

        concepts = [
            concept.get("display_name")
            for concept in (item.get("concepts") or [])
            if isinstance(concept, dict) and concept.get("display_name")
        ]

        return Paper(
            paper_id=paper_id,
            title=title,
            authors=authors,
            abstract=abstract,
            url=url,
            pdf_url=pdf_url,
            published_date=published_date,
            source=self.name,
            categories=concepts[:5],
            doi=doi,
            citations=item.get("cited_by_count") or 0,
            references=[
                _work_id(ref)
                for ref in (item.get("referenced_works") or [])
                if isinstance(ref, str) and _work_id(ref)
            ],
            # OpenAlex's own openness verdict stays separate from pdf_url: a
            # work can be open access while its only indexed link is a landing
            # page, and the fetch layer must not treat that as a PDF.
            extra={"is_oa": bool(open_access.get("is_oa")), "pdf_is_direct": pdf_is_direct},
        )

    # -- citation graph ---------------------------------------------------

    def get_citations(self, identifier: str, max_results: int = 10, **options: Any) -> dict:
        """Works that cite the given DOI or OpenAlex id.

        OpenAlex's filter names edges from the perspective of the returned
        works: 'cites:W123' means "works that cite W123". So "who cited this?"
        is 'cites'. This is the opposite of how it reads, hence the named
        constant below rather than a literal.
        """
        from .openalex_relations import related_works

        return related_works(self, identifier, CITES, max_results, **options)

    def get_references(self, identifier: str, max_results: int = 10, **options: Any) -> dict:
        """Works that the given DOI or OpenAlex id cites."""
        from .openalex_relations import related_works

        return related_works(self, identifier, CITED_BY, max_results, **options)

    # -- search -----------------------------------------------------------

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search OpenAlex works.

        Args:
            query: Free-text query, passed as OpenAlex's 'search' parameter.
            limit: Maximum records to return (one page, max 100).
            **kwargs: 'filter' -- an OpenAlex works filter expression.

        Raises:
            requests.RequestException: on transport failure or non-2xx.
        """
        wanted = max(1, int(limit))
        params: dict[str, Any] = {
            "search": query,
            "per_page": min(wanted, self.MAX_PER_PAGE),
        }
        # The mailto query parameter is the form OpenAlex's docs recommend for
        # the polite pool. The User-Agent already carries it (see __init__),
        # but the parameter form is what their examples use and it also
        # reaches the endpoint when a proxy strips custom headers.
        if self.email:
            params["mailto"] = self.email
        filter_value = (kwargs.get("filter") or "").strip()
        if filter_value:
            params["filter"] = filter_value

        response = self._get_retrying(params=params)
        response.raise_for_status()
        data = response.json()

        papers: list[Paper] = []
        for item in data.get("results", []):
            paper = self._parse_work(item)
            if paper is not None:
                papers.append(paper)
            if len(papers) >= wanted:
                break
        return papers
