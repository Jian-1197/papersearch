"""The strongly-typed paper model and cross-source dedupe/merge primitives."""

from __future__ import annotations

import dataclasses
import html
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

from .dates import DateValue, date_sort_key, iso_date
from .ids import (
    DOI,
    PaperId,
    is_arxiv_doi,
    is_preprint_doi,
    is_repository_doi,
    normalise_bare_doi,
    parse_arxiv,
    parse_arxiv_doi,
    parse_core,
    parse_id,
    parse_openalex,
    parse_pmcid,
    parse_zenodo,
    parse_zenodo_doi,
)

logger = logging.getLogger(__name__)

_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:;|\band\b|&)\s*")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v", "phd", "md"})
PREPRINT_VENUE_RE = re.compile(
    r"^(?:arxiv(?:\s*\([^)]*\))?|corr|biorxiv|medrxiv|chemrxiv|ssrn|research square|preprint|submitted\s+to\b.*)$",
    re.IGNORECASE,
)
REJECTED_VENUE_STATUSES = frozenset({"rejected", "withdrawn", "desk_rejected"})
UNPUBLISHED_VENUE_STATUSES = REJECTED_VENUE_STATUSES | frozenset({"submitted"})

_JATS_ABSTRACT_HEADER_RE = re.compile(
    r"^\s*<(?:jats:)?title[^>]*>\s*abstract\s*</(?:jats:)?title>\s*",
    re.IGNORECASE,
)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:(?:jats:)?(?:p|sec|title|abstract|list|list-item|def-list|def-item)|"
    r"p|div|br|li|ul|ol|h[1-6]|tr|td|th|blockquote)\b[^>]*>",
    re.IGNORECASE,
)
_XML_TAG_RE = re.compile(r"<[^>]+>")


def clean_markup_text(raw: str) -> str:
    """Strip JATS/XML/HTML tags and entities while normalizing whitespace."""
    text = str(raw or "")
    if not text:
        return ""
    if "<" in text:
        text = _JATS_ABSTRACT_HEADER_RE.sub("", text)
        text = _BLOCK_TAG_RE.sub(" ", text)
        text = _XML_TAG_RE.sub("", text)
    if "&" in text:
        text = html.unescape(text)
    return " ".join(text.split()).strip()


def _ascii_fold(text: str) -> str:
    """Fold Unicode accents into plain ASCII lowercase."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return decomposed.encode("ascii", "ignore").decode("ascii").lower()


def normalize_title_key(title: str) -> str:
    """Normalise a title for cross-source matching and title verification."""
    folded = _ascii_fold(title)
    return _NON_ALNUM_RE.sub(" ", folded).strip()


def author_surname(author: str) -> str:
    """Extract a normalised surname from 'Given Family' or 'Family, Given'."""
    raw = (author or "").strip()
    if not raw:
        return ""
    if "," in raw:
        candidate = raw.split(",", 1)[0].strip()
    else:
        tokens = [tok for tok in raw.split() if tok]
        while len(tokens) > 1 and (
            (tokens[-1].isdigit() and len(tokens[-1]) == 4)
            or _NON_ALNUM_RE.sub("", _ascii_fold(tokens[-1])) in NAME_SUFFIXES
        ):
            tokens.pop()
        candidate = tokens[-1] if tokens else ""
    return _NON_ALNUM_RE.sub("", _ascii_fold(candidate))


def first_author_surname(authors: Iterable[str]) -> str:
    """Normalised surname of the first author, or '' when absent."""
    for author in authors:
        surname = author_surname(author)
        if surname:
            return surname
    return ""


def is_preprint_venue(venue: str) -> bool:
    """True when ``venue`` is empty or names a preprint repository."""
    text = (venue or "").strip()
    return not text or bool(PREPRINT_VENUE_RE.match(text))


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
        keys: list[str] = []

        def _add(key: str) -> None:
            if key not in keys:
                keys.append(key)

        doi = normalise_bare_doi(self.doi)
        if doi:
            _add(f"doi:{doi}")
            from_doi = parse_arxiv_doi(doi)
            if from_doi is not None:
                _add(f"arxiv:{from_doi.value.lower()}")

        pub_doi = normalise_bare_doi(self.biblio.published_doi)
        if pub_doi:
            _add(f"doi:{pub_doi}")

        arxiv = self.arxiv_id()
        if arxiv is not None:
            _add(f"arxiv:{arxiv.value.lower()}")

        for raw_pmid in (
            self.paper_id if self.paper_id.lower().startswith("pmid:") else "",
            self.external_ids.pmid,
        ):
            cleaned_pmid = raw_pmid.strip().lower().removeprefix("pmid:").strip()
            if cleaned_pmid.isdigit():
                _add(f"pmid:{cleaned_pmid}")

        for raw_pmcid in (self.paper_id, self.external_ids.pmcid):
            parsed_pmcid = parse_pmcid(raw_pmcid)
            if parsed_pmcid is not None:
                _add(f"pmcid:{parsed_pmcid.value.lower()}")

        for raw_oa in (self.paper_id, self.external_ids.openalex_id):
            parsed_oa = parse_openalex(raw_oa)
            if parsed_oa is not None:
                _add(f"openalex:{parsed_oa.value.lower()}")

        for raw_zen in (self.paper_id, self.external_ids.zenodo_id):
            parsed_zen = parse_zenodo(raw_zen)
            if parsed_zen is not None:
                _add(f"zenodo:{parsed_zen.value}")
        if doi:
            from_zdoi = parse_zenodo_doi(doi)
            if from_zdoi is not None:
                _add(f"zenodo:{from_zdoi.value}")

        for raw_core in (self.paper_id, self.external_ids.core_id):
            parsed_core = parse_core(raw_core)
            if parsed_core is not None:
                _add(f"core:{parsed_core.value}")

        if include_title:
            norm_title = normalize_title_key(self.title)
            if norm_title:
                surname = first_author_surname(self.authors)
                _add(f"ntitle:{norm_title}|surname:{surname}")

        if not keys:
            _add(f"id:{self.source}:{self.paper_id.lower()}")
        return tuple(keys)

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


def is_published_record(paper: Paper) -> bool:
    """True when ``paper`` represents a formal published journal/conference/book work."""
    pub_type = paper.biblio.pub_type.lower()
    crossref_type = paper.biblio.crossref_type.lower()
    venue_status = paper.biblio.venue_status.lower()
    if (
        venue_status in UNPUBLISHED_VENUE_STATUSES
        or pub_type in {"preprint", "dataset"}
        or crossref_type == "posted-content"
        or paper.source == "arxiv"
    ):
        return False
    if paper.doi and (is_arxiv_doi(paper.doi) or is_preprint_doi(paper.doi)):
        return False
    if paper.source == "zenodo":
        if paper.resource_type.lower() in {
            "dataset",
            "software",
            "poster",
            "presentation",
            "image",
            "video",
            "other",
        }:
            return False
        return bool(
            pub_type in {"inproceedings", "article", "incollection", "book"}
            and paper.doi
            and not is_repository_doi(paper.doi)
        )
    if venue_status == "accepted":
        return True
    venue = (
        paper.venue
        or paper.biblio.published_venue
        or paper.biblio.container_title
        or paper.biblio.booktitle
        or paper.biblio.journal
    ).strip()
    if venue and not is_preprint_venue(venue):
        return True
    if (
        paper.doi
        and not is_repository_doi(paper.doi)
        and (not pub_type or pub_type in {"inproceedings", "article", "incollection", "book", "techreport", "phdthesis"})
    ):
        return True
    return False


def _publisher_doi(paper: Paper) -> str:
    """Return a lower-cased non-preprint DOI if the record carries one, else ''."""
    doi = normalise_bare_doi(paper.doi)
    if doi and not is_arxiv_doi(doi) and not is_preprint_doi(doi):
        return doi
    return ""


def _conflicts_on_publisher_doi(a: Paper, b: Paper) -> bool:
    """True when two records carry distinct publisher DOIs."""
    doi_a = _publisher_doi(a)
    doi_b = _publisher_doi(b)
    return bool(doi_a and doi_b and doi_a != doi_b)


def fill_missing_from(primary: Paper, secondary: Paper, *, clean_abstract: bool = False) -> None:
    """Fill empty fields on ``primary`` from ``secondary`` without overwriting identity."""
    if not primary.authors and secondary.authors:
        primary.authors = list(secondary.authors)
    elif primary.authors_abbreviated and secondary.authors and not secondary.authors_abbreviated:
        primary.authors = list(secondary.authors)
        primary.authors_abbreviated = False
    if not primary.structured_authors and secondary.structured_authors:
        primary.structured_authors = list(secondary.structured_authors)
    if not primary.abstract and secondary.abstract:
        primary.abstract = (
            clean_markup_text(secondary.abstract) if clean_abstract else secondary.abstract
        )
    if not primary.venue and secondary.venue:
        primary.venue = secondary.venue
    if primary.published_date is None and secondary.published_date is not None:
        primary.published_date = secondary.published_date
    if primary.updated_date is None and secondary.updated_date is not None:
        primary.updated_date = secondary.updated_date
    if not primary.pdf_url and secondary.pdf_url:
        primary.pdf_url = secondary.pdf_url
        primary.pdf_is_direct = secondary.pdf_is_direct
    if not primary.url and secondary.url:
        primary.url = secondary.url
    if secondary.citations > primary.citations:
        primary.citations = secondary.citations
    if primary.reference_count is None and secondary.reference_count is not None:
        primary.reference_count = secondary.reference_count
    if not primary.references and secondary.references:
        primary.references = list(secondary.references)
    if not primary.categories and secondary.categories:
        primary.categories = list(secondary.categories)
    if not primary.keywords and secondary.keywords:
        primary.keywords = list(secondary.keywords)
    if primary.is_open_access is None and secondary.is_open_access is not None:
        primary.is_open_access = secondary.is_open_access
    if not primary.open_access_licence and secondary.open_access_licence:
        primary.open_access_licence = secondary.open_access_licence
    if not primary.repository and secondary.repository:
        primary.repository = secondary.repository
    if not primary.resource_type and secondary.resource_type:
        primary.resource_type = secondary.resource_type

    primary.biblio.merge_from(secondary.biblio, upgrade=False)
    primary.external_ids.merge_from(secondary.external_ids)
    primary.preprint.merge_from(secondary.preprint)

    for key, value in (secondary.extra or {}).items():
        if value in (None, "", [], {}):
            continue
        existing = primary.extra.get(key)
        if existing in (None, "", [], {}):
            primary.extra[key] = value


def _merge_into(primary: Paper, incoming: Paper) -> None:
    """Enrich ``primary`` in place with non-empty or formally published metadata."""
    primary_is_pub = is_published_record(primary)
    incoming_is_pub = is_published_record(incoming)

    for candidate in (primary, incoming):
        arx = candidate.arxiv_id()
        if arx is not None and not primary.external_ids.arxiv_id:
            primary.external_ids.arxiv_id = arx.value

    if incoming.doi:
        incoming_is_arxiv = is_arxiv_doi(incoming.doi)
        can_adopt_doi = False
        if not primary.doi:
            if incoming_is_pub or incoming_is_arxiv or (not primary_is_pub and primary.arxiv_id() is None):
                can_adopt_doi = True
        elif is_arxiv_doi(primary.doi) and not incoming_is_arxiv and incoming_is_pub:
            can_adopt_doi = True
        if can_adopt_doi:
            primary.doi = incoming.doi

    if incoming.venue:
        if is_preprint_venue(primary.venue) and not is_preprint_venue(incoming.venue):
            primary.venue = incoming.venue

    if not primary_is_pub and incoming_is_pub:
        if incoming.title:
            if (
                primary.title
                and normalize_title_key(primary.title) != normalize_title_key(incoming.title)
                and not primary.preprint.preprint_title
            ):
                primary.preprint.preprint_title = primary.title
            primary.title = incoming.title
        if incoming.authors:
            primary.authors = list(incoming.authors)
            if not incoming.authors_abbreviated:
                primary.authors_abbreviated = False
        if incoming.structured_authors:
            primary.structured_authors = list(incoming.structured_authors)
        if incoming.published_date is not None:
            primary.published_date = incoming.published_date
        primary.biblio.merge_from(incoming.biblio, upgrade=True)

    fill_missing_from(primary, incoming)

    sources = list(primary.sources or ([primary.source] if primary.source else []))
    for src in list(incoming.sources or ([incoming.source] if incoming.source else [])):
        if src and src not in sources:
            sources.append(src)
    if len(sources) > 1:
        primary.sources = sources


def dedupe(papers: Iterable[Paper], *, merge_fuzzy: bool = False) -> list[Paper]:
    """Merge duplicates across sources while keeping priority order."""
    key_to_index: dict[str, int] = {}
    slots: list[Optional[Paper]] = []
    ambiguous_titles: set[str] = set()

    def usable_keys(paper: Paper) -> tuple[str, ...]:
        return tuple(
            k
            for k in paper.identity_keys(include_title=merge_fuzzy)
            if not (k.startswith("ntitle:") and k.endswith("|surname:"))
        )

    for raw in papers:
        keys = usable_keys(raw)
        matched_indices: list[int] = []
        for k in keys:
            if k.startswith("ntitle:") and k in ambiguous_titles:
                logger.debug(
                    "dedupe: skipping ambiguous title key %s for %s(%s)",
                    k,
                    raw.source,
                    raw.paper_id,
                )
                continue
            idx = key_to_index.get(k)
            if idx is None or idx in matched_indices:
                continue
            existing = slots[idx]
            if existing is None:
                continue
            if k.startswith("ntitle:") and _conflicts_on_publisher_doi(existing, raw):
                ambiguous_titles.add(k)
                key_to_index.pop(k, None)
                logger.debug(
                    "dedupe: publisher DOI conflict on %s (%s vs %s); keeping separate",
                    k,
                    _publisher_doi(existing),
                    _publisher_doi(raw),
                )
                continue
            matched_indices.append(idx)

        matched_indices.sort()
        if not matched_indices:
            idx = len(slots)
            slots.append(raw.clone())
            for k in keys:
                if k in ambiguous_titles:
                    continue
                key_to_index.setdefault(k, idx)
            continue

        target_idx = matched_indices[0]
        target = slots[target_idx]
        assert target is not None

        for extra_idx in matched_indices[1:]:
            other = slots[extra_idx]
            if other is None:
                continue
            if _conflicts_on_publisher_doi(target, other):
                other_keys = set(usable_keys(other))
                for k in usable_keys(target):
                    if k.startswith("ntitle:") and k in other_keys:
                        ambiguous_titles.add(k)
                        key_to_index.pop(k, None)
                logger.debug(
                    "dedupe: skipping cluster fold due to publisher DOI conflict (%s vs %s)",
                    _publisher_doi(target),
                    _publisher_doi(other),
                )
                continue
            _merge_into(target, other)
            logger.debug(
                "dedupe: folded cluster %s(%s) into %s(%s)",
                other.source,
                other.paper_id,
                target.source,
                target.paper_id,
            )
            slots[extra_idx] = None
            for k, v in list(key_to_index.items()):
                if v == extra_idx:
                    key_to_index[k] = target_idx

        _merge_into(target, raw)
        logger.debug(
            "dedupe: merged %s(%s) into %s(%s)",
            raw.source,
            raw.paper_id,
            target.source,
            target.paper_id,
        )
        for k in set(keys) | set(usable_keys(target)):
            if k in ambiguous_titles:
                continue
            if k.startswith("ntitle:") and k in key_to_index:
                existing_owner = slots[key_to_index[k]]
                if existing_owner is not None and _conflicts_on_publisher_doi(existing_owner, target):
                    ambiguous_titles.add(k)
                    key_to_index.pop(k, None)
                    logger.debug(
                        "dedupe: publisher DOI conflict on %s after merge (%s vs %s)",
                        k,
                        _publisher_doi(existing_owner),
                        _publisher_doi(target),
                    )
                    continue
            key_to_index[k] = target_idx

    return [paper for paper in slots if paper is not None]


def to_doi(paper: Paper) -> str:
    """Return the record's DOI, or a DOI mined from its URLs."""
    if paper.doi:
        return paper.doi
    parsed = parse_id(paper.paper_id or paper.url)
    return parsed.value if parsed.kind == DOI else ""


def count_fuzzy_mergeable_duplicates(papers: Sequence[Paper]) -> int:
    """Return how many extra rows ``dedupe(..., merge_fuzzy=True)`` would collapse."""
    if len(papers) <= 1:
        return 0
    seen_title_keys: set[tuple[str, str]] = set()
    has_candidate = False
    for paper in papers:
        norm_title = normalize_title_key(paper.title)
        surname = first_author_surname(paper.authors)
        if not norm_title or not surname:
            continue
        pair = (norm_title, surname)
        if pair in seen_title_keys:
            has_candidate = True
            break
        seen_title_keys.add(pair)
    if not has_candidate:
        return 0
    return max(0, len(papers) - len(dedupe(papers, merge_fuzzy=True)))


SORT_CHOICES: tuple[str, ...] = ("relevance", "citations", "date")


def postprocess_papers(
    papers: Iterable[Paper],
    *,
    sort: str = "relevance",
    min_citations: Optional[int] = None,
) -> list[Paper]:
    """Filter and sort already-deduplicated papers without altering record identity."""
    if sort not in SORT_CHOICES:
        raise ValueError(
            f"unknown sort {sort!r}; expected one of: {', '.join(SORT_CHOICES)}"
        )
    if min_citations is not None and (
        isinstance(min_citations, bool)
        or not isinstance(min_citations, int)
        or min_citations < 0
    ):
        raise ValueError("min_citations must be a non-negative integer")

    result = list(papers)
    if min_citations is not None:
        result = [paper for paper in result if paper.citations >= min_citations]
    if sort == "citations":
        result.sort(key=lambda paper: paper.citations, reverse=True)
    elif sort == "date":
        result.sort(key=lambda paper: date_sort_key(paper.published_date), reverse=True)
    return result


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
