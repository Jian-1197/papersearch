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
from urllib.parse import quote

from .. import __version__
from ..core.ids import extract_doi, is_arxiv_doi, parse_arxiv, parse_arxiv_doi
from ..core.model import Paper
from .base import BaseSource, get_env

logger = logging.getLogger(__name__)

#: OpenAlex edge filters, named from the *returned* work's point of view.
#: 'CITES' answers "who cited the seed"; 'CITED_BY' answers "what did the seed
#: cite". Reading them the other way round is the single easiest mistake here,
#: so they get names instead of literal strings.
CITES = "cites"
CITED_BY = "cited_by"


_NON_PUBLISHED_RAW_TYPES = frozenset({"posted-content", "preprint"})


def _work_id(value: str) -> str:
    """Strip the OpenAlex URL prefix so ids compare and dedupe as bare W-ids."""
    value = value or ""
    for prefix in ("https://openalex.org/", "http://openalex.org/"):
        value = value.removeprefix(prefix)
    return value


def _strip_doi_url(value: Any) -> str:
    """Strip whitespace and doi.org URL prefixes from an OpenAlex DOI value."""
    text = str(value or "").strip()
    lowered = text.lower()
    for prefix in ("https://doi.org/", "http://doi.org/"):
        if lowered.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def _is_published_location_doi(loc: dict[str, Any]) -> bool:
    """True when an OpenAlex location represents a formally published version."""
    if loc.get("is_published") is False:
        return False
    if str(loc.get("version") or "").strip() != "publishedVersion":
        return False
    raw_type = str(loc.get("raw_type") or "").strip().lower()
    if raw_type in _NON_PUBLISHED_RAW_TYPES:
        return False
    return True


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
        self.email = (
            email if email is not None else get_env("OPENALEX_EMAIL", "")
        ).strip()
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

        doi = _strip_doi_url(item.get("doi"))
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
        if published_date is None:
            pub_year = item.get("publication_year")
            if isinstance(pub_year, int) and not isinstance(pub_year, bool) and 1 <= pub_year <= 9999:
                published_date = datetime(pub_year, 1, 1)

        concepts = [
            concept.get("display_name")
            for concept in (item.get("concepts") or [])
            if isinstance(concept, dict) and concept.get("display_name")
        ]

        # Extract venue, biblio and multi-version location metadata that
        # OpenAlex already returns on every work object.
        primary_source = (
            (primary_location.get("source") or {}) if isinstance(primary_location, dict) else {}
        )
        primary_source_name = str(primary_source.get("display_name") or "").strip()
        primary_source_type = str(primary_source.get("type") or "").strip().lower()
        primary_version = str((primary_location or {}).get("version") or "").strip()
        publisher = str(primary_source.get("host_organization_name") or "").strip()

        work_type = str(item.get("type") or "").strip().lower()
        type_crossref = str(item.get("type_crossref") or "").strip().lower()

        biblio = item.get("biblio") or {}
        volume = str(biblio.get("volume") or "").strip()
        issue = str(biblio.get("issue") or "").strip()
        first_page = str(biblio.get("first_page") or "").strip()
        last_page = str(biblio.get("last_page") or "").strip()
        if first_page and last_page and first_page != last_page:
            pages = f"{first_page}--{last_page}"
        else:
            pages = first_page or last_page

        arxiv_stem = ""
        if doi:
            from_doi = parse_arxiv_doi(doi)
            if from_doi is not None:
                arxiv_stem = from_doi.value

        published_venue = ""
        published_doi = (
            doi
            if (
                doi
                and not is_arxiv_doi(doi)
                and work_type != "preprint"
                and type_crossref != "posted-content"
            )
            else ""
        )
        published_source_type = ""

        if primary_source_name and primary_source_type in {"journal", "conference", "book series"}:
            published_venue = primary_source_name
            published_source_type = primary_source_type

        for loc in item.get("locations") or []:
            if not isinstance(loc, dict):
                continue
            loc_source = loc.get("source") or {}
            loc_name = str(loc_source.get("display_name") or "").strip()
            loc_type = str(loc_source.get("type") or "").strip().lower()
            loc_version = str(loc.get("version") or "").strip()
            loc_doi = _strip_doi_url(loc.get("doi"))
            loc_landing = str(loc.get("landing_page_url") or "")
            loc_pdf = str(loc.get("pdf_url") or "")

            if not arxiv_stem:
                for candidate in (loc_doi, loc_landing, loc_pdf):
                    if not candidate:
                        continue
                    via = parse_arxiv_doi(candidate) or parse_arxiv(candidate)
                    if via is not None:
                        arxiv_stem = via.value
                        break

            if (
                not published_doi
                and loc_doi
                and not is_arxiv_doi(loc_doi)
                and _is_published_location_doi(loc)
            ):
                published_doi = loc_doi
            if (
                not published_venue
                and loc_name
                and (
                    loc_type in {"journal", "conference", "book series"}
                    or (loc_version == "publishedVersion" and loc_type != "repository")
                )
            ):
                published_venue = loc_name
                published_source_type = loc_type
                if not publisher:
                    publisher = str(loc_source.get("host_organization_name") or "").strip()

        effective_source_type = published_source_type or primary_source_type
        if type_crossref == "proceedings-article" or effective_source_type == "conference":
            pub_type = "inproceedings"
        elif work_type == "preprint" or (effective_source_type == "repository" and not published_venue):
            pub_type = "preprint"
        elif type_crossref == "journal-article" or work_type == "article" or effective_source_type == "journal":
            pub_type = "article"
        elif type_crossref == "book-chapter" or work_type == "book-chapter":
            pub_type = "incollection"
        elif work_type in {"book", "monograph", "edited-book"}:
            pub_type = "book"
        else:
            pub_type = work_type or ""

        venue = published_venue or (
            primary_source_name if primary_source_type != "repository" else ""
        )
        # Prefer the published DOI when the work's top-level DOI is a DataCite arXiv DOI.
        if published_doi and (not doi or is_arxiv_doi(doi)):
            doi = published_doi

        extra: dict[str, Any] = {
            "is_oa": bool(open_access.get("is_oa")),
            "pdf_is_direct": pdf_is_direct,
            "openalex_id": paper_id,
        }
        if pub_type:
            extra["pub_type"] = pub_type
        if work_type:
            extra["work_type"] = work_type
        if type_crossref:
            extra["type_crossref"] = type_crossref
        if effective_source_type:
            extra["venue_type"] = effective_source_type
        if primary_version:
            extra["version"] = primary_version
        if primary_source_name:
            extra["primary_source"] = primary_source_name
        if volume:
            extra["volume"] = volume
        if issue:
            extra["issue"] = issue
        if pages:
            extra["pages"] = pages
        if publisher:
            extra["publisher"] = publisher
        if arxiv_stem:
            extra["arxiv_id"] = arxiv_stem
        if published_doi:
            extra["published_doi"] = published_doi
        if published_venue:
            extra["published_venue"] = published_venue

        return Paper(
            paper_id=paper_id,
            title=title,
            authors=authors,
            abstract=abstract,
            url=url,
            pdf_url=pdf_url,
            venue=venue,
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
            extra=extra,
        )

    def get_paper_by_id(self, identifier: str) -> Optional[Paper]:
        """Look up a single OpenAlex work by W-id or DOI (including arXiv DataCite DOI)."""
        raw = (identifier or "").strip()
        if not raw:
            return None
        if raw.lower().startswith(("https://doi.org/", "http://doi.org/")):
            raw = "doi:" + raw.split("doi.org/", 1)[1]
        elif raw.startswith("10."):
            raw = "doi:" + raw
        elif raw.lower().startswith(("https://openalex.org/", "http://openalex.org/")):
            raw = _work_id(raw)

        params: dict[str, Any] = {}
        if self.email:
            params["mailto"] = self.email
        url = f"{self.BASE_URL}/{quote(raw, safe=':/')}"
        response = self._get_retrying(url, params=params or None)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return self._parse_work(response.json())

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
            "per_page": min(wanted, self.MAX_PER_PAGE),
        }
        if (query or "").strip():
            params["search"] = query
        # The mailto query parameter is the form OpenAlex's docs recommend for
        # the polite pool. The User-Agent already carries it (see __init__),
        # but the parameter form is what their examples use and it also
        # reaches the endpoint when a proxy strips custom headers.
        if self.email:
            params["mailto"] = self.email
        filters: list[str] = []
        filter_value = (kwargs.get("filter") or "").strip()
        if filter_value:
            filters.append(filter_value)
        year = kwargs.get("year")
        if year is not None and not isinstance(year, bool):
            try:
                year_int = int(year)
            except (TypeError, ValueError):
                year_int = None
            if year_int and 1 <= year_int <= 9999:
                filters.append(f"publication_year:{year_int}")
        if filters:
            params["filter"] = ",".join(filters)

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
