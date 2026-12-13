"""Cross-source title/author matching, edition disambiguation, and record merging."""

from __future__ import annotations

import re
from typing import Optional, Sequence

from ..core.dates import extract_year_from_text
from ..core.ids import is_preprint_doi, normalise_bare_doi
from ..core.model import (
    Paper,
    author_surname,
    clean_markup_text,
    fill_missing_from,
    is_preprint_venue,
    normalize_title_key,
)
from .rules import (
    CONF_VENUE_RE,
    JOURNAL_VENUE_RE,
    STOP_WORDS,
    candidate_venue_blob,
    extract_year,
    is_any_preprint_doi,
    is_conference_chapter,
    is_published_candidate,
    suspicious_institutional_authors,
)

_PUBMED_TRAILING_INITIALS_RE = re.compile(r"^([A-Z]{1,4})\.?$")
_REJECTED_TIER2_PUB_TYPES = frozenset({"book", "techreport", "phdthesis", "dataset"})
_REJECTED_TIER2_RAW_TYPES = frozenset(
    {"book", "monograph", "edited-book", "report", "dissertation", "standard", "dataset"}
)
_CHAPTER_TYPES = frozenset({"book-chapter", "incollection"})
_ACCEPTED_COMMENT_CUE_RE = re.compile(
    r"\b(?:accepted|published|appears in|to appear|camera[- ]ready)\b",
    re.IGNORECASE,
)
_SUBMITTED_COMMENT_RE = re.compile(r"\bsubmitted\s+to\b", re.IGNORECASE)
_GENERIC_VENUE_TOKENS = STOP_WORDS | frozenset(
    {
        "accepted",
        "published",
        "appear",
        "appears",
        "proceedings",
        "proc",
        "conference",
        "conf",
        "symposium",
        "workshop",
        "journal",
        "transactions",
        "trans",
        "vol",
        "volume",
        "no",
        "pp",
        "pages",
        "page",
        "oral",
        "spotlight",
        "poster",
    }
)
_VENUE_FAMILIES: tuple[tuple[str, tuple[re.Pattern[str], ...]], ...] = (
    ("neurips", (re.compile(r"\b(?:neurips|nips)\b", re.I), re.compile(r"neural information processing systems", re.I))),
    ("iclr", (re.compile(r"\biclr\b", re.I), re.compile(r"international conference on learning representations", re.I))),
    ("icml", (re.compile(r"\bicml\b", re.I), re.compile(r"international conference on machine learning", re.I))),
    ("cvpr", (re.compile(r"\bcvpr\b", re.I), re.compile(r"computer vision and pattern recognition", re.I))),
    ("iccv", (re.compile(r"\biccv\b", re.I), re.compile(r"international conference on computer vision", re.I))),
    ("eccv", (re.compile(r"\beccv\b", re.I), re.compile(r"european conference on computer vision", re.I))),
    ("naacl", (re.compile(r"\bnaacl\b", re.I), re.compile(r"north american chapter", re.I))),
    ("eacl", (re.compile(r"\beacl\b", re.I), re.compile(r"european chapter of the association for computational linguistics", re.I))),
    ("acl", (re.compile(r"\bacl\b", re.I), re.compile(r"\bassociation for computational linguistics\b", re.I))),
    ("emnlp", (re.compile(r"\bemnlp\b", re.I), re.compile(r"empirical methods in natural language processing", re.I))),
    ("aaai", (re.compile(r"\baaai\b", re.I), re.compile(r"aaai conference on artificial intelligence", re.I))),
    ("ijcai", (re.compile(r"\bijcai\b", re.I), re.compile(r"international joint conference on artificial intelligence", re.I))),
    ("aistats", (re.compile(r"\baistats\b", re.I), re.compile(r"artificial intelligence and statistics", re.I))),
    ("uai", (re.compile(r"\buai\b", re.I), re.compile(r"uncertainty in artificial intelligence", re.I))),
    ("colt", (re.compile(r"\bcolt\b", re.I), re.compile(r"conference on learning theory", re.I))),
    ("sigmod", (re.compile(r"\bsigmod\b", re.I), re.compile(r"management of data", re.I))),
    ("vldb", (re.compile(r"\bvldb\b", re.I), re.compile(r"very large data bases", re.I))),
    ("kdd", (re.compile(r"\bkdd\b", re.I), re.compile(r"knowledge discovery and data mining", re.I))),
    ("osdi", (re.compile(r"\bosdi\b", re.I), re.compile(r"operating systems design and implementation", re.I))),
    ("sosp", (re.compile(r"\bsosp\b", re.I), re.compile(r"operating systems principles", re.I))),
    ("chi", (re.compile(r"\bchi\b", re.I), re.compile(r"human factors in computing systems", re.I))),
    ("jmlr", (re.compile(r"\bjmlr\b", re.I), re.compile(r"journal of machine learning research", re.I))),
    ("tmlr", (re.compile(r"\btmlr\b", re.I), re.compile(r"transactions on machine learning research", re.I))),
    ("tpami", (re.compile(r"\btpami\b", re.I), re.compile(r"pattern analysis and machine intelligence", re.I))),
    ("interspeech", (re.compile(r"\binterspeech\b", re.I),)),
    ("icassp", (re.compile(r"\bicassp\b", re.I), re.compile(r"acoustics,? speech,? and signal processing", re.I))),
    ("miccai", (re.compile(r"\bmiccai\b", re.I), re.compile(r"medical image computing", re.I))),
    ("nature", (re.compile(r"\bnature\b", re.I),)),
    ("science", (re.compile(r"\bscience\b", re.I),)),
    ("pnas", (re.compile(r"\bpnas\b", re.I), re.compile(r"national academy of sciences", re.I))),
)


def _ascii_alnum_compact(text: str) -> str:
    return normalize_title_key(text).replace(" ", "")


def first_author_signals(paper: Paper) -> tuple[set[str], set[str], set[str], set[str]]:
    """Extract (canonical_surnames, abbrev_surnames, given_initials, abbrev_initials)."""
    canon_surnames: set[str] = set()
    abbrev_surnames: set[str] = set()
    given_initials: set[str] = set()
    abbrev_initials: set[str] = set()

    if paper.structured_authors:
        first_struct = paper.structured_authors[0]
        if first_struct.last_name:
            s = _ascii_alnum_compact(first_struct.last_name)
            if s:
                canon_surnames.add(s)
        if first_struct.first_name:
            ch = _ascii_alnum_compact(first_struct.first_name)[:1]
            if ch:
                given_initials.add(ch)

    if paper.authors:
        raw = (paper.authors[0] or "").strip()
        norm_sur = author_surname(raw)
        if norm_sur:
            canon_surnames.add(norm_sur)
        if "," in raw:
            given_part = raw.split(",", 1)[1].strip()
            ch = _ascii_alnum_compact(given_part)[:1]
            if ch:
                given_initials.add(ch)
        else:
            tokens = [tok for tok in raw.split() if tok]
            if len(tokens) >= 2:
                first_ch = _ascii_alnum_compact(tokens[0])[:1]
                if first_ch:
                    given_initials.add(first_ch)
                match = _PUBMED_TRAILING_INITIALS_RE.match(tokens[-1])
                if match and any(any(c.islower() for c in t) for t in tokens[:-1]):
                    init_ch = _ascii_alnum_compact(match.group(1))[:1]
                    if init_ch:
                        abbrev_initials.add(init_ch)
                    tail_sur = _ascii_alnum_compact(tokens[-2])
                    if tail_sur:
                        abbrev_surnames.add(tail_sur)
                    joined_sur = _ascii_alnum_compact("".join(tokens[:-1]))
                    if joined_sur:
                        abbrev_surnames.add(joined_sur)

    return canon_surnames, abbrev_surnames, given_initials, abbrev_initials


def first_author_matches(left: Paper, right: Paper) -> bool:
    """True when first authors match across full, comma-flipped, or PubMed-abbreviated forms."""
    lc, la, lgi, lai = first_author_signals(left)
    rc, ra, rgi, rai = first_author_signals(right)
    if lc & rc:
        return True
    if (lc & ra) and (not lgi or not rai or bool(lgi & rai)):
        return True
    if (rc & la) and (not rgi or not lai or bool(rgi & lai)):
        return True
    return False


def title_tokens(title: str) -> set[str]:
    return {tok for tok in normalize_title_key(title).split() if len(tok) > 1}


def title_token_jaccard(left: str, right: str) -> float:
    if normalize_title_key(left) == normalize_title_key(right):
        return 1.0
    lt = title_tokens(left)
    rt = title_tokens(right)
    if not lt or not rt:
        return 0.0
    return len(lt & rt) / len(lt | rt)


def _author_surname_set(paper: Paper) -> set[str]:
    """Extract normalized surnames across structured, flat, and PubMed-abbreviated authors."""
    surnames: set[str] = set()
    for struct in paper.structured_authors:
        if struct.last_name:
            norm = _ascii_alnum_compact(struct.last_name)
            if norm:
                surnames.add(norm)
    for raw in paper.authors:
        text = (raw or "").strip()
        if not text:
            continue
        tokens = [tok for tok in text.split() if tok]
        if (
            "," not in text
            and len(tokens) >= 2
            and _PUBMED_TRAILING_INITIALS_RE.match(tokens[-1])
            and any(any(ch.islower() for ch in tok) for tok in tokens[:-1])
        ):
            norm = _ascii_alnum_compact("".join(tokens[:-1]))
            if norm:
                surnames.add(norm)
            tail = _ascii_alnum_compact(tokens[-2])
            if tail:
                surnames.add(tail)
            continue
        norm = author_surname(text)
        if norm:
            surnames.add(norm)
    return surnames


def _tier2_type_allowed(candidate: Paper) -> bool:
    """Reject non-article/non-proceedings reprint anthologies in Tier 2 title search."""
    pub_type = candidate.biblio.pub_type.lower()
    crossref_type = candidate.biblio.crossref_type.lower()
    work_type = candidate.biblio.work_type.lower()
    if (
        pub_type in _REJECTED_TIER2_PUB_TYPES
        or crossref_type in _REJECTED_TIER2_RAW_TYPES
        or work_type in _REJECTED_TIER2_RAW_TYPES
    ):
        return False
    if (
        crossref_type in _CHAPTER_TYPES
        or work_type in _CHAPTER_TYPES
        or pub_type in _CHAPTER_TYPES
    ):
        return is_conference_chapter(candidate)
    return True


def _venue_families(text: str) -> set[str]:
    if not text:
        return set()
    families = {
        family
        for family, patterns in _VENUE_FAMILIES
        if any(pat.search(text) for pat in patterns)
    }
    if "naacl" in families or "eacl" in families:
        # Remove bare 'acl' only if the sole match came from 'naacl'/'eacl' phrase
        if not re.search(r"(?<![a-z])acl\b", text, re.I) and "association for computational linguistics" not in text.lower():
            families.discard("acl")
    return families


def _content_venue_tokens(text: str) -> set[str]:
    return {
        tok
        for tok in normalize_title_key(text).split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in _GENERIC_VENUE_TOKENS
    }


def _tokens_match_with_abbrevs(left: set[str], right: set[str]) -> bool:
    for a in left:
        for b in right:
            if a == b:
                return True
            if len(a) >= 3 and len(b) >= 3 and (a.startswith(b) or b.startswith(a)):
                return True
    return False


def venue_hints_conflict(preprint: Paper, candidate: Paper) -> bool:
    """True when preprint journal_ref/accepted-comment clearly contradicts candidate venue."""
    cand_venue = candidate_venue_blob(candidate)
    if not cand_venue:
        return False

    hint_parts: list[str] = []
    jref = (preprint.preprint.journal_ref or "").strip()
    if jref:
        hint_parts.append(jref)
    comment = (preprint.preprint.comment or "").strip()
    if (
        comment
        and _ACCEPTED_COMMENT_CUE_RE.search(comment)
        and not _SUBMITTED_COMMENT_RE.search(comment)
        and (CONF_VENUE_RE.search(comment) or JOURNAL_VENUE_RE.search(comment))
    ):
        hint_parts.append(comment)

    if not hint_parts:
        return False

    hint_text = " ".join(hint_parts)
    pre_families = _venue_families(hint_text)
    cand_families = _venue_families(cand_venue)
    if pre_families:
        if cand_families:
            if not (pre_families & cand_families):
                return True
        else:
            pre_tokens = _content_venue_tokens(hint_text)
            cand_tokens = _content_venue_tokens(cand_venue)
            if not _tokens_match_with_abbrevs(pre_tokens, cand_tokens):
                return True

    if jref:
        jref_tokens = _content_venue_tokens(jref)
        cand_tokens = _content_venue_tokens(cand_venue)
        if jref_tokens and not (pre_families & cand_families) and not _tokens_match_with_abbrevs(jref_tokens, cand_tokens):
            return True
        ref_year = extract_year_from_text(jref)
        cand_year = extract_year(candidate)
        if ref_year and cand_year and abs(cand_year - ref_year) > 1:
            return True

    return False


def has_identity_conflict(preprint: Paper, candidate: Paper) -> bool:
    """Reject contradictory evidence even for direct DOI or repository links."""
    left, right = preprint.arxiv_id(), candidate.arxiv_id()
    if left and right and left.value.casefold() != right.value.casefold():
        return True
    before, after = extract_year(preprint), extract_year(candidate)
    if before and after and after < before - 1:
        return True
    authors_a, authors_b = _author_surname_set(preprint), _author_surname_set(candidate)
    if authors_a and authors_b and authors_a.isdisjoint(authors_b):
        return True
    if title_tokens(preprint.title) and title_tokens(candidate.title):
        # Explicit links permit modest title edits and late publication.
        if title_token_jaccard(preprint.title, candidate.title) < 0.5:
            return True
    return False


def is_same_paper_for_upgrade(preprint: Paper, candidate: Paper) -> bool:
    """Strict verification before upgrading a preprint to a published candidate."""
    if not is_published_candidate(candidate) or has_identity_conflict(preprint, candidate):
        return False

    pre_arx = preprint.arxiv_id()
    cand_arx = candidate.arxiv_id()
    if pre_arx is not None and cand_arx is not None and pre_arx.value.lower() == cand_arx.value.lower():
        return True

    pre_norm = normalize_title_key(preprint.title)
    cand_norm = normalize_title_key(candidate.title)
    if not pre_norm or not cand_norm:
        return False

    if pre_norm != cand_norm:
        pre_toks = title_tokens(preprint.title)
        cand_toks = title_tokens(candidate.title)
        if len(pre_toks) < 3 or len(cand_toks) < 3:
            return False
        jaccard = len(pre_toks & cand_toks) / len(pre_toks | cand_toks)
        if jaccard < 0.85:
            return False

    if not _tier2_type_allowed(candidate):
        return False

    pre_year = extract_year(preprint)
    cand_year = extract_year(candidate)
    if pre_year and cand_year:
        if cand_year < pre_year - 1 or cand_year - pre_year > 3:
            return False

    if preprint.authors:
        if not candidate.authors:
            return False
        pre_surnames = _author_surname_set(preprint)
        cand_surnames = _author_surname_set(candidate)
        if not pre_surnames or not cand_surnames:
            return False
        shared = len(pre_surnames & cand_surnames)
        if not first_author_matches(preprint, candidate):
            if shared / max(len(pre_surnames), len(cand_surnames)) < 0.6:
                return False
        elif not preprint.authors_abbreviated and not candidate.authors_abbreviated:
            union_size = len(pre_surnames | cand_surnames)
            if union_size and (shared / union_size) < 0.5:
                return False

    if venue_hints_conflict(preprint, candidate):
        return False

    if suspicious_institutional_authors(candidate) and not suspicious_institutional_authors(preprint):
        return False

    return True


def collect_published_matches(preprint: Paper, candidates: Sequence[Paper]) -> list[Paper]:
    return [cand for cand in candidates if is_same_paper_for_upgrade(preprint, cand)]


def score_and_pick_match(preprint: Paper, matches: Sequence[Paper]) -> Optional[Paper]:
    if not matches:
        return None

    def _score(paper: Paper) -> tuple[int, int, int, int, int, int, int, int]:
        has_doi = 1 if (paper.doi and not is_any_preprint_doi(paper.doi)) else 0
        has_venue = 1 if (paper.venue and not is_preprint_venue(paper.venue)) else 0
        exact_title = 1 if normalize_title_key(paper.title) == normalize_title_key(preprint.title) else 0
        clean_authors = 0 if suspicious_institutional_authors(paper) else 1
        has_refs = 1 if ((paper.reference_count or 0) > 0 or bool(paper.references)) else 0
        has_pages = 1 if paper.biblio.pages else 0
        is_crossref = 1 if paper.source == "crossref" else 0
        return (
            exact_title,
            has_doi,
            clean_authors,
            has_refs,
            has_venue,
            has_pages,
            paper.citations,
            is_crossref,
        )

    return max(matches, key=_score)


def collect_distinct_edition_candidates(matches: Sequence[Paper]) -> list[dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}
    for cand in matches:
        doi = (
            cand.biblio.published_doi
            or (cand.doi if cand.doi and not is_any_preprint_doi(cand.doi) else "")
        )
        norm = normalise_bare_doi(doi)
        if not norm or norm in seen:
            continue
        seen[norm] = {
            "doi": doi,
            "venue": cand.venue or cand.biblio.published_venue,
            "year": str(extract_year(cand) or ""),
            "title": cand.title,
        }
    return list(seen.values())


def fill_from_secondary(primary: Paper, secondary: Paper) -> None:
    """Enrich missing fields on ``primary`` from ``secondary`` via shared core helper."""
    fill_missing_from(primary, secondary, clean_abstract=True)


def attach_preprint_trace(published: Paper, preprint: Paper, arxiv_stem: str) -> None:
    """Preserve arXiv / preprint provenance on the upgraded published record."""
    if arxiv_stem and not published.external_ids.arxiv_id:
        published.external_ids.arxiv_id = arxiv_stem
    primary_cat = preprint.preprint.primary_category or (
        preprint.categories[0] if preprint.categories else ""
    )
    if primary_cat and not published.preprint.primary_category:
        published.preprint.primary_category = primary_cat
    if preprint.doi and is_any_preprint_doi(preprint.doi) and not published.preprint.preprint_doi:
        published.preprint.preprint_doi = preprint.doi
    if not published.authors and preprint.authors:
        published.authors = list(preprint.authors)
    if not published.abstract and preprint.abstract:
        published.abstract = clean_markup_text(preprint.abstract)
    if preprint.doi and is_preprint_doi(preprint.doi) and not published.preprint.preprint_doi:
        published.preprint.preprint_doi = preprint.doi
