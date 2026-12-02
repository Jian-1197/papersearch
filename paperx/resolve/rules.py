"""Shared classification rules for publication status, venues, DOIs, and dates."""

from __future__ import annotations

import re
from typing import Optional

from ..core.dates import extract_year_from_text
from ..core.ids import (
    is_arxiv_doi,
    is_preprint_doi,
    is_repository_doi,
    normalise_bare_doi,
)
from ..core.model import (
    Paper,
    clean_markup_text,
    is_preprint_venue,
    is_published_record,
)

STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "of",
        "on",
        "or",
        "over",
        "the",
        "to",
        "toward",
        "towards",
        "under",
        "using",
        "via",
        "with",
    }
)

CONF_VENUE_RE = re.compile(
    r"\b(?:"
    r"proceedings|proc\.|conference|symposium|workshop|colloquium|"
    r"neurips|nips|iclr|icml|cvpr|iccv|eccv|wacv|bmvc|"
    r"acl|emnlp|naacl|eacl|coling|conll|lrec|colm|"
    r"aaai|ijcai|aistats|uai|colt|corl|aamas|"
    r"kdd|sigmod|vldb|icde|sigir|www|wsdm|recsys|cikm|"
    r"osdi|sosp|nsdi|sigcomm|asplos|isca|micro|hpca|eurosys|atc|fast|sc|"
    r"ccs|ndss|usenix|sp|oakland|crypto|eurocrypt|"
    r"pldi|popl|oopsla|icfp|icse|fse|ase|issta|cav|"
    r"stoc|focs|soda|chi|uist|siggraph|miccai|interspeech|icassp"
    r")\b",
    re.IGNORECASE,
)

JOURNAL_VENUE_RE = re.compile(
    r"\b(?:"
    r"journal|transactions|trans\.|letters|review|magazine|annals|archive|"
    r"nature|science|cell|lancet|pnas|jmlr|tmlr|tpami|ijcv|tacl|tosem|tog|tods|tocs"
    r")\b",
    re.IGNORECASE,
)

_OPENREVIEW_TRACK_SUFFIX_RE = re.compile(
    r"\s+(?:oral|spotlight|poster|notable[- ]top[- ]\d+%|best paper|award|accept(?:ed)?)\b.*$",
    re.IGNORECASE,
)

CONFERENCE_SERIES_RE = re.compile(
    r"\b(?:"
    r"lecture notes in computer science|lncs|"
    r"lecture notes in artificial intelligence|lnai|"
    r"lecture notes in business information processing|lnbip|"
    r"communications in computer and information science|ccis|"
    r"ceur workshop proceedings|proceedings|conference|symposium|workshop"
    r")\b",
    re.IGNORECASE,
)

_EXCLUDED_CROSSREF_TYPES = frozenset(
    {
        "peer-review",
        "peer-review-material",
        "component",
        "report-component",
        "figure",
        "dataset",
    }
)

_INSTITUTIONAL_AUTHOR_RE = re.compile(
    r"\b(?:"
    r"school\s+of|department\s+of|dept\.?\s+of|faculty\s+of|college\s+of|"
    r"university\s+of|institute\s+of|academy\s+of|"
    r"(?:state\s+)?key\s+lab(?:oratory)?\s+of|national\s+lab(?:oratory)?\s+of|"
    r"hospital\s+of"
    r")\b"
    r"|(?:\buniversity\b.*,)",
    re.IGNORECASE,
)


def candidate_venue_blob(paper: Paper) -> str:
    """Join all populated venue fields on ``paper`` for type/conference matching."""
    return " ".join(
        x
        for x in (
            paper.venue,
            paper.biblio.container_title,
            paper.biblio.booktitle,
            paper.biblio.published_venue,
            paper.biblio.journal,
            paper.biblio.event,
        )
        if x
    ).strip()


def is_conference_chapter(paper: Paper) -> bool:
    """True when a book-chapter/incollection record belongs to a conference/LNCS series."""
    venue_blob = candidate_venue_blob(paper)
    return bool(
        venue_blob
        and (CONFERENCE_SERIES_RE.search(venue_blob) or CONF_VENUE_RE.search(venue_blob))
    )


def suspicious_institutional_authors(paper: Paper) -> list[str]:
    """Return author strings that look like institutional/affiliation addresses."""
    suspects: list[str] = []
    seen: set[str] = set()
    candidates: list[str] = list(paper.authors)
    for struct in paper.structured_authors:
        if struct.name:
            candidates.append(struct.name)
    for raw in candidates:
        text = " ".join(str(raw or "").split()).strip()
        if not text or text in seen:
            continue
        if _INSTITUTIONAL_AUTHOR_RE.search(text):
            seen.add(text)
            suspects.append(text)
    return suspects


def is_non_published_crossref(paper: Paper) -> bool:
    """True when Crossref explicitly classifies a record as a preprint/posted-content."""
    return (
        paper.biblio.crossref_type.lower() == "posted-content"
        or paper.biblio.pub_type.lower() == "preprint"
    )


def is_any_preprint_doi(doi: str) -> bool:
    """True for arXiv DataCite DOIs and known preprint-server DOIs."""
    return is_arxiv_doi(doi) or is_preprint_doi(doi)


def strip_disqualified_doi(paper: Paper, bad_doi: str) -> None:
    """Remove a Crossref-disqualified DOI (e.g. posted-content) from ``paper`` in place."""
    target = normalise_bare_doi(bad_doi)
    if not target:
        return
    if normalise_bare_doi(paper.doi) == target:
        paper.doi = ""
    if normalise_bare_doi(paper.biblio.published_doi) == target:
        paper.biblio.published_doi = ""
    url = (paper.url or "").strip().lower()
    if url in {f"https://doi.org/{target}", f"http://doi.org/{target}"}:
        paper.url = ""


def is_published_candidate(paper: Paper) -> bool:
    """True when ``paper`` represents a formal published work eligible for resolve."""
    if paper.biblio.crossref_type.lower() in _EXCLUDED_CROSSREF_TYPES:
        return False
    if paper.resource_type.lower() in {"dataset", "software"}:
        return False
    return is_published_record(paper)


def extract_year(paper: Paper) -> Optional[int]:
    """Extract publication year from bibtex_year, published_date, or venue strings."""
    if paper.biblio.bibtex_year.isdigit():
        return int(paper.biblio.bibtex_year)
    if paper.published_date is not None:
        if hasattr(paper.published_date, "year"):
            return int(paper.published_date.year)  # type: ignore[union-attr]
        year = extract_year_from_text(str(paper.published_date))
        if year is not None:
            return year
    for text in (paper.venue, paper.biblio.raw_venue, paper.biblio.venue_id):
        year = extract_year_from_text(text)
        if year is not None:
            return year
    return None


def clean_venue_name(raw: str) -> str:
    """Strip OpenReview award/track suffixes and restore title casing for all-lower venues."""
    text = clean_markup_text(raw)
    if not text:
        return ""
    cleaned = _OPENREVIEW_TRACK_SUFFIX_RE.sub("", text).strip(" -,:;") or text
    if any(ch.isalpha() for ch in cleaned) and cleaned == cleaned.lower():
        words = cleaned.split()
        titled: list[str] = []
        for idx, word in enumerate(words):
            if idx > 0 and word in STOP_WORDS:
                titled.append(word)
            else:
                titled.append(word[:1].upper() + word[1:])
        cleaned = " ".join(titled)
    return cleaned


def infer_entry_type(paper: Paper) -> str:
    """Infer the canonical entry type for ``paper``."""
    pub_type = paper.biblio.pub_type.lower()
    if is_repository_doi(paper.doi):
        return "dataset"
    if paper.source == "zenodo":
        if paper.resource_type.lower() in {
            "dataset",
            "software",
            "poster",
            "presentation",
            "image",
            "video",
            "other",
            "",
        } or not paper.doi:
            return "dataset"
        if pub_type in {"inproceedings", "article", "incollection", "book", "phdthesis", "techreport"}:
            return pub_type
        return "dataset"
    if pub_type in {"inproceedings", "article", "incollection", "book", "phdthesis", "techreport", "dataset"}:
        return pub_type
    if pub_type == "preprint":
        return "misc"

    crossref_type = paper.biblio.crossref_type.lower()
    if crossref_type == "proceedings-article":
        return "inproceedings"
    if crossref_type == "journal-article":
        return "article"
    if crossref_type == "book-chapter":
        return "incollection"
    if crossref_type in {"book", "monograph", "edited-book"}:
        return "book"
    if crossref_type == "report":
        return "techreport"
    if crossref_type == "dissertation":
        return "phdthesis"
    if crossref_type == "posted-content":
        return "misc"

    venue_text = " ".join(
        x
        for x in (
            paper.biblio.booktitle,
            paper.biblio.journal,
            paper.biblio.container_title,
            paper.venue,
            paper.biblio.event,
        )
        if x
    ).strip()

    if paper.biblio.booktitle:
        return "inproceedings"
    if venue_text and not is_preprint_venue(venue_text):
        if CONF_VENUE_RE.search(venue_text) and not JOURNAL_VENUE_RE.search(venue_text):
            return "inproceedings"
        if JOURNAL_VENUE_RE.search(venue_text):
            return "article"
        if CONF_VENUE_RE.search(venue_text):
            return "inproceedings"
        return "article"

    if paper.source == "arxiv" or paper.arxiv_id() is not None or is_any_preprint_doi(paper.doi):
        return "misc"
    return "article"


def display_venue(paper: Paper, entry_type: str) -> str:
    """Pick the cleanest display venue appropriate for ``entry_type``."""
    if entry_type == "inproceedings":
        raw = (
            paper.biblio.booktitle
            or paper.biblio.container_title
            or paper.biblio.published_venue
            or paper.venue
            or paper.biblio.event
            or ""
        )
        return clean_venue_name(raw)
    if entry_type == "article":
        raw = (
            paper.biblio.journal
            or paper.biblio.container_title
            or paper.biblio.published_venue
            or paper.venue
            or ""
        )
        return clean_venue_name(raw)
    if entry_type == "incollection":
        raw = paper.biblio.booktitle or paper.biblio.container_title or paper.venue or ""
        return clean_venue_name(raw)
    return clean_venue_name(paper.venue)


def parse_bibtex_fields(bibtex: str) -> tuple[str, dict[str, str]]:
    """Extract ``(entry_type, {field: value})`` from a single embedded BibTeX entry."""
    text = (bibtex or "").strip()
    header = re.match(r"^@([A-Za-z]+)\s*\{\s*[^,]+,", text)
    if not header:
        return "", {}
    entry_type = header.group(1).lower()
    fields: dict[str, str] = {}
    i = header.end()
    n = len(text)
    while i < n:
        while i < n and text[i] in " \t\r\n,":
            i += 1
        if i >= n or text[i] == "}":
            break
        key_match = re.match(r"([A-Za-z][A-Za-z0-9_-]*)\s*=\s*", text[i:])
        if not key_match:
            break
        key = key_match.group(1).lower()
        i += key_match.end()
        if i >= n:
            break
        if text[i] == "{":
            depth = 1
            start = i + 1
            i += 1
            while i < n and depth > 0:
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                i += 1
            value = text[start : i - 1].strip()
        elif text[i] == '"':
            start = i + 1
            i += 1
            while i < n and not (text[i] == '"' and text[i - 1] != "\\"):
                i += 1
            value = text[start:i].strip()
            i += 1
        else:
            start = i
            while i < n and text[i] not in ",}\r\n":
                i += 1
            value = text[start:i].strip()
        fields[key] = " ".join(value.split())
    return entry_type, fields


def hydrate_from_embedded_bibtex(paper: Paper) -> None:
    """Pull canonical venue/booktitle/year fields out of OpenReview's ``_bibtex``."""
    raw = paper.biblio.bibtex
    if not raw:
        return
    entry_type, fields = parse_bibtex_fields(raw)
    if entry_type in {"inproceedings", "article", "misc", "incollection", "book"}:
        paper.biblio.pub_type = entry_type
    if fields.get("booktitle") and not paper.biblio.booktitle:
        paper.biblio.booktitle = fields["booktitle"]
        if not paper.venue:
            paper.venue = fields["booktitle"]
    if fields.get("journal") and not paper.biblio.journal:
        paper.biblio.journal = fields["journal"]
        if not paper.venue:
            paper.venue = fields["journal"]
    if fields.get("volume") and not paper.biblio.volume:
        paper.biblio.volume = fields["volume"]
    if fields.get("pages") and not paper.biblio.pages:
        paper.biblio.pages = fields["pages"]
    if fields.get("publisher") and not paper.biblio.publisher:
        paper.biblio.publisher = fields["publisher"]
    if fields.get("number") and not paper.biblio.issue:
        paper.biblio.issue = fields["number"]
    if fields.get("year") and fields["year"].isdigit() and not paper.biblio.bibtex_year:
        paper.biblio.bibtex_year = fields["year"]
