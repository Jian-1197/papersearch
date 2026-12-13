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
from typing import Any, Optional

from ..core.dates import parse_publication_date
from ..core.env import get_env
from ..core.ids import parse_zenodo, parse_zenodo_doi
from ..core.model import AuthorName, BiblioMeta, ExternalIds, Paper
from .base import BaseSource, parse_year_range

logger = logging.getLogger(__name__)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_ES_FIELD_RE = re.compile(r"(?:^|\s)[A-Za-z_][A-Za-z0-9_.-]*:")
_ES_BOOL_RE = re.compile(r"(?:^|\s)(AND|OR|NOT)(?:\s|$)")
_ES_SYNTAX_RE = re.compile(r'["()\[\]]|(?:^|\s)[+-]\S')
_ORG_WORD_RE = re.compile(
    r"\b(?:university|institute|department|laboratory|consortium|collaboration|"
    r"group|team|foundation|society|association|ministry|center|centre|project|"
    r"inc|ltd|gmbh|llc|corp|corporation|press|publisher)\b",
    re.IGNORECASE,
)
_ZENODO_SUBTYPE_TO_PUB_TYPE: dict[str, str] = {
    "book": "book",
    "section": "incollection",
    "conferencepaper": "inproceedings",
    "article": "article",
    "preprint": "preprint",
    "workingpaper": "preprint",
    "report": "techreport",
    "technicalnote": "techreport",
    "thesis": "phdthesis",
}


class ZenodoSearcher(BaseSource):
    """Search Zenodo's public record index."""

    name = "zenodo"
    BASE_URL = "https://zenodo.org/api"
    ACCEPT = "application/json"
    KEY_OPTIONAL = True

    #: Zenodo caps anonymous searches at 25 per page and authenticated ones at 100.
    MAX_RESULTS_ANON = 25
    MAX_RESULTS_AUTH = 100
    MAX_RESULTS = MAX_RESULTS_AUTH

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
            logger.info("Zenodo: using an access token for authenticated requests.")
        else:
            logger.debug("Zenodo: no access token; using the public API.")

    def _bearer_token(self) -> str:
        return self.access_token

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
            limit: Records to return, clamped to 25 (anonymous) or 100 (token).
            **kwargs: 'type' (default 'publication'), 'subtype', 'access_right',
                'year', 'sort' (default 'bestmatch').

        Raises:
            requests.RequestException: on transport or HTTP failure.
        """
        max_limit = self.MAX_RESULTS_AUTH if self.access_token else self.MAX_RESULTS_ANON
        wanted = self._clamp_limit(limit, max_limit)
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

    def get_paper_by_id(self, identifier: str) -> Optional[Paper]:
        """Look up a single Zenodo record by 'zenodo:<id>', URL, 10.5281/zenodo.<id>, or digits."""
        raw = (identifier or "").strip()
        if not raw:
            return None
        parsed = parse_zenodo(raw) or parse_zenodo_doi(raw)
        record_id = parsed.value if parsed is not None else (raw if raw.isdigit() else "")
        if not record_id:
            return None
        response = self._get_retrying(f"/records/{record_id}", timeout=20)
        if response.status_code == 404:
            return None
        self._raise_for_status(response)
        return self._parse_record(response.json())

    @staticmethod
    def _split_comma_creator(name: str) -> Optional[AuthorName]:
        if name.count(",") != 1:
            return None
        family, given = [part.strip() for part in name.split(",", 1)]
        if not family or not given:
            return None
        if _ORG_WORD_RE.search(name):
            return None
        if len(family.split()) > 4 or len(given.split()) > 4:
            return None
        return AuthorName(first_name=given, last_name=family)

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
            structured_authors: list[AuthorName] = []
            for creator in meta.get("creators", []) or []:
                if not isinstance(creator, dict):
                    continue
                given = str(creator.get("given_name") or "").strip()
                family = str(creator.get("family_name") or "").strip()
                name = str(creator.get("name", "") or f"{given} {family}".strip()).strip()
                if name:
                    authors.append(name)
                if given and family:
                    structured_authors.append(AuthorName(first_name=given, last_name=family))
                elif name:
                    parsed_creator = self._split_comma_creator(name)
                    if parsed_creator is not None:
                        structured_authors.append(parsed_creator)

            # Zenodo descriptions are HTML. Minimal tag strip -- the parse
            # layer owns real HTML handling. Upstream left the whitespace runs
            # that adjacent tags produce; collapsing them is a one-liner and
            # keeps the abstract readable.
            abstract = _WS_RE.sub(" ", _TAG_RE.sub(" ", str(meta.get("description") or ""))).strip()

            published_date, pub_date_str = parse_publication_date(meta.get("publication_date"))

            pdf_url = ""
            for entry in hit.get("files", []) or []:
                if isinstance(entry, dict) and str(entry.get("key", "")).lower().endswith(".pdf"):
                    links = entry.get("links", {}) or {}
                    pdf_url = links.get("self", "") or links.get("download", "") or ""
                    break

            record_url = (hit.get("links", {}) or {}).get(
                "html", f"https://zenodo.org/record/{record_id}"
            )

            res_obj = meta.get("resource_type") if isinstance(meta.get("resource_type"), dict) else {}
            raw_res_type = str((res_obj or {}).get("type") or "").strip().lower()
            raw_res_subtype = str((res_obj or {}).get("subtype") or "").strip().lower()
            resource_type = (
                raw_res_subtype
                if (raw_res_type == "publication" and raw_res_subtype)
                else raw_res_type
            )
            if raw_res_type == "publication":
                pub_type = _ZENODO_SUBTYPE_TO_PUB_TYPE.get(raw_res_subtype, "")
            elif raw_res_type in {"dataset", "software"}:
                pub_type = "dataset"
            else:
                pub_type = ""

            journal_obj = meta.get("journal") if isinstance(meta.get("journal"), dict) else {}
            imprint_obj = meta.get("imprint") if isinstance(meta.get("imprint"), dict) else {}
            part_obj = meta.get("part_of") if isinstance(meta.get("part_of"), dict) else {}
            meeting_obj = meta.get("meeting") if isinstance(meta.get("meeting"), dict) else {}

            journal_title = str((journal_obj or {}).get("title") or "").strip()
            booktitle = str((part_obj or {}).get("title") or "").strip()
            event_name = str(
                (meeting_obj or {}).get("title") or (meeting_obj or {}).get("acronym") or ""
            ).strip()
            volume = str((journal_obj or {}).get("volume") or "").strip()
            issue = str((journal_obj or {}).get("issue") or "").strip()
            pages = str(
                (journal_obj or {}).get("pages") or (part_obj or {}).get("pages") or ""
            ).strip()
            publisher = str((imprint_obj or {}).get("publisher") or "").strip()
            isbn = str((imprint_obj or {}).get("isbn") or "").strip()
            venue = journal_title or booktitle or event_name

            return Paper(
                paper_id=f"zenodo:{record_id}",
                title=title,
                authors=authors,
                abstract=abstract,
                doi=doi,
                published_date=published_date,
                pdf_url=pdf_url,
                url=record_url,
                venue=venue,
                source=self.name,
                structured_authors=structured_authors,
                resource_type=resource_type,
                biblio=BiblioMeta(
                    pub_type=pub_type,
                    journal=journal_title,
                    booktitle=booktitle,
                    event=event_name,
                    volume=volume,
                    issue=issue,
                    pages=pages,
                    publisher=publisher,
                    isbn=(isbn,) if isbn else (),
                    published_date_str=pub_date_str,
                ),
                external_ids=ExternalIds(zenodo_id=record_id),
            )
        except Exception as exc:
            logger.debug("Zenodo: failed to parse record %s: %s", hit.get("id"), exc)
            return None
