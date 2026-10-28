"""The one paper model every layer speaks.

Taken from paper-search-mcp's 'Paper' dataclass -- it was already right --
but hardened in three ways that the search layer needs:

1. No silent string coercion in 'to_dict'. The upstream version joined lists
   with '; ' and stringified 'extra', which made round-tripping lossy.
2. 'authors' accepts a string and splits it, because several connectors hand
   back "A; B; C" and used to stuff that into a one-element list.
3. 'key()' centralises the dedupe identity that upstream scattered across
   'server._paper_unique_key'.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable, Optional, Union

from .ids import DOI, PaperId, parse_id

DateValue = Optional[Union[date, datetime, str]]

_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:;|\band\b|&)\s*")
#: 'Zhang, Wei' is ONE author in "Family, Given" form; a comma only separates
#: authors when the string already uses a stronger separator (';', ' and ',
#: '&'). Splitting on a bare uppercase-initial comma turned every such name
#: into two half-names and doubled the author list.
_AUTHOR_COMMA_RE = re.compile(r"\s*,\s*")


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


def _coerce_citations(value: Any) -> int:
    """Coerce a citation count to a non-negative int.

    'True' is an int subclass, so it must be rejected *before* the int check;
    connectors that default a missing field to a boolean would otherwise
    report a fabricated citation count of 1.
    """
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 0


@dataclass(slots=True)
class Paper:
    """A record from any source, normalised.

    Only 'title' is genuinely required; every connector has gaps and filling
    them with sentinels would make downstream filtering lie.
    """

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
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.title = (self.title or "").strip()
        self.paper_id = str(self.paper_id or "").strip()
        self.doi = (self.doi or "").strip()
        self.abstract = (self.abstract or "").strip()
        self.pdf_url = (self.pdf_url or "").strip()
        self.url = (self.url or "").strip()
        self.authors = _coerce_authors(self.authors)  # type: ignore[arg-type]
        self.categories = _coerce_str_list(self.categories)  # type: ignore[arg-type]
        self.keywords = _coerce_str_list(self.keywords)  # type: ignore[arg-type]
        self.references = _coerce_str_list(self.references)  # type: ignore[arg-type]
        self.citations = _coerce_citations(self.citations)
        if self.extra is None:
            self.extra = {}

    # -- identity ---------------------------------------------------------

    def key(self) -> str:
        """Dedupe identity, mirroring upstream precedence but normalised.

        DOI wins because it is the only cross-provider join key. Title plus
        first author is the fallback; upstream used *all* authors as a raw
        string, which made two records of the same paper disagree whenever one
        source truncated the author list.
        """
        doi = self.doi.strip().lower()
        if doi:
            return f"doi:{doi}"
        title = re.sub(r"\s+", " ", self.title).strip().lower()
        if title:
            first = self.authors[0].strip().lower() if self.authors else ""
            return f"title:{title}|first:{first}"
        return f"id:{self.source}:{self.paper_id.lower()}"

    def arxiv_id(self) -> Optional[PaperId]:
        """Return the arXiv identifier when this record is an arXiv paper."""
        parsed = parse_id(self.paper_id) if self.paper_id else None
        if parsed is not None and parsed.kind == "arxiv":
            return parsed
        for candidate in (self.url, self.pdf_url):
            if candidate:
                via_url = parse_id(candidate)
                if via_url.kind == "arxiv":
                    return via_url
        return None

    # -- serialisation ----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Lossless mapping. Lists stay lists; 'extra' stays a mapping."""
        return {
            "title": self.title,
            "source": self.source,
            "paper_id": self.paper_id,
            "authors": list(self.authors),
            "abstract": self.abstract,
            "doi": self.doi,
            "published_date": _iso(self.published_date),
            "updated_date": _iso(self.updated_date),
            "pdf_url": self.pdf_url,
            "url": self.url,
            "categories": list(self.categories),
            "keywords": list(self.keywords),
            "citations": self.citations,
            "references": list(self.references),
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "Paper":
        known = {f for f in cls.__slots__}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in payload.items() if k in known}
        kwargs.setdefault("title", "")
        kwargs.setdefault("source", "")
        return cls(**kwargs)

    def with_source(self, source: str) -> "Paper":
        self.source = source
        return self


def _iso(value: DateValue) -> str:
    if not value:
        return ""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def dedupe(papers: Iterable[Paper]) -> list[Paper]:
    """Drop duplicates by 'Paper.key()', keeping first occurrence.

    First-wins is deliberate: callers pass sources in priority order, and
    arXiv/CORE records carry better pdf_url values than aggregator copies.
    """
    seen: set[str] = set()
    out: list[Paper] = []
    for paper in papers:
        key = paper.key()
        if key in seen:
            continue
        seen.add(key)
        out.append(paper)
    return out


def to_doi(paper: Paper) -> str:
    """Return the record's DOI, or a DOI mined from its URLs."""
    if paper.doi:
        return paper.doi
    parsed = parse_id(paper.paper_id or paper.url)
    return parsed.value if parsed.kind == DOI else ""
