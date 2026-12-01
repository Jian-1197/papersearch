"""Citation resolution and standardised BibTeX / RIS formatting.

This module owns the business logic behind 'paperx cite', keeping the CLI layer
strictly to argument mapping and rendering.

Design rules:

* **Published version first by default.** Giving an arXiv id (or its DataCite
  DOI) resolves the formal journal or conference version when one can be
  verified across Crossref, OpenAlex, and OpenReview; callers that explicitly
  want the preprint pass ``prefer_published=False`` (``--preprint``).
* **Strict match verification on title fallback.** Direct DOI and DataCite
  links are trusted; title-based upgrades require both a high title match and
  author-surname agreement plus year consistency so a preprint is never
  silently upgraded to a different paper.
* **Complete metadata caching via Store(META).** Never construct citations from
  a partial PDF/LaTeX download index that lacks authors or publication date.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

from .core.ids import (
    ARXIV,
    DOI,
    OPENALEX,
    OPENREVIEW,
    PMCID,
    PMID,
    UNKNOWN,
    PaperId,
    is_arxiv_doi,
    parse_arxiv_doi,
    parse_id,
)
from .core.model import (
    Paper,
    author_surname,
    first_author_surname,
    normalize_title_key,
)
from .core.store import META, Store

logger = logging.getLogger(__name__)

META_SCHEMA_VERSION = 2

_STOP_WORDS = frozenset(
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

_CONF_VENUE_RE = re.compile(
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

_JOURNAL_VENUE_RE = re.compile(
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

_PAGE_RANGE_RE = re.compile(r"^([A-Za-z]?\d+)\s*[-–—]\s*([A-Za-z]?\d+)$")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_REJECTED_STATUSES = frozenset({"rejected", "withdrawn", "desk_rejected", "submitted"})
_PREPRINT_VENUE_RE = re.compile(
    r"^(?:arxiv(?:\s*\([^)]*\))?|corr|biorxiv|medrxiv|ssrn|preprint|submitted\s+to\b.*)$",
    re.IGNORECASE,
)

SourceFactory = Callable[[str], Any]


@dataclass(slots=True)
class CitationResult:
    """Resolved citation record for one requested identifier."""

    identifier: str
    paper: Optional[Paper] = None
    bibtex: str = ""
    ris: str = ""
    source: str = ""
    venue: str = ""
    pub_type: str = ""
    doi: str = ""
    upgraded: bool = False
    resolution_note: str = ""
    cached: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        if self.error:
            return {"identifier": self.identifier, "error": self.error}
        payload: dict[str, Any] = {
            "identifier": self.identifier,
            "doi": self.doi,
            "source": self.source,
            "venue": self.venue,
            "pub_type": self.pub_type,
            "upgraded": self.upgraded,
            "cached": self.cached,
            "bibtex": self.bibtex,
            "ris": self.ris,
        }
        if self.resolution_note:
            payload["resolution_note"] = self.resolution_note
        return payload


@dataclass(slots=True)
class _ResolvedRecord:
    paper: Paper
    preprint: Optional[Paper] = None
    upgraded: bool = False
    note: str = ""
    cached: bool = False
    checked_published: bool = True
    error: str = ""


# ------------------------------------------------------------------ public API


def cite_many(
    identifiers: Sequence[str],
    *,
    fmt: str = "bibtex",
    store: Optional[Store] = None,
    prefer_published: bool = True,
    use_cache: bool = True,
    source_factory: Optional[SourceFactory] = None,
) -> list[CitationResult]:
    """Resolve and format citations for one or more identifiers."""
    resolved_store = store or Store.from_settings()
    factory = source_factory or _default_source_factory()
    used_keys: set[str] = set()
    results: list[CitationResult] = []

    for raw in identifiers:
        parsed = parse_id(raw)
        if parsed.kind == UNKNOWN:
            results.append(
                CitationResult(
                    identifier=raw,
                    error=(
                        "unrecognised identifier "
                        "(expected arXiv id, DOI, OpenAlex W-id, OpenReview id/URL, PMID or PMCID)"
                    ),
                )
            )
            continue

        resolved = _resolve_one(
            parsed,
            store=resolved_store,
            prefer_published=prefer_published,
            use_cache=use_cache,
            factory=factory,
        )
        if resolved is None:
            results.append(
                CitationResult(identifier=str(parsed), error="no metadata available")
            )
            continue
        if resolved.error:
            results.append(
                CitationResult(identifier=str(parsed), error=resolved.error)
            )
            continue

        paper = resolved.paper
        entry_type = infer_entry_type(paper)
        bibtex = (
            format_bibtex(paper, used_keys=used_keys) if fmt == "bibtex" else ""
        )
        ris = format_ris(paper) if fmt == "ris" else ""
        results.append(
            CitationResult(
                identifier=str(parsed),
                paper=paper,
                bibtex=bibtex,
                ris=ris,
                source=paper.source,
                venue=_display_venue(paper, entry_type),
                pub_type=entry_type,
                doi=_citation_doi(paper, entry_type),
                upgraded=resolved.upgraded,
                resolution_note=resolved.note,
                cached=resolved.cached,
            )
        )
    return results


def _default_source_factory() -> SourceFactory:
    from .sources import build

    cache: dict[str, Any] = {}

    def _get(name: str) -> Any:
        if name not in cache:
            cache[name] = build(name)
        return cache[name]

    return _get


# ------------------------------------------------------------------ resolution


def _resolve_one(
    identifier: PaperId,
    *,
    store: Store,
    prefer_published: bool,
    use_cache: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    # arXiv DataCite DOIs (10.48550/arXiv.<id>) represent preprints, so treat
    # them identically to bare arXiv identifiers.
    effective_id = identifier
    if identifier.kind == DOI:
        from_doi = parse_arxiv_doi(identifier.value)
        if from_doi is not None:
            effective_id = from_doi

    if use_cache:
        cached = _load_meta_cache(store, effective_id, prefer_published=prefer_published)
        if cached is not None:
            return cached

    if effective_id.kind == ARXIV:
        resolved = _resolve_arxiv(
            effective_id, prefer_published=prefer_published, factory=factory
        )
    elif effective_id.kind == DOI:
        resolved = _resolve_doi(
            effective_id, prefer_published=prefer_published, factory=factory
        )
    elif effective_id.kind == OPENALEX:
        resolved = _resolve_openalex(
            effective_id, prefer_published=prefer_published, factory=factory
        )
    elif effective_id.kind == OPENREVIEW:
        resolved = _resolve_openreview(
            effective_id, prefer_published=prefer_published, factory=factory
        )
    elif effective_id.kind in {PMID, PMCID}:
        resolved = _resolve_europepmc(
            effective_id, prefer_published=prefer_published, factory=factory
        )
    else:
        return None

    if resolved is not None and not resolved.error:
        _save_meta_cache(store, effective_id, resolved)
    return resolved


def _resolve_arxiv(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    arxiv_paper, _err = _checked_call(lambda: factory("arxiv").get_paper_by_id(identifier.versioned))
    if arxiv_paper is None:
        return None

    if not prefer_published:
        return _ResolvedRecord(
            paper=arxiv_paper,
            preprint=arxiv_paper,
            upgraded=False,
            note="preprint explicitly requested",
            checked_published=False,
        )

    published, note, had_error = _upgrade_preprint(arxiv_paper, identifier.value, factory)
    if published is not None:
        return _ResolvedRecord(
            paper=published,
            preprint=arxiv_paper,
            upgraded=True,
            note=note,
            checked_published=True,
        )
    if had_error:
        return _ResolvedRecord(
            paper=arxiv_paper,
            preprint=arxiv_paper,
            upgraded=False,
            note="upgrade check incomplete due to upstream error; emitting arXiv preprint",
            # Do not mark checked_published=True when an upstream failed (e.g.
            # transient 429) so the cache is never poisoned with a false negative.
            checked_published=False,
        )
    return _ResolvedRecord(
        paper=arxiv_paper,
        preprint=arxiv_paper,
        upgraded=False,
        note="no published version found; emitting arXiv preprint",
        checked_published=True,
    )


def _upgrade_preprint(
    preprint: Paper,
    arxiv_stem: str,
    factory: SourceFactory,
) -> tuple[Optional[Paper], str, bool]:
    """Attempt to resolve a formal published version for an arXiv preprint.

    Returns ``(paper_or_none, resolution_note, had_upstream_error)``.
    """
    had_error = False

    # 1. Author-declared publisher DOI on the arXiv record itself.
    if preprint.doi and not is_arxiv_doi(preprint.doi):
        enriched, err = _lookup_published_doi_checked(preprint.doi, factory)
        had_error = had_error or err
        if enriched is not None and _is_published_candidate(enriched):
            _attach_preprint_trace(enriched, preprint, arxiv_stem)
            return enriched, f"upgraded from arXiv:{arxiv_stem} via publisher DOI ({preprint.doi})", False

    # 2. OpenAlex lookup via arXiv's DataCite DOI (single work, multi-location).
    oa_direct, err = _checked_call(
        lambda: factory("openalex").get_paper_by_id(f"doi:10.48550/arXiv.{arxiv_stem}")
    )
    had_error = had_error or err
    if oa_direct is not None:
        upgraded, note, err2 = _promote_openalex_work(
            oa_direct, preprint, arxiv_stem, factory, via="OpenAlex"
        )
        had_error = had_error or err2
        if upgraded is not None:
            return upgraded, note, False

    # 3. OpenAlex title search fallback (handles split Works where the arXiv
    # preprint and the conference proceedings paper are separate OpenAlex ids).
    clean_title = normalize_title_key(preprint.title)
    if clean_title:
        oa_hits, err = _checked_call(
            lambda: factory("openalex").search(clean_title, limit=8)
        )
        had_error = had_error or err
        best = _pick_best_published_match(preprint, oa_hits or [])
        if best is not None:
            upgraded, note, err2 = _promote_openalex_work(
                best, preprint, arxiv_stem, factory, via="OpenAlex title match"
            )
            had_error = had_error or err2
            if upgraded is not None:
                return upgraded, note, False

        # 3b. Crossref title search fallback (keeps DOI-bearing IEEE/ACM/ACL
        # upgrades working even when OpenAlex is rate-limited or missed).
        cr_hits, err = _checked_call(
            lambda: factory("crossref").search(clean_title, limit=5)
        )
        had_error = had_error or err
        best_cr = _pick_best_published_match(preprint, cr_hits or [])
        if best_cr is not None:
            _attach_preprint_trace(best_cr, preprint, arxiv_stem)
            suffix = f" ({best_cr.doi})" if best_cr.doi else ""
            return best_cr, f"upgraded from arXiv:{arxiv_stem} via Crossref title match{suffix}", False

    # 4. OpenReview accepted-paper match (covers ICLR/NeurIPS/ICML/COLM/TMLR
    # venues that do not deposit Crossref DOIs).
    or_hits, err = _checked_call(
        lambda: factory("openreview").search(preprint.title, limit=5, accepted_only=True)
    )
    had_error = had_error or err
    best_or = _pick_best_published_match(preprint, or_hits or [])
    if best_or is not None:
        _hydrate_from_embedded_bibtex(best_or)
        _attach_preprint_trace(best_or, preprint, arxiv_stem)
        return best_or, f"upgraded from arXiv:{arxiv_stem} via OpenReview ({best_or.venue})", False

    return None, "", had_error


def _is_non_published_crossref(paper: Paper) -> bool:
    """True when Crossref explicitly classifies a record as a preprint/posted-content."""
    extra = paper.extra or {}
    crossref_type = str(extra.get("crossref_type") or "").strip().lower()
    pub_type = str(extra.get("pub_type") or "").strip().lower()
    return crossref_type == "posted-content" or pub_type == "preprint"


def _strip_disqualified_doi(paper: Paper, bad_doi: str) -> None:
    """Remove a Crossref-disqualified DOI (e.g. posted-content) from 'paper' in place."""
    target = (bad_doi or "").strip().lower()
    if not target:
        return
    if (paper.doi or "").strip().lower() == target:
        paper.doi = ""
    if paper.extra and str(paper.extra.get("published_doi") or "").strip().lower() == target:
        paper.extra.pop("published_doi", None)
    url = (paper.url or "").strip().lower()
    if url in {f"https://doi.org/{target}", f"http://doi.org/{target}"}:
        paper.url = ""


def _citation_doi(paper: Paper, entry_type: str) -> str:
    """Return the DOI appropriate for 'entry_type' (suppress arXiv DOIs on formal entries)."""
    doi = (paper.doi or "").strip()
    if not doi:
        return ""
    if entry_type != "misc" and is_arxiv_doi(doi):
        return ""
    return doi


def _promote_openalex_work(
    work: Paper,
    preprint: Paper,
    arxiv_stem: str,
    factory: SourceFactory,
    *,
    via: str,
) -> tuple[Optional[Paper], str, bool]:
    pub_doi = (
        str((work.extra or {}).get("published_doi") or "").strip()
        or (work.doi if work.doi and not is_arxiv_doi(work.doi) else "")
    )
    had_error = False
    if pub_doi:
        cr, err = _checked_call(lambda: factory("crossref").get_paper_by_doi(pub_doi))
        had_error = had_error or err
        if cr is not None:
            if _is_published_candidate(cr):
                _fill_from_secondary(cr, work)
                _attach_preprint_trace(cr, preprint, arxiv_stem)
                return cr, f"upgraded from arXiv:{arxiv_stem} via {via} + Crossref ({pub_doi})", False
            if _is_non_published_crossref(cr):
                _strip_disqualified_doi(work, pub_doi)

    if _is_published_candidate(work):
        _attach_preprint_trace(work, preprint, arxiv_stem)
        return work, f"upgraded from arXiv:{arxiv_stem} via {via}", False

    return None, "", had_error


def _resolve_doi(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    paper, _err = _lookup_published_doi_checked(identifier.value, factory)
    if paper is None:
        return None
    return _ResolvedRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=prefer_published,
    )


def _lookup_published_doi_checked(doi: str, factory: SourceFactory) -> tuple[Optional[Paper], bool]:
    cr, err1 = _checked_call(lambda: factory("crossref").get_paper_by_doi(doi))
    if cr is not None:
        return cr, False
    oa, err2 = _checked_call(lambda: factory("openalex").get_paper_by_id(f"doi:{doi}"))
    return oa, (err1 or err2)


def _resolve_openalex(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    work, _err = _checked_call(lambda: factory("openalex").get_paper_by_id(identifier.value))
    if work is None:
        return None

    if prefer_published:
        if work.doi and not is_arxiv_doi(work.doi):
            cr, _err2 = _checked_call(lambda: factory("crossref").get_paper_by_doi(work.doi))
            if cr is not None:
                if _is_published_candidate(cr):
                    _fill_from_secondary(cr, work)
                    return _ResolvedRecord(
                        paper=cr,
                        upgraded=False,
                        note=f"enriched OpenAlex:{identifier.value} via Crossref ({work.doi})",
                        checked_published=True,
                    )
                if _is_non_published_crossref(cr) and _is_published_candidate(work):
                    _strip_disqualified_doi(work, work.doi)
        arx = work.arxiv_id()
        if arx is not None and not _is_published_candidate(work):
            upgraded, note, had_error = _upgrade_preprint(work, arx.value, factory)
            if upgraded is not None:
                return _ResolvedRecord(
                    paper=upgraded,
                    preprint=work,
                    upgraded=True,
                    note=note,
                    checked_published=True,
                )
            if had_error:
                return _ResolvedRecord(
                    paper=work,
                    preprint=work,
                    upgraded=False,
                    note="upgrade check incomplete due to upstream error",
                    checked_published=False,
                )

    return _ResolvedRecord(
        paper=work,
        upgraded=False,
        note="",
        checked_published=prefer_published,
    )


def _resolve_openreview(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    or_error_msg = ""
    paper: Optional[Paper] = None
    try:
        paper = factory("openreview").get_paper_by_id(identifier.value)
    except Exception as exc:
        or_error_msg = str(exc)
        logger.warning("OpenReview direct lookup failed for %s: %s", identifier.value, exc)

    # OpenReview API v2 currently guards /notes behind a challenge for
    # anonymous callers and does not serve API v1 forums (e.g. ICLR 2022).
    # Fall back to OpenAlex's indexed OpenReview landing URL.
    if paper is None:
        forum_url = f"https://openreview.net/forum?id={identifier.value}"
        oa_hits, _err = _checked_call(
            lambda: factory("openalex").search(
                "", limit=3, filter=f"locations.landing_page_url:{forum_url}"
            )
        )
        if oa_hits:
            paper = oa_hits[0]
            note = f"resolved openreview:{identifier.value} via OpenAlex"
            if prefer_published and paper.doi and not is_arxiv_doi(paper.doi):
                cr, _err2 = _checked_call(lambda: factory("crossref").get_paper_by_doi(paper.doi))
                if cr is not None:
                    if _is_published_candidate(cr):
                        _fill_from_secondary(cr, paper)
                        paper = cr
                        note = f"resolved openreview:{identifier.value} via OpenAlex + Crossref ({paper.doi})"
                    elif _is_non_published_crossref(cr) and _is_published_candidate(paper):
                        _strip_disqualified_doi(paper, paper.doi)
            return _ResolvedRecord(
                paper=paper,
                upgraded=False,
                note=note,
                checked_published=prefer_published,
            )
        if or_error_msg and "challenge" in or_error_msg.lower():
            return _ResolvedRecord(
                paper=Paper(title="", source="openreview"),
                error=(
                    f"{or_error_msg}, and OpenAlex has no indexed record for this forum URL; "
                    "try citing by arXiv id, DOI, or OpenAlex W-id"
                ),
            )
        return None

    _hydrate_from_embedded_bibtex(paper)
    if prefer_published and paper.doi and not is_arxiv_doi(paper.doi):
        cr, _err = _checked_call(lambda: factory("crossref").get_paper_by_doi(paper.doi))
        if cr is not None and _is_published_candidate(cr):
            _fill_from_secondary(cr, paper)
            return _ResolvedRecord(
                paper=cr,
                upgraded=False,
                note=f"enriched OpenReview:{identifier.value} via Crossref ({paper.doi})",
                checked_published=True,
            )
    return _ResolvedRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=prefer_published,
    )


def _resolve_europepmc(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[_ResolvedRecord]:
    paper, _err = _checked_call(lambda: factory("europepmc").get_paper_by_id(identifier.value))
    if paper is None:
        return None
    if prefer_published and paper.doi and not is_arxiv_doi(paper.doi):
        cr, _err2 = _checked_call(lambda: factory("crossref").get_paper_by_doi(paper.doi))
        if cr is not None and _is_published_candidate(cr):
            _fill_from_secondary(cr, paper)
            return _ResolvedRecord(
                paper=cr,
                upgraded=False,
                note=f"enriched {identifier} via Crossref ({paper.doi})",
                checked_published=True,
            )
    return _ResolvedRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=prefer_published,
    )


def _checked_call(fn: Callable[[], Any]) -> tuple[Any, bool]:
    """Run an upstream call, returning (result, failed)."""
    try:
        return fn(), False
    except Exception as exc:
        logger.warning("citation metadata lookup failed: %s", exc)
        return None, True


# ------------------------------------------------------------------ matching


def _is_published_candidate(paper: Paper) -> bool:
    """True when 'paper' represents a formal published journal/conference work."""
    extra = paper.extra or {}
    pub_type = str(extra.get("pub_type") or "").strip().lower()
    status = str(extra.get("venue_status") or "").strip().lower()
    if status in _REJECTED_STATUSES or pub_type == "preprint":
        return False
    if paper.source == "arxiv":
        return False
    if status == "accepted":
        return True
    venue = (
        paper.venue
        or str(extra.get("published_venue") or "")
        or str(extra.get("container_title") or "")
        or str(extra.get("booktitle") or "")
        or str(extra.get("journal") or "")
    ).strip()
    if venue and not _PREPRINT_VENUE_RE.match(venue):
        return True
    if paper.doi and not is_arxiv_doi(paper.doi) and pub_type in {
        "inproceedings",
        "article",
        "incollection",
        "book",
    }:
        return True
    return False


def _title_tokens(title: str) -> set[str]:
    return {tok for tok in normalize_title_key(title).split() if len(tok) > 1}


def _is_same_paper_for_upgrade(preprint: Paper, candidate: Paper) -> bool:
    """Strict verification before upgrading a preprint to a published candidate."""
    if not _is_published_candidate(candidate):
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
        pre_toks = _title_tokens(preprint.title)
        cand_toks = _title_tokens(candidate.title)
        if len(pre_toks) < 3 or len(cand_toks) < 3:
            return False
        overlap = len(pre_toks & cand_toks)
        jaccard = overlap / len(pre_toks | cand_toks)
        if jaccard < 0.85:
            return False

    # Author surname verification whenever both sides carry authors.
    if preprint.authors and candidate.authors:
        pre_first = first_author_surname(preprint.authors)
        cand_first = first_author_surname(candidate.authors)
        if pre_first and cand_first and pre_first != cand_first:
            pre_surnames = {author_surname(a) for a in preprint.authors if author_surname(a)}
            cand_surnames = {author_surname(a) for a in candidate.authors if author_surname(a)}
            if not pre_surnames or not cand_surnames:
                return False
            shared = len(pre_surnames & cand_surnames)
            if shared / min(len(pre_surnames), len(cand_surnames)) < 0.6:
                return False

    # A formally published version should not predate the preprint by > 1 year.
    pre_year = _extract_year(preprint)
    cand_year = _extract_year(candidate)
    if pre_year and cand_year and cand_year < pre_year - 1:
        return False

    return True


def _pick_best_published_match(preprint: Paper, candidates: Sequence[Paper]) -> Optional[Paper]:
    matches = [cand for cand in candidates if _is_same_paper_for_upgrade(preprint, cand)]
    if not matches:
        return None

    def _score(paper: Paper) -> tuple[int, int, int, int]:
        extra = paper.extra or {}
        has_doi = 1 if (paper.doi and not is_arxiv_doi(paper.doi)) else 0
        has_venue = 1 if (paper.venue and not _PREPRINT_VENUE_RE.match(paper.venue)) else 0
        exact_title = 1 if normalize_title_key(paper.title) == normalize_title_key(preprint.title) else 0
        has_pages = 1 if (extra.get("pages") or extra.get("page")) else 0
        return (exact_title, has_doi, has_venue, has_pages)

    matches.sort(key=_score, reverse=True)
    return matches[0]


def _fill_from_secondary(primary: Paper, secondary: Paper) -> None:
    if not primary.authors and secondary.authors:
        primary.authors = list(secondary.authors)
    if not primary.venue and secondary.venue:
        primary.venue = secondary.venue
    if primary.published_date is None and secondary.published_date is not None:
        primary.published_date = secondary.published_date
    if not primary.url and secondary.url:
        primary.url = secondary.url
    for key in ("volume", "issue", "pages", "page", "publisher", "booktitle", "journal", "bibtex"):
        if not primary.extra.get(key) and secondary.extra.get(key):
            primary.extra[key] = secondary.extra[key]


def _attach_preprint_trace(published: Paper, preprint: Paper, arxiv_stem: str) -> None:
    published.extra.setdefault("arxiv_id", arxiv_stem)
    primary_cat = (preprint.extra or {}).get("primary_category") or (
        preprint.categories[0] if preprint.categories else ""
    )
    if primary_cat:
        published.extra.setdefault("primary_category", primary_cat)
    if not published.authors and preprint.authors:
        published.authors = list(preprint.authors)


# ------------------------------------------------------------------ META cache


def _load_meta_cache(
    store: Store, identifier: PaperId, *, prefer_published: bool
) -> Optional[_ResolvedRecord]:
    artifact = store.lookup(identifier, META)
    if artifact is None:
        return None
    try:
        payload = json.loads(artifact.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != META_SCHEMA_VERSION:
        return None
    if payload.get("id_kind") != identifier.kind:
        return None

    checked_published = bool(payload.get("checked_published", False))
    if prefer_published and not checked_published:
        return None

    paper_dict = payload.get("paper")
    preprint_dict = payload.get("preprint")
    if not isinstance(paper_dict, dict):
        return None
    paper = Paper.from_dict(paper_dict)
    preprint = Paper.from_dict(preprint_dict) if isinstance(preprint_dict, dict) else None

    if not prefer_published and preprint is not None:
        return _ResolvedRecord(
            paper=preprint,
            preprint=preprint,
            upgraded=False,
            note="preprint explicitly requested",
            cached=True,
            checked_published=checked_published,
        )

    return _ResolvedRecord(
        paper=paper,
        preprint=preprint,
        upgraded=bool(payload.get("upgraded", False)),
        note=str(payload.get("note") or ""),
        cached=True,
        checked_published=checked_published,
    )


def _save_meta_cache(store: Store, identifier: PaperId, record: _ResolvedRecord) -> None:
    # Never let an incomplete/unchecked preprint write clobber an already
    # cached upgraded published version.
    if not record.checked_published:
        existing = _load_meta_cache(store, identifier, prefer_published=True)
        if existing is not None and existing.upgraded:
            return
    payload = {
        "schema_version": META_SCHEMA_VERSION,
        "id_kind": identifier.kind,
        "id_value": identifier.value,
        "checked_published": record.checked_published,
        "upgraded": record.upgraded,
        "note": record.note,
        "paper": record.paper.to_dict(),
        "preprint": record.preprint.to_dict() if record.preprint is not None else None,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    try:
        artifact = store.put_bytes(raw, kind=META)
        store.bind(
            identifier,
            META,
            artifact,
            source=record.paper.source,
            title=record.paper.title,
            upgraded=record.upgraded,
        )
    except Exception as exc:
        logger.debug("could not cache citation metadata for %s: %s", identifier, exc)


# ------------------------------------------------------------------ BibTeX parsing helper


def _parse_bibtex_fields(bibtex: str) -> tuple[str, dict[str, str]]:
    """Extract (entry_type, {field: value}) from a single BibTeX entry."""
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


def _hydrate_from_embedded_bibtex(paper: Paper) -> None:
    """Pull canonical venue/booktitle/year fields out of OpenReview's _bibtex."""
    raw = str((paper.extra or {}).get("bibtex") or "").strip()
    if not raw:
        return
    entry_type, fields = _parse_bibtex_fields(raw)
    if entry_type in {"inproceedings", "article", "misc", "incollection", "book"}:
        paper.extra["pub_type"] = entry_type
    if fields.get("booktitle") and not paper.extra.get("booktitle"):
        paper.extra["booktitle"] = fields["booktitle"]
        if not paper.venue:
            paper.venue = fields["booktitle"]
    if fields.get("journal") and not paper.extra.get("journal"):
        paper.extra["journal"] = fields["journal"]
        if not paper.venue:
            paper.venue = fields["journal"]
    for key in ("volume", "pages", "publisher"):
        if fields.get(key) and not paper.extra.get(key):
            paper.extra[key] = fields[key]
    if fields.get("number") and not paper.extra.get("issue"):
        paper.extra["issue"] = fields["number"]
    if fields.get("year") and fields["year"].isdigit():
        paper.extra.setdefault("bibtex_year", fields["year"])


# ------------------------------------------------------------------ formatting


def _extract_year(paper: Paper) -> Optional[int]:
    extra = paper.extra or {}
    bib_year = extra.get("bibtex_year")
    if isinstance(bib_year, str) and bib_year.isdigit():
        return int(bib_year)
    if paper.published_date is not None:
        if hasattr(paper.published_date, "year"):
            return int(paper.published_date.year)
        match = _YEAR_RE.search(str(paper.published_date))
        if match:
            return int(match.group(1))
    for text in (paper.venue, str(extra.get("venue") or ""), str(extra.get("venue_id") or "")):
        match = _YEAR_RE.search(text)
        if match:
            return int(match.group(1))
    return None


def _clean_venue_name(raw: str) -> str:
    text = " ".join((raw or "").split()).strip()
    if not text:
        return ""
    cleaned = _OPENREVIEW_TRACK_SUFFIX_RE.sub("", text).strip(" -,:;") or text
    # OpenAlex stores a few conference names entirely in lowercase (e.g.
    # "neural information processing systems"). Title-case those cleanly
    # while leaving mixed-case names untouched.
    if any(ch.isalpha() for ch in cleaned) and cleaned == cleaned.lower():
        words = cleaned.split()
        titled: list[str] = []
        for idx, word in enumerate(words):
            if idx > 0 and word in _STOP_WORDS:
                titled.append(word)
            else:
                titled.append(word[:1].upper() + word[1:])
        cleaned = " ".join(titled)
    return cleaned


def infer_entry_type(paper: Paper) -> str:
    """Infer the standard BibTeX entry type for 'paper'."""
    extra = paper.extra or {}
    pub_type = str(extra.get("pub_type") or "").strip().lower()
    if pub_type in {"inproceedings", "article", "incollection", "book", "phdthesis", "techreport"}:
        return pub_type
    if pub_type == "preprint":
        return "misc"

    crossref_type = str(extra.get("crossref_type") or "").strip().lower()
    if crossref_type == "proceedings-article":
        return "inproceedings"
    if crossref_type == "journal-article":
        return "article"
    if crossref_type == "posted-content":
        return "misc"

    venue_text = " ".join(
        str(x)
        for x in (
            extra.get("booktitle") or "",
            extra.get("journal") or "",
            extra.get("container_title") or "",
            paper.venue,
            extra.get("event") or "",
        )
        if x
    ).strip()

    if extra.get("booktitle"):
        return "inproceedings"
    if venue_text and not _PREPRINT_VENUE_RE.match(venue_text):
        if _CONF_VENUE_RE.search(venue_text) and not _JOURNAL_VENUE_RE.search(venue_text):
            return "inproceedings"
        if _JOURNAL_VENUE_RE.search(venue_text):
            return "article"
        if _CONF_VENUE_RE.search(venue_text):
            return "inproceedings"
        return "article"

    if paper.source == "arxiv" or paper.arxiv_id() is not None:
        return "misc"
    return "article"


def _display_venue(paper: Paper, entry_type: str) -> str:
    extra = paper.extra or {}
    if entry_type == "inproceedings":
        raw = (
            extra.get("booktitle")
            or extra.get("container_title")
            or extra.get("published_venue")
            or paper.venue
            or extra.get("event")
            or ""
        )
        return _clean_venue_name(str(raw))
    if entry_type == "article":
        raw = (
            extra.get("journal")
            or extra.get("container_title")
            or extra.get("published_venue")
            or paper.venue
            or ""
        )
        return _clean_venue_name(str(raw))
    if entry_type == "incollection":
        raw = extra.get("booktitle") or extra.get("container_title") or paper.venue or ""
        return _clean_venue_name(str(raw))
    return _clean_venue_name(paper.venue)


def make_citekey(paper: Paper, *, used_keys: Optional[set[str]] = None) -> str:
    """Generate a readable, ASCII, collision-free BibTeX citekey.

    Shape: '<first_author_surname><year><first_significant_title_word>', e.g.
    'vaswani2017attention'. Collisions within a batch get a/b/c suffixes.
    """
    surname = first_author_surname(paper.authors) or "anon"
    year_int = _extract_year(paper)
    year = str(year_int) if year_int else "nd"

    title_word = ""
    for token in normalize_title_key(paper.title).split():
        if token not in _STOP_WORDS and len(token) > 1:
            title_word = token
            break
    if not title_word:
        tokens = normalize_title_key(paper.title).split()
        title_word = tokens[0] if tokens else ""

    base = f"{surname}{year}{title_word}"
    if used_keys is None:
        return base

    key = base
    suffix_idx = 0
    while key in used_keys:
        if suffix_idx < 26:
            suffix = chr(ord("a") + suffix_idx)
        else:
            suffix = f"_{suffix_idx - 25}"
        key = f"{base}{suffix}"
        suffix_idx += 1
    used_keys.add(key)
    return key


def _segment_needs_case_protection(segment: str) -> bool:
    if len(segment) < 2:
        return False
    upper_count = sum(1 for ch in segment if ch.isupper())
    if upper_count >= 2:
        return True
    # Internal uppercase after a lowercase letter or digit: e.g. '3D', 'PyTorch', 'iOS', 'nnU'.
    return any(
        ch.isupper() and idx > 0 and (segment[idx - 1].islower() or segment[idx - 1].isdigit())
        for idx, ch in enumerate(segment)
    )


def _needs_case_protection(word: str) -> bool:
    """True when 'word' is an acronym or mixed-case identifier BibTeX would mangle.

    Evaluated per hyphenated segment so normal hyphenated title words like
    'Low-Rank' or 'Self-Supervised' are not braced, while 'GPT-4', 'U-Net',
    'nnU-Net', 'LLM-based' and '3D-Aware' are protected cleanly.
    """
    core = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", word)
    if len(core) < 2:
        return False
    segments = [seg for seg in core.split("-") if seg]
    if len(segments) > 1:
        # Single-letter uppercase prefix before a hyphen like 'U-Net' or 'Q-Learning'
        # also needs protection so BibTeX doesn't turn it into 'u-net'.
        if len(segments[0]) == 1 and segments[0].isupper():
            return True
        return any(_segment_needs_case_protection(seg) for seg in segments)
    return _segment_needs_case_protection(core)


def _protect_title_word(token: str) -> str:
    # Preserve leading/trailing punctuation outside the braces.
    match = re.match(r"^([^A-Za-z0-9]*)(.*?)([^A-Za-z0-9]*)$", token)
    if not match:
        return token
    lead, core, trail = match.groups()
    if not core or not _needs_case_protection(core):
        return token
    return f"{lead}{{{core}}}{trail}"


def _escape_plain_segment(segment: str, *, protect_caps: bool) -> str:
    # Escape LaTeX specials unless already escaped with a backslash.
    escaped = re.sub(r"(?<!\\)([&%#_])", r"\\\1", segment)
    if not protect_caps:
        return escaped
    parts = re.split(r"(\s+)", escaped)
    return "".join(
        _protect_title_word(part) if part and not part.isspace() else part
        for part in parts
    )


def _format_bibtex_value(value: str, *, protect_caps: bool = False) -> str:
    """Normalise whitespace, escape LaTeX specials, and preserve existing braces/math."""
    flat = " ".join(str(value or "").split())
    if not flat:
        return ""

    out: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(flat)

    def _flush() -> None:
        if buf:
            out.append(_escape_plain_segment("".join(buf), protect_caps=protect_caps))
            buf.clear()

    while i < n:
        ch = flat[i]
        # Preserve inline math spans verbatim.
        if ch == "$" and (i == 0 or flat[i - 1] != "\\"):
            end = i + 1
            while end < n and not (flat[end] == "$" and flat[end - 1] != "\\"):
                end += 1
            if end < n:
                _flush()
                out.append(flat[i : end + 1])
                i = end + 1
                continue
        # Preserve already-balanced brace groups verbatim.
        if ch == "{" and (i == 0 or flat[i - 1] != "\\"):
            depth = 1
            end = i + 1
            while end < n and depth > 0:
                if flat[end] == "{" and flat[end - 1] != "\\":
                    depth += 1
                elif flat[end] == "}" and flat[end - 1] != "\\":
                    depth -= 1
                end += 1
            if depth == 0:
                _flush()
                out.append(flat[i:end])
                i = end
                continue
        buf.append(ch)
        i += 1

    _flush()
    text = "".join(out)
    # Guard against stray unmatched braces that would break .bib parsing.
    depth = 0
    balanced: list[str] = []
    for ch in text:
        if ch == "{":
            depth += 1
            balanced.append(ch)
        elif ch == "}":
            if depth > 0:
                depth -= 1
                balanced.append(ch)
        else:
            balanced.append(ch)
    if depth > 0:
        balanced.append("}" * depth)
    return "".join(balanced)


def _normalize_pages(raw: str) -> str:
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    match = _PAGE_RANGE_RE.match(text)
    if match:
        return f"{match.group(1)}--{match.group(2)}"
    return text


def format_bibtex(
    paper: Paper,
    *,
    citekey: str = "",
    used_keys: Optional[set[str]] = None,
) -> str:
    """Format a Paper as a clean, publication-grade BibTeX entry."""
    key = citekey or make_citekey(paper, used_keys=used_keys)
    entry_type = infer_entry_type(paper)
    extra = paper.extra or {}
    year = _extract_year(paper)
    venue = _display_venue(paper, entry_type)

    fields: list[tuple[str, str]] = []
    if paper.title:
        fields.append(("title", _format_bibtex_value(paper.title, protect_caps=True)))
    if paper.authors:
        clean_authors = [
            _format_bibtex_value(author, protect_caps=False) for author in paper.authors
        ]
        fields.append(("author", " and ".join(a for a in clean_authors if a)))

    if entry_type == "inproceedings" and venue:
        fields.append(("booktitle", _format_bibtex_value(venue)))
    elif entry_type == "article" and venue:
        fields.append(("journal", _format_bibtex_value(venue)))
    elif entry_type == "incollection" and venue:
        fields.append(("booktitle", _format_bibtex_value(venue)))

    if year:
        fields.append(("year", str(year)))

    volume = str(extra.get("volume") or "").strip()
    issue = str(extra.get("issue") or "").strip()
    pages = _normalize_pages(str(extra.get("pages") or extra.get("page") or ""))
    article_number = str(extra.get("article_number") or "").strip()
    publisher = str(extra.get("publisher") or "").strip()

    if volume and not (entry_type == "inproceedings" and year and volume == str(year)):
        fields.append(("volume", _format_bibtex_value(volume)))
    if issue:
        fields.append(("number", _format_bibtex_value(issue)))
    if pages:
        fields.append(("pages", pages))
    elif article_number:
        fields.append(("articleno", _format_bibtex_value(article_number)))
    if publisher and entry_type in {"inproceedings", "incollection", "book"}:
        fields.append(("publisher", _format_bibtex_value(publisher)))

    doi = _citation_doi(paper, entry_type)
    if doi and not is_arxiv_doi(doi):
        fields.append(("doi", doi))

    # Standard arXiv preprint fields when emitting a preprint entry.
    arx = paper.arxiv_id()
    if entry_type == "misc" and arx is not None:
        fields.append(("eprint", arx.value))
        fields.append(("archivePrefix", "arXiv"))
        primary_class = str(extra.get("primary_category") or "").strip() or (
            paper.categories[0] if paper.categories else ""
        )
        if primary_class:
            fields.append(("primaryClass", primary_class))
        url = f"https://arxiv.org/abs/{arx.value}"
    else:
        url = paper.url.strip() or (
            f"https://doi.org/{doi}" if doi else ""
        )

    if url:
        fields.append(("url", url))

    lines = [f"@{entry_type}{{{key},"]
    for name, value in fields:
        lines.append(f"  {name} = {{{value}}},")
    lines.append("}")
    return "\n".join(lines)


def format_ris(paper: Paper) -> str:
    """Format a Paper as a standard RIS record."""
    entry_type = infer_entry_type(paper)
    ris_type = {
        "inproceedings": "CONF",
        "article": "JOUR",
        "incollection": "CHAP",
        "book": "BOOK",
        "phdthesis": "THES",
        "techreport": "RPRT",
        "misc": "UNPB" if paper.arxiv_id() is not None else "GEN",
    }.get(entry_type, "GEN")

    extra = paper.extra or {}
    venue = _display_venue(paper, entry_type)
    year = _extract_year(paper)

    lines = [f"TY  - {ris_type}"]
    if paper.title:
        lines.append(f"TI  - {' '.join(paper.title.split())}")
    for author in paper.authors:
        lines.append(f"AU  - {author}")
    if venue:
        tag = "T2" if entry_type in {"inproceedings", "incollection"} else "JO"
        lines.append(f"{tag}  - {venue}")
    if year:
        lines.append(f"PY  - {year}")
    if extra.get("volume"):
        lines.append(f"VL  - {extra['volume']}")
    if extra.get("issue"):
        lines.append(f"IS  - {extra['issue']}")
    pages = _normalize_pages(str(extra.get("pages") or extra.get("page") or ""))
    if "--" in pages:
        sp, ep = pages.split("--", 1)
        lines.append(f"SP  - {sp}")
        lines.append(f"EP  - {ep}")
    elif pages:
        lines.append(f"SP  - {pages}")
    if extra.get("publisher"):
        lines.append(f"PB  - {extra['publisher']}")
    doi = _citation_doi(paper, entry_type)
    if doi:
        lines.append(f"DO  - {doi}")
    if paper.url:
        lines.append(f"UR  - {paper.url}")
    abstract = " ".join((paper.abstract or "").split())
    if abstract:
        lines.append(f"AB  - {abstract}")
    lines.append("ER  - ")
    return "\n".join(lines)


__all__ = [
    "CitationResult",
    "META_SCHEMA_VERSION",
    "cite_many",
    "format_bibtex",
    "format_ris",
    "infer_entry_type",
    "make_citekey",
]
