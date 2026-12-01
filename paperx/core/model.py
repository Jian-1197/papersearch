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

from .ids import DOI, PaperId, is_arxiv_doi, parse_arxiv, parse_arxiv_doi, parse_doi, parse_id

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
_YEAR_IN_TEXT_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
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


def _author_surnames(authors: Iterable[str]) -> frozenset[str]:
    """Set of normalised non-empty surnames for all authors."""
    surnames: set[str] = set()
    for author in authors:
        surname = author_surname(author)
        if surname:
            surnames.add(surname)
    return frozenset(surnames)


def _is_specific_title(norm_title: str) -> bool:
    """True when a normalised title is specific enough for secondary matching."""
    return len(norm_title.split()) >= 3 or len(norm_title) >= 20


def _authors_overlap_sufficient(
    raw_surnames: frozenset[str], existing_surnames: frozenset[str]
) -> bool:
    """Require distinctive author-surname overlap before merging on title alone."""
    shared = len(raw_surnames & existing_surnames)
    if shared == 0:
        return False
    if len(raw_surnames) == 1 and len(existing_surnames) == 1:
        return True
    min_len = min(len(raw_surnames), len(existing_surnames))
    return shared >= 2 and (shared / min_len) >= 0.5


def _paper_year(paper: "Paper") -> Optional[int]:
    """Extract a 4-digit publication year from date or venue metadata, if known."""
    pub = paper.published_date
    if isinstance(pub, (date, datetime)):
        return int(pub.year)
    if isinstance(pub, str):
        text = pub.strip()
        if text:
            match = _DATE_PREFIX_RE.match(text)
            if match:
                return int(match.group(1))
    extra = paper.extra or {}
    bib_year = extra.get("bibtex_year")
    if isinstance(bib_year, str) and bib_year.isdigit() and len(bib_year) == 4:
        return int(bib_year)
    for text in (
        paper.venue,
        str(extra.get("published_venue") or ""),
        str(extra.get("venue") or ""),
    ):
        if not text:
            continue
        match = _YEAR_IN_TEXT_RE.search(text)
        if match:
            return int(match.group(1))
    return None


def _years_compatible(a: "Paper", b: "Paper", *, max_gap: int = 2) -> bool:
    """When both records carry a year, allow preprint/published lag up to 'max_gap'."""
    year_a = _paper_year(a)
    year_b = _paper_year(b)
    if year_a is not None and year_b is not None:
        return abs(year_a - year_b) <= max_gap
    return True


def _bare_title_from_ntitle_key(key: str) -> str:
    if not key.startswith("ntitle:"):
        return ""
    return key.split("|", 1)[0].removeprefix("ntitle:")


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

    def identity_keys(self) -> tuple[str, ...]:
        """All equivalence keys that identify this paper across sources.

        Unlike 'key()' (which returns one canonical string for watch state and
        legacy callers), a paper can carry multiple cross-provider join keys at
        once -- for example an arXiv copy without a publisher DOI and an ACM
        copy with one still share the same normalised title + first-author
        surname, and an OpenAlex record with a DataCite arXiv DOI shares the
        arXiv stem with the native arXiv record.
        """
        keys: list[str] = []
        doi = _normalise_doi(self.doi)
        if doi:
            keys.append(f"doi:{doi}")
            from_doi = parse_arxiv_doi(doi)
            if from_doi is not None:
                keys.append(f"arxiv:{from_doi.value.lower()}")

        pub_doi = _normalise_doi(str((self.extra or {}).get("published_doi") or ""))
        if pub_doi and f"doi:{pub_doi}" not in keys:
            keys.append(f"doi:{pub_doi}")

        arxiv = self.arxiv_id()
        if arxiv is not None:
            arxiv_key = f"arxiv:{arxiv.value.lower()}"
            if arxiv_key not in keys:
                keys.append(arxiv_key)

        norm_title = normalize_title_key(self.title)
        if norm_title:
            surname = first_author_surname(self.authors)
            title_key = f"ntitle:{norm_title}|surname:{surname}"
            if title_key not in keys:
                keys.append(title_key)

        if not keys:
            keys.append(f"id:{self.source}:{self.paper_id.lower()}")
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


def dedupe(papers: Iterable[Paper]) -> list[Paper]:
    """Merge duplicates across sources while keeping priority order.

    First-wins still governs 'source', 'paper_id', 'title' and 'pdf_url' so
    arXiv records retain their reading identity, while duplicates from later
    sources enrich missing DOI, venue, bibliographic details, citations and
    references instead of being silently dropped.
    """
    key_to_index: dict[str, int] = {}
    slots: list[Optional[Paper]] = []
    ambiguous_titles: set[str] = set()
    bare_title_clusters: dict[str, list[int]] = {}
    ambiguous_bare_titles: set[str] = set()

    def mark_bare_title_ambiguous(norm_title: str) -> None:
        if not norm_title:
            return
        ambiguous_bare_titles.add(norm_title)
        bare_key = f"ntitle:{norm_title}|surname:"
        ambiguous_titles.add(bare_key)
        key_to_index.pop(bare_key, None)

    def mark_ntitle_ambiguous(ntitle_key: str) -> None:
        ambiguous_titles.add(ntitle_key)
        key_to_index.pop(ntitle_key, None)
        mark_bare_title_ambiguous(_bare_title_from_ntitle_key(ntitle_key))

    def register_bare_title(paper: Paper, idx: int) -> None:
        norm_title = normalize_title_key(paper.title)
        if not norm_title:
            return
        bucket = bare_title_clusters.setdefault(norm_title, [])
        if idx not in bucket:
            bucket.append(idx)

    for raw in papers:
        keys = raw.identity_keys()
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
                mark_ntitle_ambiguous(k)
                logger.debug(
                    "dedupe: publisher DOI conflict on %s (%s vs %s); keeping separate",
                    k,
                    _publisher_doi(existing),
                    _publisher_doi(raw),
                )
                continue
            matched_indices.append(idx)

        # Conservative secondary same-title matching when first-author surname keys
        # differ due to reordered or missing authors (e.g. OpenReview + CORE).
        if not matched_indices:
            norm_title = normalize_title_key(raw.title)
            if (
                norm_title
                and _is_specific_title(norm_title)
                and norm_title not in ambiguous_bare_titles
            ):
                active = [
                    i for i in bare_title_clusters.get(norm_title, ())
                    if slots[i] is not None
                ]
                if active:
                    conflicting = next(
                        (
                            slots[i]
                            for i in active
                            if slots[i] is not None and _conflicts_on_publisher_doi(slots[i], raw)
                        ),
                        None,
                    )
                    if conflicting is not None:
                        mark_bare_title_ambiguous(norm_title)
                        logger.debug(
                            "dedupe: publisher DOI conflict on bare title %r (%s vs %s); keeping separate",
                            norm_title,
                            _publisher_doi(conflicting),
                            _publisher_doi(raw),
                        )
                    else:
                        raw_surnames = _author_surnames(raw.authors)
                        if raw_surnames:
                            overlap: list[int] = []
                            saw_authored_cluster = False
                            saw_year_mismatch = False
                            for i in active:
                                existing = slots[i]
                                assert existing is not None
                                existing_surnames = _author_surnames(existing.authors)
                                if existing_surnames:
                                    saw_authored_cluster = True
                                if not _years_compatible(existing, raw):
                                    saw_year_mismatch = True
                                    continue
                                if existing_surnames and _authors_overlap_sufficient(
                                    raw_surnames, existing_surnames
                                ):
                                    overlap.append(i)
                            if overlap:
                                matched_indices.extend(overlap)
                                logger.debug(
                                    "dedupe: matched %s(%s) by title+author overlap on %r",
                                    raw.source,
                                    raw.paper_id,
                                    norm_title,
                                )
                            elif saw_authored_cluster or saw_year_mismatch:
                                mark_bare_title_ambiguous(norm_title)
                                logger.debug(
                                    "dedupe: incompatible author surnames or years on same title %r; keeping separate",
                                    norm_title,
                                )
                            elif len(active) == 1:
                                matched_indices.append(active[0])
                                logger.debug(
                                    "dedupe: matched %s(%s) to authorless cluster on specific title %r",
                                    raw.source,
                                    raw.paper_id,
                                    norm_title,
                                )
                        elif len(active) == 1:
                            existing = slots[active[0]]
                            assert existing is not None
                            if _years_compatible(existing, raw):
                                matched_indices.append(active[0])
                                logger.debug(
                                    "dedupe: matched authorless %s(%s) on specific title %r",
                                    raw.source,
                                    raw.paper_id,
                                    norm_title,
                                )
                            else:
                                mark_bare_title_ambiguous(norm_title)
                                logger.debug(
                                    "dedupe: year mismatch for authorless %s(%s) on %r; keeping separate",
                                    raw.source,
                                    raw.paper_id,
                                    norm_title,
                                )

        matched_indices.sort()
        if not matched_indices:
            idx = len(slots)
            cloned = _clone_paper(raw)
            slots.append(cloned)
            for k in keys:
                if k in ambiguous_titles:
                    continue
                key_to_index.setdefault(k, idx)
            register_bare_title(cloned, idx)
            continue

        target_idx = matched_indices[0]
        target = slots[target_idx]
        assert target is not None

        # If this record bridges two earlier clusters (e.g. one had only an
        # arXiv id and another had only a DOI), fold the later cluster into the
        # higher-priority one.
        for extra_idx in matched_indices[1:]:
            other = slots[extra_idx]
            if other is None:
                continue
            if _conflicts_on_publisher_doi(target, other):
                other_keys = set(other.identity_keys())
                for k in target.identity_keys():
                    if k.startswith("ntitle:") and k in other_keys:
                        mark_ntitle_ambiguous(k)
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
            for bucket in bare_title_clusters.values():
                if extra_idx in bucket:
                    bucket[:] = [target_idx if i == extra_idx else i for i in bucket]
                    # Deduplicate while preserving order
                    bucket[:] = list(dict.fromkeys(bucket))

        _merge_into(target, raw)
        logger.debug(
            "dedupe: merged %s(%s) into %s(%s)",
            raw.source,
            raw.paper_id,
            target.source,
            target.paper_id,
        )
        register_bare_title(target, target_idx)
        for k in set(keys) | set(target.identity_keys()):
            if k in ambiguous_titles:
                continue
            if k.startswith("ntitle:") and k in key_to_index:
                existing_owner = slots[key_to_index[k]]
                if existing_owner is not None and _conflicts_on_publisher_doi(existing_owner, target):
                    mark_ntitle_ambiguous(k)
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
