"""Paper and bibliographic data types, with compatible exports for existing callers."""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Union

from .dates import DateValue, iso_date
from .identity import identity_keys
from .ids import DOI, PaperId, mentioned_dois, parse_arxiv, parse_arxiv_doi, parse_id
from .merge import count_fuzzy_mergeable_duplicates, dedupe, fill_missing_from
from .publication import (
    PREPRINT_VENUE_RE,
    REJECTED_VENUE_STATUSES,
    UNPUBLISHED_VENUE_STATUSES,
    is_preprint_venue,
    is_published_record,
)
from .ranking import SORT_CHOICES, postprocess_papers
from .text import NAME_SUFFIXES, author_surname, clean_markup_text, first_author_surname, normalize_title_key

_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:;|\band\b|&)\s*")


def _coerce_authors(value: Union[str, Iterable[str], None]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        if _AUTHOR_SPLIT_RE.search(value):
            parts = _AUTHOR_SPLIT_RE.split(value)
        else:
            parts = [value]
        return [part.strip() for part in parts if part and part.strip()]
    return [str(item).strip() for item in value if item is not None and str(item).strip()]


def _coerce_str_list(value: Union[str, Iterable[str], None]) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(item) for item in value if item is not None]


def _coerce_str_tuple(value: Union[str, Iterable[str], None]) -> tuple[str, ...]:
    return tuple(item.strip() for item in _coerce_str_list(value) if item.strip())


def _coerce_citations(value: Any) -> int:
    """Coerce a citation count to a non-negative int (never treating bool as int)."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


def _coerce_optional_nonneg_int(value: Any) -> Optional[int]:
    """Coerce an optional count to a non-negative int, preserving None when absent."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return max(0, value)
    try:
        text = str(value).strip()
        if not text:
            return None
        return max(0, int(text))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class AuthorName:
    """Structured creator name preserved from Crossref / Europe PMC / Zenodo."""

    first_name: str = ""
    last_name: str = ""
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "first_name", (self.first_name or "").strip())
        object.__setattr__(self, "last_name", (self.last_name or "").strip())
        object.__setattr__(self, "name", (self.name or "").strip())

    def to_dict(self) -> dict[str, str]:
        if self.name:
            return {"name": self.name}
        out: dict[str, str] = {}
        if self.first_name:
            out["firstName"] = self.first_name
        if self.last_name:
            out["lastName"] = self.last_name
        return out

    def to_zotero_dict(self) -> dict[str, str]:
        return {"creatorType": "author", **self.to_dict()}

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["AuthorName"]:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            return None
        name = str(raw.get("name") or "").strip()
        first = str(raw.get("firstName") or raw.get("first_name") or raw.get("given") or "").strip()
        last = str(raw.get("lastName") or raw.get("last_name") or raw.get("family") or "").strip()
        if not (name or first or last):
            return None
        return cls(first_name=first, last_name=last, name=name)


@dataclass(slots=True)
class BiblioMeta:
    """Typed bibliographic metadata shared across sources, dedupe, and resolve."""

    pub_type: str = ""
    crossref_type: str = ""
    work_type: str = ""
    venue_type: str = ""
    venue_status: str = ""
    venue_id: str = ""
    raw_venue: str = ""
    published_venue: str = ""
    container_title: str = ""
    booktitle: str = ""
    journal: str = ""
    event: str = ""
    primary_source: str = ""
    published_doi: str = ""
    published_date_str: str = ""
    volume: str = ""
    issue: str = ""
    pages: str = ""
    article_number: str = ""
    publisher: str = ""
    issn: tuple[str, ...] = ()
    isbn: tuple[str, ...] = ()
    bibtex: str = ""
    bibtex_year: str = ""

    def __post_init__(self) -> None:
        for f in dataclasses.fields(self):
            val = getattr(self, f.name)
            if f.name in {"issn", "isbn"}:
                setattr(self, f.name, _coerce_str_tuple(val))
            elif val is None:
                setattr(self, f.name, "")
            elif isinstance(val, str):
                setattr(self, f.name, val.strip())
            else:
                setattr(self, f.name, str(val).strip())

    def clone(self) -> "BiblioMeta":
        return BiblioMeta(**{f.name: getattr(self, f.name) for f in dataclasses.fields(self)})

    def merge_from(self, incoming: "BiblioMeta", *, upgrade: bool = False) -> None:
        for f in dataclasses.fields(self):
            val = getattr(incoming, f.name)
            if not val:
                continue
            cur = getattr(self, f.name)
            if not cur or upgrade:
                setattr(self, f.name, val)

    def to_extra_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in dataclasses.fields(self):
            val = getattr(self, f.name)
            if not val:
                continue
            if f.name == "raw_venue":
                out["venue"] = val
            elif f.name in {"issn", "isbn"}:
                out[f.name] = list(val)
            else:
                out[f.name] = val
        return out

    @classmethod
    def from_extra_dict(cls, data: Mapping[str, Any]) -> "BiblioMeta":
        pages = str(data.get("pages") or data.get("page") or "").strip()
        crossref_type = str(
            data.get("crossref_type") or data.get("type_crossref") or ""
        ).strip()
        return cls(
            pub_type=str(data.get("pub_type") or ""),
            crossref_type=crossref_type,
            work_type=str(data.get("work_type") or ""),
            venue_type=str(data.get("venue_type") or ""),
            venue_status=str(data.get("venue_status") or ""),
            venue_id=str(data.get("venue_id") or ""),
            raw_venue=str(data.get("venue") or ""),
            published_venue=str(data.get("published_venue") or ""),
            container_title=str(data.get("container_title") or ""),
            booktitle=str(data.get("booktitle") or ""),
            journal=str(data.get("journal") or ""),
            event=str(data.get("event") or ""),
            primary_source=str(data.get("primary_source") or ""),
            published_doi=str(data.get("published_doi") or ""),
            published_date_str=str(data.get("published_date_str") or ""),
            volume=str(data.get("volume") or ""),
            issue=str(data.get("issue") or ""),
            pages=pages,
            article_number=str(data.get("article_number") or ""),
            publisher=str(data.get("publisher") or ""),
            issn=_coerce_str_tuple(data.get("issn")),
            isbn=_coerce_str_tuple(data.get("isbn")),
            bibtex=str(data.get("bibtex") or ""),
            bibtex_year=str(data.get("bibtex_year") or ""),
        )


@dataclass(slots=True)
class ExternalIds:
    """Canonical cross-repository identifiers carried alongside ``Paper.paper_id``."""

    arxiv_id: str = ""
    openalex_id: str = ""
    openreview_id: str = ""
    pmid: str = ""
    pmcid: str = ""
    zenodo_id: str = ""
    core_id: str = ""

    def __post_init__(self) -> None:
        for f in dataclasses.fields(self):
            val = getattr(self, f.name)
            setattr(self, f.name, str(val or "").strip())

    def clone(self) -> "ExternalIds":
        return ExternalIds(**{f.name: getattr(self, f.name) for f in dataclasses.fields(self)})

    def merge_from(self, incoming: "ExternalIds") -> None:
        for f in dataclasses.fields(self):
            val = getattr(incoming, f.name)
            if val and not getattr(self, f.name):
                setattr(self, f.name, val)

    def to_extra_dict(self) -> dict[str, str]:
        return {
            f.name: getattr(self, f.name)
            for f in dataclasses.fields(self)
            if getattr(self, f.name)
        }

    @classmethod
    def from_extra_dict(cls, data: Mapping[str, Any]) -> "ExternalIds":
        return cls(**{f.name: str(data.get(f.name) or "") for f in dataclasses.fields(cls)})


@dataclass(slots=True)
class PreprintInfo:
    """Preprint provenance and upgrade hints retained across merges/resolution."""

    preprint_doi: str = ""
    preprint_title: str = ""
    primary_category: str = ""
    journal_ref: str = ""
    comment: str = ""
    relations: dict[str, list[str]] = field(default_factory=dict)
    resolved_via_arxiv_fallback: bool = False
    resolved_via_openreview_fallback: bool = False

    def __post_init__(self) -> None:
        self.preprint_doi = str(self.preprint_doi or "").strip()
        self.preprint_title = str(self.preprint_title or "").strip()
        self.primary_category = str(self.primary_category or "").strip()
        self.journal_ref = str(self.journal_ref or "").strip()
        self.comment = str(self.comment or "").strip()
        self.relations = (
            {str(k): list(v) for k, v in self.relations.items() if isinstance(v, list)}
            if isinstance(self.relations, Mapping)
            else {}
        )
        self.resolved_via_arxiv_fallback = bool(self.resolved_via_arxiv_fallback)
        self.resolved_via_openreview_fallback = bool(self.resolved_via_openreview_fallback)

    def clone(self) -> "PreprintInfo":
        return PreprintInfo(
            preprint_doi=self.preprint_doi,
            preprint_title=self.preprint_title,
            primary_category=self.primary_category,
            journal_ref=self.journal_ref,
            comment=self.comment,
            relations={k: list(v) for k, v in self.relations.items()},
            resolved_via_arxiv_fallback=self.resolved_via_arxiv_fallback,
            resolved_via_openreview_fallback=self.resolved_via_openreview_fallback,
        )

    def merge_from(self, incoming: "PreprintInfo") -> None:
        for attr in ("preprint_doi", "preprint_title", "primary_category", "journal_ref", "comment"):
            val = getattr(incoming, attr)
            if val and not getattr(self, attr):
                setattr(self, attr, val)
        if incoming.relations and not self.relations:
            self.relations = {k: list(v) for k, v in incoming.relations.items()}
        self.resolved_via_arxiv_fallback = (
            self.resolved_via_arxiv_fallback or incoming.resolved_via_arxiv_fallback
        )
        self.resolved_via_openreview_fallback = (
            self.resolved_via_openreview_fallback or incoming.resolved_via_openreview_fallback
        )

    def to_extra_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for attr in ("preprint_doi", "preprint_title", "primary_category", "journal_ref", "comment"):
            val = getattr(self, attr)
            if val:
                out[attr] = val
        if self.relations:
            out["relations"] = {k: list(v) for k, v in self.relations.items()}
        if self.resolved_via_arxiv_fallback:
            out["resolved_via_arxiv_fallback"] = True
        if self.resolved_via_openreview_fallback:
            out["resolved_via_openreview_fallback"] = True
        return out

    @classmethod
    def from_extra_dict(cls, data: Mapping[str, Any]) -> "PreprintInfo":
        return cls(
            preprint_doi=str(data.get("preprint_doi") or ""),
            preprint_title=str(data.get("preprint_title") or ""),
            primary_category=str(data.get("primary_category") or ""),
            journal_ref=str(data.get("journal_ref") or ""),
            comment=str(data.get("comment") or ""),
            relations=dict(data.get("relations") or {}) if isinstance(data.get("relations"), Mapping) else {},
            resolved_via_arxiv_fallback=bool(data.get("resolved_via_arxiv_fallback", False)),
            resolved_via_openreview_fallback=bool(data.get("resolved_via_openreview_fallback", False)),
        )


_MODELED_EXTRA_KEYS: frozenset[str] = frozenset(
    {
        *(f.name for f in dataclasses.fields(BiblioMeta)),
        *(f.name for f in dataclasses.fields(ExternalIds)),
        *(f.name for f in dataclasses.fields(PreprintInfo)),
        "venue",
        "page",
        "type_crossref",
        "structured_authors",
        "authors_abbreviated",
        "abstract_dois",
        "pdf_is_direct",
        "is_oa",
        "is_open_access",
        "open_access_licence",
        "repository",
        "resource_type",
        "reference_count",
        "sources",
    }
)


@dataclass(slots=True)
class Paper:
    """A strongly-typed normalised paper record shared across all layers."""

    title: str
    source: str
    paper_id: str = ""
    authors: list[str] = field(default_factory=list)
    abstract: str = ""
    # Only structured provider data or a verified record may supply the work DOI.
    doi: str = ""
    published_date: DateValue = None
    updated_date: DateValue = None
    pdf_url: str = ""
    url: str = ""
    categories: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    citations: int = 0
    references: list[str] = field(default_factory=list)
    reference_count: Optional[int] = None
    venue: str = ""
    biblio: BiblioMeta = field(default_factory=BiblioMeta)
    external_ids: ExternalIds = field(default_factory=ExternalIds)
    preprint: PreprintInfo = field(default_factory=PreprintInfo)
    structured_authors: list[AuthorName] = field(default_factory=list)
    authors_abbreviated: bool = False
    pdf_is_direct: bool = True
    is_open_access: Optional[bool] = None
    open_access_licence: str = ""
    repository: str = ""
    resource_type: str = ""
    sources: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.title = (self.title or "").strip()
        self.paper_id = str(self.paper_id or "").strip()
        self.doi = (self.doi or "").strip()
        self.abstract = (self.abstract or "").strip()
        self.pdf_url = (self.pdf_url or "").strip()
        self.url = (self.url or "").strip()
        self.venue = (self.venue or "").strip()
        self.authors = _coerce_authors(self.authors)  # type: ignore[arg-type]
        self.categories = _coerce_str_list(self.categories)  # type: ignore[arg-type]
        self.keywords = _coerce_str_list(self.keywords)  # type: ignore[arg-type]
        self.references = _coerce_str_list(self.references)  # type: ignore[arg-type]
        self.citations = _coerce_citations(self.citations)
        self.reference_count = _coerce_optional_nonneg_int(self.reference_count)

        if self.biblio is None:
            self.biblio = BiblioMeta()
        if self.external_ids is None:
            self.external_ids = ExternalIds()
        if self.preprint is None:
            self.preprint = PreprintInfo()
        self.structured_authors = [
            item
            for item in (
                AuthorName.from_dict(a) if not isinstance(a, AuthorName) else a
                for a in (self.structured_authors or [])
            )
            if item is not None
        ]
        self.authors_abbreviated = bool(self.authors_abbreviated)
        self.pdf_is_direct = bool(self.pdf_is_direct)
        self.open_access_licence = str(self.open_access_licence or "").strip()
        self.repository = str(self.repository or "").strip()
        self.resource_type = str(self.resource_type or "").strip()
        self.sources = _coerce_str_list(self.sources)  # type: ignore[arg-type]
        if self.extra is None:
            self.extra = {}

        if not self.venue:
            status = self.biblio.venue_status.lower()
            if status not in REJECTED_VENUE_STATUSES:
                for candidate in (
                    self.biblio.published_venue,
                    self.biblio.raw_venue,
                    self.biblio.container_title,
                    self.biblio.booktitle,
                    self.biblio.journal,
                ):
                    if candidate:
                        self.venue = candidate
                        break

    # -- identity ---------------------------------------------------------

    def identity_keys(self, *, include_title: bool = True) -> tuple[str, ...]:
        """Equivalence keys that identify this paper across sources."""
        return identity_keys(self, include_title=include_title)

    def arxiv_id(self) -> Optional[PaperId]:
        """Return the arXiv identifier when this record is an arXiv paper."""
        parsed = parse_id(self.paper_id) if self.paper_id else None
        if parsed is not None and parsed.kind == "arxiv":
            return parsed
        if self.external_ids.arxiv_id:
            via_ext = parse_arxiv(self.external_ids.arxiv_id)
            if via_ext is not None:
                return via_ext
        if self.doi:
            via_doi = parse_arxiv_doi(self.doi)
            if via_doi is not None:
                return via_doi
        for candidate in (self.url, self.pdf_url):
            if candidate:
                via_url = parse_id(candidate)
                if via_url.kind == "arxiv":
                    return via_url
        return None

    # -- serialisation ----------------------------------------------------

    def _wire_extra(self) -> dict[str, Any]:
        """Serialize typed metadata alongside custom ``extra`` for CLI JSON."""
        out: dict[str, Any] = dict(self.extra)
        mentions = mentioned_dois(self.abstract)
        if mentions:
            out["abstract_dois"] = list(mentions)
        out.update(self.biblio.to_extra_dict())
        out.update(self.external_ids.to_extra_dict())
        out.update(self.preprint.to_extra_dict())
        if self.structured_authors:
            out["structured_authors"] = [a.to_dict() for a in self.structured_authors]
        if self.authors_abbreviated:
            out["authors_abbreviated"] = True
        if not self.pdf_is_direct:
            out["pdf_is_direct"] = False
        if self.is_open_access is not None:
            out["is_open_access"] = self.is_open_access
        if self.open_access_licence:
            out["open_access_licence"] = self.open_access_licence
        if self.repository:
            out["repository"] = self.repository
        if self.resource_type:
            out["resource_type"] = self.resource_type
        if self.reference_count is not None:
            out["reference_count"] = self.reference_count
        if len(self.sources) > 1:
            out["sources"] = list(self.sources)
        return out

    def to_dict(self) -> dict[str, Any]:
        """Lossless JSON-ready mapping conforming to the CLI schema."""
        return {
            "title": self.title,
            "source": self.source,
            "paper_id": self.paper_id,
            "authors": list(self.authors),
            "abstract": self.abstract,
            "doi": self.doi,
            "published_date": iso_date(self.published_date),
            "updated_date": iso_date(self.updated_date),
            "pdf_url": self.pdf_url,
            "url": self.url,
            "venue": self.venue,
            "categories": list(self.categories),
            "keywords": list(self.keywords),
            "citations": self.citations,
            "references": list(self.references),
            "extra": self._wire_extra(),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Paper":
        raw_extra = payload.get("extra")
        extra_map = dict(raw_extra) if isinstance(raw_extra, Mapping) else {}

        biblio_raw = payload.get("biblio")
        biblio = (
            biblio_raw
            if isinstance(biblio_raw, BiblioMeta)
            else BiblioMeta.from_extra_dict(extra_map)
        )
        ext_raw = payload.get("external_ids")
        external_ids = (
            ext_raw
            if isinstance(ext_raw, ExternalIds)
            else ExternalIds.from_extra_dict(extra_map)
        )
        pre_raw = payload.get("preprint")
        preprint = (
            pre_raw
            if isinstance(pre_raw, PreprintInfo)
            else PreprintInfo.from_extra_dict(extra_map)
        )

        raw_struct = payload.get("structured_authors") or extra_map.get("structured_authors") or []
        structured_authors = [
            item
            for item in (AuthorName.from_dict(entry) for entry in raw_struct)
            if item is not None
        ]

        is_oa = payload.get("is_open_access")
        if is_oa is None:
            if "is_open_access" in extra_map:
                is_oa = bool(extra_map["is_open_access"])
            elif "is_oa" in extra_map:
                is_oa = bool(extra_map["is_oa"])

        pdf_direct = payload.get("pdf_is_direct")
        if pdf_direct is None:
            pdf_direct = extra_map.get("pdf_is_direct", True)

        raw_ref_count = (
            payload.get("reference_count")
            if "reference_count" in payload
            else extra_map.get("reference_count")
        )
        custom_extra = {k: v for k, v in extra_map.items() if k not in _MODELED_EXTRA_KEYS}

        return cls(
            title=str(payload.get("title") or ""),
            source=str(payload.get("source") or ""),
            paper_id=str(payload.get("paper_id") or ""),
            authors=payload.get("authors") or [],  # type: ignore[arg-type]
            abstract=str(payload.get("abstract") or ""),
            doi=str(payload.get("doi") or ""),
            published_date=payload.get("published_date"),
            updated_date=payload.get("updated_date"),
            pdf_url=str(payload.get("pdf_url") or ""),
            url=str(payload.get("url") or ""),
            venue=str(payload.get("venue") or ""),
            categories=payload.get("categories") or [],  # type: ignore[arg-type]
            keywords=payload.get("keywords") or [],  # type: ignore[arg-type]
            citations=payload.get("citations", 0),
            references=payload.get("references") or [],  # type: ignore[arg-type]
            reference_count=raw_ref_count,
            biblio=biblio,
            external_ids=external_ids,
            preprint=preprint,
            structured_authors=structured_authors,
            authors_abbreviated=bool(
                payload.get("authors_abbreviated", extra_map.get("authors_abbreviated", False))
            ),
            pdf_is_direct=bool(pdf_direct),
            is_open_access=is_oa,
            open_access_licence=str(
                payload.get("open_access_licence") or extra_map.get("open_access_licence") or ""
            ),
            repository=str(payload.get("repository") or extra_map.get("repository") or ""),
            resource_type=str(
                payload.get("resource_type") or extra_map.get("resource_type") or ""
            ),
            sources=list(payload.get("sources") or extra_map.get("sources") or []),
            extra=custom_extra,
        )

    def clone(self) -> "Paper":
        return Paper(
            title=self.title,
            source=self.source,
            paper_id=self.paper_id,
            authors=list(self.authors),
            abstract=self.abstract,
            doi=self.doi,
            published_date=self.published_date,
            updated_date=self.updated_date,
            pdf_url=self.pdf_url,
            url=self.url,
            venue=self.venue,
            categories=list(self.categories),
            keywords=list(self.keywords),
            citations=self.citations,
            references=list(self.references),
            reference_count=self.reference_count,
            biblio=self.biblio.clone(),
            external_ids=self.external_ids.clone(),
            preprint=self.preprint.clone(),
            structured_authors=list(self.structured_authors),
            authors_abbreviated=self.authors_abbreviated,
            pdf_is_direct=self.pdf_is_direct,
            is_open_access=self.is_open_access,
            open_access_licence=self.open_access_licence,
            repository=self.repository,
            resource_type=self.resource_type,
            sources=list(self.sources),
            extra=dict(self.extra),
        )

    def with_source(self, source: str) -> "Paper":
        self.source = source
        return self


def to_doi(paper: Paper) -> str:
    """Return the record's DOI, or a DOI mined from its URLs."""
    if paper.doi:
        return paper.doi
    parsed = parse_id(paper.paper_id or paper.url)
    return parsed.value if parsed.kind == DOI else ""


__all__ = [
    "AuthorName",
    "BiblioMeta",
    "ExternalIds",
    "NAME_SUFFIXES",
    "PREPRINT_VENUE_RE",
    "Paper",
    "PreprintInfo",
    "REJECTED_VENUE_STATUSES",
    "SORT_CHOICES",
    "UNPUBLISHED_VENUE_STATUSES",
    "author_surname",
    "clean_markup_text",
    "count_fuzzy_mergeable_duplicates",
    "dedupe",
    "fill_missing_from",
    "first_author_surname",
    "is_preprint_venue",
    "is_published_record",
    "normalize_title_key",
    "postprocess_papers",
    "to_doi",
]
