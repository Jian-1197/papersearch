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

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable, Optional, Union

from .ids import (
    DOI,
    PaperId,
    is_arxiv_doi,
    parse_arxiv,
    parse_arxiv_doi,
    parse_doi,
    parse_id,
    parse_openalex,
    parse_pmcid,
)

logger = logging.getLogger(__name__)

DateValue = Optional[Union[date, datetime, str]]

_AUTHOR_SPLIT_RE = re.compile(r"\s*(?:;|\band\b|&)\s*")
#: 'Zhang, Wei' is ONE author in "Family, Given" form; a comma only separates
#: authors when the string already uses a stronger separator (';', ' and ',
#: '&'). Splitting on a bare uppercase-initial comma turned every such name
#: into two half-names and doubled the author list.
_AUTHOR_COMMA_RE = re.compile(r"\s*,\s*")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_DATE_PREFIX_RE = re.compile(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?")
_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v", "phd", "md"})
_PREPRINT_VENUE_RE = re.compile(
    r"^(?:arxiv(?:\s*\([^)]*\))?|corr|biorxiv|medrxiv|ssrn|preprint|submitted\s+to\b.*)$",
    re.IGNORECASE,
)
_REJECTED_STATUSES = frozenset({"rejected", "withdrawn", "desk_rejected"})
_BIBLIO_EXTRA_KEYS = (
    "pub_type",
    "container_title",
    "booktitle",
    "journal",
    "event",
    "volume",
    "issue",
    "pages",
    "page",
    "article_number",
    "publisher",
    "issn",
    "isbn",
    "bibtex",
    "venue_id",
    "venue_status",
    "published_doi",
    "published_venue",
    "openalex_id",
    "arxiv_id",
    "journal_ref",
    "comment",
)


def _ascii_fold(text: str) -> str:
    """Fold Unicode accents into plain ASCII lowercase."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return decomposed.encode("ascii", "ignore").decode("ascii").lower()


def normalize_title_key(title: str) -> str:
    """Normalise a title for cross-source matching.

    Strips punctuation, LaTeX braces, case and accents so minor formatting
    differences ('Foo: A Bar.' vs 'Foo - A Bar') collapse to one key.
    """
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
        # Strip DBLP homonym disambiguation numbers ('Wei Zhang 0001') and
        # generational suffixes ('John Smith Jr.').
        while len(tokens) > 1 and (
            (tokens[-1].isdigit() and len(tokens[-1]) == 4)
            or _NON_ALNUM_RE.sub("", _ascii_fold(tokens[-1])) in _NAME_SUFFIXES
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


def _is_preprint_venue(venue: str) -> bool:
    text = (venue or "").strip()
    return not text or bool(_PREPRINT_VENUE_RE.match(text))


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
    venue: str = ""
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
        if self.extra is None:
            self.extra = {}
        if not self.venue and self.extra:
            status = str(self.extra.get("venue_status") or "").strip().lower()
            if status not in _REJECTED_STATUSES:
                for key in ("published_venue", "venue", "container_title", "booktitle", "journal"):
                    val = self.extra.get(key)
                    if isinstance(val, str) and val.strip():
                        self.venue = val.strip()
                        break

    # -- identity ---------------------------------------------------------

    def key(self) -> str:
        """Legacy single-key summary (normalised DOI, else title+first author, else id).

        Multi-source deduplication and watch state use 'identity_keys()' so all
        equivalence keys are evaluated consistently. For backwards compatibility,
        the title fallback here keeps whitespace-collapsed lowercase title plus
        raw lowercase first author rather than the full ASCII-folded 'ntitle:'
        format.
        """
        doi = _normalise_doi(self.doi)
        if doi:
            return f"doi:{doi}"
        title = re.sub(r"\s+", " ", self.title).strip().lower()
        if title:
            first = self.authors[0].strip().lower() if self.authors else ""
            return f"title:{title}|first:{first}"
        return f"id:{self.source}:{self.paper_id.lower()}"

    def identity_keys(self, *, include_title: bool = True) -> tuple[str, ...]:
        """Equivalence keys that identify this paper across sources.

        Hard identifiers cover DOI, arXiv stem (including DataCite arXiv DOIs),
        explicit PMID, PMCID and OpenAlex W-ID. When 'include_title' is True,
        a normalised title + first-author surname key is appended for fuzzy
        cross-source matching and topic-watch tracking.
        """
        keys: list[str] = []

        def _add(key: str) -> None:
            if key not in keys:
                keys.append(key)

        doi = _normalise_doi(self.doi)
        if doi:
            _add(f"doi:{doi}")
            from_doi = parse_arxiv_doi(doi)
            if from_doi is not None:
                _add(f"arxiv:{from_doi.value.lower()}")

        extra = self.extra or {}
        pub_doi = _normalise_doi(str(extra.get("published_doi") or ""))
        if pub_doi:
            _add(f"doi:{pub_doi}")

        arxiv = self.arxiv_id()
        if arxiv is not None:
            _add(f"arxiv:{arxiv.value.lower()}")

        # Only accept explicit PMID markers (never bare numeric paper_id, which
        # collides with CORE's integer work IDs).
        for raw_pmid in (
            self.paper_id if self.paper_id.lower().startswith("pmid:") else "",
            str(extra.get("pmid") or ""),
        ):
            cleaned_pmid = raw_pmid.strip().lower().removeprefix("pmid:").strip()
            if cleaned_pmid.isdigit():
                _add(f"pmid:{cleaned_pmid}")

        for raw_pmcid in (self.paper_id, str(extra.get("pmcid") or "")):
            parsed_pmcid = parse_pmcid(raw_pmcid)
            if parsed_pmcid is not None:
                _add(f"pmcid:{parsed_pmcid.value.lower()}")

        for raw_oa in (self.paper_id, str(extra.get("openalex_id") or "")):
            parsed_oa = parse_openalex(raw_oa)
            if parsed_oa is not None:
                _add(f"openalex:{parsed_oa.value.lower()}")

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
        extra_arxiv = (self.extra or {}).get("arxiv_id")
        if isinstance(extra_arxiv, str) and extra_arxiv.strip():
            via_extra = parse_arxiv(extra_arxiv)
            if via_extra is not None:
                return via_extra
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
            "venue": self.venue,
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


def _clone_paper(paper: Paper) -> Paper:
    return Paper(
        title=paper.title,
        source=paper.source,
        paper_id=paper.paper_id,
        authors=list(paper.authors),
        abstract=paper.abstract,
        doi=paper.doi,
        published_date=paper.published_date,
        updated_date=paper.updated_date,
        pdf_url=paper.pdf_url,
        url=paper.url,
        venue=paper.venue,
        categories=list(paper.categories),
        keywords=list(paper.keywords),
        citations=paper.citations,
        references=list(paper.references),
        extra=dict(paper.extra),
    )


def _is_published_record(paper: Paper) -> bool:
    """True when 'paper' appears to come from a formal venue rather than a preprint."""
    extra = paper.extra or {}
    pub_type = str(extra.get("pub_type") or "").strip().lower()
    crossref_type = str(
        extra.get("crossref_type") or extra.get("type_crossref") or ""
    ).strip().lower()
    if pub_type == "preprint" or crossref_type == "posted-content" or paper.source == "arxiv":
        return False
    if pub_type in {"inproceedings", "article", "incollection", "book"}:
        return True
    status = str(extra.get("venue_status") or "").strip().lower()
    if status == "accepted":
        return True
    if paper.venue and not _is_preprint_venue(paper.venue):
        return True
    if paper.doi and not is_arxiv_doi(paper.doi) and paper.source not in {"arxiv", "zenodo"}:
        return True
    return False


def _normalise_doi(raw: str) -> str:
    """Return a bare lower-cased DOI without URL/prefix/trailing punctuation."""
    text = (raw or "").strip()
    if not text:
        return ""
    parsed = parse_doi(text)
    if parsed is not None:
        return parsed.value.lower()
    return text.lower()


def _publisher_doi(paper: Paper) -> str:
    """Return a lower-cased non-arXiv DOI if the record carries one, else ''."""
    doi = _normalise_doi(paper.doi)
    if doi and not is_arxiv_doi(doi):
        return doi
    return ""


def _conflicts_on_publisher_doi(a: Paper, b: Paper) -> bool:
    """True when two records carry distinct non-arXiv publisher DOIs.

    Two papers with the same title and author but different publisher DOIs are
    often distinct editions (e.g. a conference paper and its extended journal
    version) and should not collapse on a title-only match.
    """
    doi_a = _publisher_doi(a)
    doi_b = _publisher_doi(b)
    return bool(doi_a and doi_b and doi_a != doi_b)


def _merge_into(primary: Paper, incoming: Paper) -> None:
    """Enrich 'primary' in place with non-empty or more authoritative metadata.

    First-wins is preserved for primary identity, title and pdf_url so arXiv
    copies keep their native id and direct PDF link, while downstream sources
    contribute published DOI, venue, bibliographic details, citations and
    references that arXiv records lack.
    """
    primary_is_pub = _is_published_record(primary)
    incoming_is_pub = _is_published_record(incoming)

    # Preserve any arXiv stem on extra before a published DOI is attached.
    for candidate in (primary, incoming):
        arx = candidate.arxiv_id()
        if arx is not None and not primary.extra.get("arxiv_id"):
            primary.extra["arxiv_id"] = arx.value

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
        if not primary.venue or (_is_preprint_venue(primary.venue) and not _is_preprint_venue(incoming.venue)):
            primary.venue = incoming.venue

    if not primary.authors and incoming.authors:
        primary.authors = list(incoming.authors)
    if not primary.abstract and incoming.abstract:
        primary.abstract = incoming.abstract
    if primary.published_date is None and incoming.published_date is not None:
        primary.published_date = incoming.published_date
    if primary.updated_date is None and incoming.updated_date is not None:
        primary.updated_date = incoming.updated_date
    if not primary.pdf_url and incoming.pdf_url:
        primary.pdf_url = incoming.pdf_url
    if not primary.url and incoming.url:
        primary.url = incoming.url
    if incoming.citations > primary.citations:
        primary.citations = incoming.citations
    if not primary.references and incoming.references:
        primary.references = list(incoming.references)
    if not primary.categories and incoming.categories:
        primary.categories = list(incoming.categories)
    if not primary.keywords and incoming.keywords:
        primary.keywords = list(incoming.keywords)

    # Merge bibliographic extras: always fill missing keys, and allow a
    # published record to upgrade preprint-only bibliographic metadata.
    for key, value in (incoming.extra or {}).items():
        if key == "sources" or value in (None, "", [], {}):
            continue
        existing = primary.extra.get(key)
        if existing in (None, "", [], {}):
            primary.extra[key] = value
        elif not primary_is_pub and incoming_is_pub and key in _BIBLIO_EXTRA_KEYS:
            primary.extra[key] = value

    # Record provenance only when multiple sources actually merged.
    sources = list(primary.extra.get("sources") or ([primary.source] if primary.source else []))
    for src in list((incoming.extra or {}).get("sources") or ([incoming.source] if incoming.source else [])):
        if src and src not in sources:
            sources.append(src)
    if len(sources) > 1:
        primary.extra["sources"] = sources


def dedupe(papers: Iterable[Paper], *, merge_fuzzy: bool = False) -> list[Paper]:
    """Merge duplicates across sources while keeping priority order.

    By default ('merge_fuzzy=False'), records collapse only on exact hard
    identifiers (DOI, arXiv ID, explicit PMID, PMCID, OpenAlex W-ID). Passing
    'merge_fuzzy=True' also merges on normalised full title + first-author
    surname when both records do not carry conflicting publisher DOIs.
    """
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
            slots.append(_clone_paper(raw))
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


SORT_CHOICES: tuple[str, ...] = ("relevance", "citations", "date")


def _date_sort_key(value: DateValue) -> tuple[int, int, int, int, int, int, int]:
    """Normalize dates/datetimes/strings into a comparable UTC tuple.

    Missing or unparseable dates sort after dated records when descending.
    """
    if not value:
        return (0, 0, 0, 0, 0, 0, 0)
    if isinstance(value, datetime):
        dt = value.astimezone(timezone.utc) if value.tzinfo is not None else value
        return (1, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    if isinstance(value, date):
        return (1, value.year, value.month, value.day, 0, 0, 0)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return (0, 0, 0, 0, 0, 0, 0)
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            match = _DATE_PREFIX_RE.match(text)
            if match:
                year = int(match.group(1))
                month = int(match.group(2)) if match.group(2) else 1
                day = int(match.group(3)) if match.group(3) else 1
                return (1, year, month, day, 0, 0, 0)
            return (0, 0, 0, 0, 0, 0, 0)
        dt = parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed
        return (1, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
    return (0, 0, 0, 0, 0, 0, 0)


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
        result.sort(key=lambda paper: _date_sort_key(paper.published_date), reverse=True)
    return result
