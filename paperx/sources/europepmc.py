"""Europe PMC -- biomedical literature, plus its open-access full-text links.

Ported from paper-search-mcp. Beyond the usual three changes, one upstream bug
is fixed: the connector's own docstring promised a 'max: 1000' page size while
the code sent 'pageSize' straight through. The value is now clamped here, and
the loop also stops at 'limit' -- upstream could return more records than the
caller asked for when the API ignored pageSize.

Requests go through 'BaseSource._get_retrying': Europe PMC was observed
returning a transient 5xx in live testing, and a single unretried failure used
to drop this source out of a concurrent search entirely.

Europe PMC is the best free source for PubMed/PMC identity because every record
carries pmid, pmcid and often a direct 'fullTextUrlList' PDF, which is exactly
what the fetch layer's fallback chain wants. That metadata is preserved in
'extra' and in the canonical paper_id prefix (PMID:/PMC...).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Optional

from ..core.ids import extract_doi
from ..core.model import Paper
from .base import BaseSource, parse_year_range

logger = logging.getLogger(__name__)


def _parse_author_string(raw: str) -> list[str]:
    """Split Europe PMC lite 'authorString' ('Joel W, Ramachandran A.') into 'Surname, Initials'."""
    authors: list[str] = []
    for entry in (raw or "").split(","):
        token = " ".join(entry.split()).rstrip(".")
        if not token:
            continue
        parts = token.rsplit(" ", 1)
        if len(parts) == 2 and re.fullmatch(r"[A-Z]{1,4}", parts[1]):
            authors.append(f"{parts[0]}, {parts[1]}")
        else:
            authors.append(token)
    return authors


class EuropePMCSearcher(BaseSource):
    """Searcher for Europe PMC."""

    name = "europepmc"
    BASE_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest"
    ACCEPT = "application/json"
    DEFAULT_TIMEOUT: float = 15.0
    MAX_ATTEMPTS: int = 2

    #: Europe PMC honours pageSize up to 1000; this endpoint's documented
    #: default is 25, so the clamp is what makes 'limit' mean anything.
    MAX_PAGE_SIZE = 1000

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search Europe PMC.

        Args:
            query: Europe PMC query syntax (free text works).
            limit: Maximum records to return, clamped to 1000.
            **kwargs: 'year', 'has_fulltext', 'open_access', 'source'
                (MED / PMC / AGR / ...) and 'sort'.

        Raises:
            requests.RequestException: on transport failure or non-2xx.
        """
        wanted = max(1, min(int(limit), self.MAX_PAGE_SIZE))
        base_query = (query or "").strip()
        year_range = parse_year_range(kwargs.get("year"))
        effective_query = base_query
        if year_range is not None:
            if year_range.is_single:
                expr = f"PUB_YEAR:{year_range.start:04d}"
            else:
                lo = f"{year_range.start:04d}" if year_range.start is not None else "*"
                hi = f"{year_range.end:04d}" if year_range.end is not None else "*"
                expr = f"PUB_YEAR:[{lo} TO {hi}]"
            effective_query = f"({base_query}) AND ({expr})" if base_query else expr

        params: dict[str, Any] = {
            "query": effective_query,
            "pageSize": wanted,
            "format": "json",
            "resultType": str(kwargs.get("result_type") or "lite"),
        }
        for flag in ("has_fulltext", "open_access"):
            if flag in kwargs:
                params[flag] = "y" if kwargs[flag] else "n"
        if kwargs.get("source"):
            params["source"] = kwargs["source"]
        if kwargs.get("sort"):
            params["sort"] = kwargs["sort"]

        response = self._get_retrying("/search", params=params)
        self._raise_for_status(response)
        data = response.json()

        result_list = data.get("resultList") if isinstance(data, dict) else None
        raw_results = result_list.get("result") if isinstance(result_list, dict) else None
        if not isinstance(raw_results, list):
            raw_results = []

        papers: list[Paper] = []
        for item in raw_results:
            try:
                paper = self._parse_item(item)
            except Exception as exc:
                logger.warning("Error parsing Europe PMC item: %s", exc)
                continue
            if paper is not None:
                papers.append(paper)
            if len(papers) >= wanted:
                break
        return papers

    def get_paper_by_id(self, identifier: str) -> Optional[Paper]:
        """Look up a single paper by PMID or PMCID."""
        raw = (identifier or "").strip()
        if not raw:
            return None
        upper = raw.upper()
        if upper.startswith("PMC"):
            query = f"PMCID:{upper}"
        else:
            pmid = upper.removeprefix("PMID:").strip()
            if not pmid.isdigit():
                return None
            query = f"EXT_ID:{pmid}"
        papers = self.search(query, limit=1, result_type="core")
        return papers[0] if papers else None

    def _parse_item(self, item: dict[str, Any]) -> Optional[Paper]:
        """Map one Europe PMC result to a Paper."""
        if not isinstance(item, dict):
            return None
        paper_id = item.get("id", "")
        if not paper_id:
            return None

        id_type = item.get("source", "")
        # Canonicalise the identifier so the same paper from PubMed and from PMC
        # does not become two records downstream.
        if id_type == "MED":
            paper_id = f"PMID:{paper_id}"
        elif id_type == "PMC" and not paper_id.startswith("PMC"):
            paper_id = f"PMC{paper_id}"

        title = (item.get("title", "") or "").strip()
        if not title:
            return None

        authors: list[str] = []
        author_list = (item.get("authorList") or {}).get("author", [])
        if isinstance(author_list, list):
            for author in author_list:
                if isinstance(author, dict):
                    full_name = author.get("fullName", "")
                    if full_name:
                        authors.append(full_name)
                elif isinstance(author, str):
                    authors.append(author)
        elif isinstance(author_list, str):
            authors = [author_list]
        if not authors and item.get("authorString"):
            authors = _parse_author_string(str(item["authorString"]))

        abstract = item.get("abstractText", "") or ""
        doi = item.get("doi", "") or item.get("doiId", "")
        if not doi and abstract:
            doi = extract_doi(abstract)

        pub_date = None
        pub_year = item.get("pubYear")
        if pub_year:
            pub_month = str(item.get("pubMonth", "1")).zfill(2)
            pub_day = str(item.get("pubDay", "1")).zfill(2)
            try:
                pub_date = datetime.strptime(f"{pub_year}-{pub_month}-{pub_day}", "%Y-%m-%d")
            except ValueError:
                try:
                    pub_date = datetime.strptime(str(pub_year), "%Y")
                except ValueError:
                    pub_date = None

        landing_url = ""
        pdf_url = ""
        urls = (item.get("fullTextUrlList") or {}).get("fullTextUrl", [])
        entries = urls if isinstance(urls, list) else [urls] if isinstance(urls, dict) else []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            style = entry.get("documentStyle", "")
            value = entry.get("url", "")
            if style == "html" and not landing_url:
                landing_url = value
            elif style == "pdf" and not pdf_url:
                pdf_url = value

        pmcid_raw = str(item.get("pmcid") or "").strip().upper()
        if pmcid_raw and not pmcid_raw.startswith("PMC"):
            pmcid_raw = f"PMC{pmcid_raw}"
        if not pdf_url and pmcid_raw and (
            item.get("inPMC") == "Y" or item.get("inEPMC") == "Y" or item.get("hasPDF") == "Y"
        ):
            pdf_url = f"https://europepmc.org/articles/{pmcid_raw}?pdf=render"

        if not landing_url:
            if doi:
                landing_url = f"https://doi.org/{doi}"
            elif id_type == "MED":
                landing_url = f"https://pubmed.ncbi.nlm.nih.gov/{paper_id.removeprefix('PMID:')}/"
            elif id_type == "PMC":
                landing_url = (
                    "https://www.ncbi.nlm.nih.gov/pmc/articles/"
                    f"{paper_id.removeprefix('PMC')}/"
                )

        keywords: list[str] = []
        keyword_list = (item.get("keywordList") or {}).get("keyword", [])
        if isinstance(keyword_list, list):
            keywords = [kw for kw in keyword_list if isinstance(kw, str)]
        elif isinstance(keyword_list, str):
            keywords = [keyword_list]

        journal_title = item.get("journalTitle", "")
        extra: dict[str, Any] = {
            "journal": journal_title,
            "pub_type": "article",
            "issn": item.get("journalISSN") or item.get("journalIssn") or "",
            "is_open_access": item.get("isOpenAccess", "N") == "Y",
            "open_access_licence": item.get("openAccessLicence", ""),
            "pmid": item.get("pmid", ""),
            "pmcid": item.get("pmcid", ""),
        }
        if item.get("journalVolume"):
            extra["volume"] = str(item["journalVolume"]).strip()
        if item.get("issue"):
            extra["issue"] = str(item["issue"]).strip()
        if item.get("pageInfo"):
            extra["pages"] = str(item["pageInfo"]).strip()

        return Paper(
            paper_id=paper_id,
            title=title,
            authors=authors,
            abstract=abstract,
            url=landing_url,
            pdf_url=pdf_url,
            venue=journal_title,
            published_date=pub_date,
            source=self.name,
            categories=[journal_title] if journal_title else [],
            keywords=keywords[:10],
            doi=doi,
            citations=item.get("citedByCount", 0),
            extra=extra,
        )
