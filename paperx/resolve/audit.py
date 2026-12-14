"""Cross-source verification cross-checks and structured audit warnings."""

from __future__ import annotations

import re
from typing import Any, Optional

from ..core.ids import is_repository_doi
from ..core.model import Paper
from .matching import first_author_matches, title_token_jaccard
from .models import ResolutionRecord
from .rules import (
    CONF_VENUE_RE,
    CONFERENCE_SERIES_RE,
    JOURNAL_VENUE_RE,
    display_venue,
    extract_year,
    is_any_preprint_doi,
    is_conference_chapter,
    suspicious_institutional_authors,
)

_UPSTREAM_WARNING_CODES = frozenset(
    {
        "CROSS_CHECK_UNAVAILABLE",
        "UPGRADE_CHECK_INCOMPLETE",
        "OPENREVIEW_VIA_OPENALEX_FALLBACK",
        "ARXIV_VIA_FALLBACK",
    }
)
_SPARSE_DOI_CITATION_THRESHOLD = 100
_SPARSE_CHECK_TYPES = frozenset({"journal-article", "proceedings-article", "book", "book-chapter", ""})
_CROSS_CHECK_HINTS = {
    "CROSS_SOURCE_TITLE_MISMATCH": "Check the DOI landing page to confirm the official title.",
    "CROSS_SOURCE_AUTHOR_MISMATCH": "Verify the author list on the publisher's page.",
    "CROSS_SOURCE_YEAR_MISMATCH": "Check print vs online publication year on the publisher page.",
}

_ARXIV_PUB_HINT_RE = re.compile(
    r"\b(?:"
    r"accepted|published|to appear|appears in|proceedings|proc\.|"
    r"journal|transactions|trans\.|letters|nature|science|cell|lancet|pnas|"
    r"neurips|nips|iclr|icml|cvpr|iccv|eccv|acl|emnlp|naacl|aaai|ijcai|"
    r"sigmod|vldb|kdd|sigir|chi|icse|fse|osdi|sosp|usenix|ieee|acm|springer|elsevier"
    r")\b",
    re.IGNORECASE,
)


def _has_publication_hint(preprint: Optional[Paper]) -> tuple[bool, str]:
    if preprint is None:
        return False, ""
    if preprint.preprint.journal_ref:
        return True, f"journal_ref={preprint.preprint.journal_ref!r}"
    if preprint.preprint.comment and _ARXIV_PUB_HINT_RE.search(preprint.preprint.comment):
        return True, f"comment={preprint.preprint.comment!r}"
    return False, ""


def _is_all_caps(text: str) -> bool:
    letters = [ch for ch in (text or "") if ch.isalpha()]
    return len(letters) >= 6 and all(ch.isupper() for ch in letters)


def crosscheck_pair(
    primary: Paper,
    secondary: Paper,
    *,
    primary_label: str,
    secondary_label: str,
) -> list[dict[str, str]]:
    """Detect material disagreements between two authoritative sources."""
    warnings: list[dict[str, str]] = []
    if primary.title and secondary.title:
        ratio = title_token_jaccard(primary.title, secondary.title)
        if ratio < 0.8:
            warnings.append(
                {
                    "code": "CROSS_SOURCE_TITLE_MISMATCH",
                    "severity": "high",
                    "message": (
                        f"{primary_label} title {primary.title!r} differs from "
                        f"{secondary_label} title {secondary.title!r} (token Jaccard {ratio:.2f})."
                    ),
                }
            )
    if primary.authors and secondary.authors and not first_author_matches(primary, secondary):
        warnings.append(
            {
                "code": "CROSS_SOURCE_AUTHOR_MISMATCH",
                "severity": "high",
                "message": (
                    f"{primary_label} first author ({primary.authors[0]}) disagrees with "
                    f"{secondary_label} ({secondary.authors[0]})."
                ),
            }
        )
    y1 = extract_year(primary)
    y2 = extract_year(secondary)
    if y1 and y2 and abs(y1 - y2) > 1:
        warnings.append(
            {
                "code": "CROSS_SOURCE_YEAR_MISMATCH",
                "severity": "medium",
                "message": f"{primary_label} year ({y1}) differs from {secondary_label} year ({y2}) by >1 year.",
            }
        )
    for warning in warnings:
        warning["hint"] = _CROSS_CHECK_HINTS[warning["code"]]
    return warnings


def _audit_upgrade_signals(
    paper: Paper,
    resolved: ResolutionRecord,
    pub_status: str,
    prefer_published: bool,
) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    rejected = (resolved.preprint or paper).extra.get("rejected_publication_dois")
    if rejected and prefer_published:
        warnings.append(
            {
                "code": "PUBLICATION_IDENTITY_CONFLICT",
                "severity": "high",
                "message": f"Rejected a declared publication link with conflicting metadata: {rejected[0]}",
                "hint": "Compare authors, publication dates and titles with the original preprint before import.",
            }
        )
    if resolved.upgrade_had_error and pub_status == "preprint" and prefer_published:
        warnings.append(
            {
                "code": "UPGRADE_CHECK_INCOMPLETE",
                "severity": "high",
                "message": "Published-version lookup hit an upstream failure; cannot confirm whether this preprint was formally published.",
                "hint": "Retry later or check the publisher's site for a published version.",
            }
        )

    if pub_status == "preprint" and prefer_published:
        has_hint, hint_text = _has_publication_hint(resolved.preprint or paper)
        if has_hint:
            warnings.append(
                {
                    "code": "JOURNAL_REF_OR_COMMENT_UNRESOLVED",
                    "severity": "high",
                    "message": f"Preprint record carries publication hint ({hint_text}), but no formal published record could be verified.",
                    "hint": "Check the arXiv page or the venue's website to confirm publication details.",
                }
            )

    if resolved.alternative_candidates:
        alt_desc = "; ".join(
            f"{c['doi']} ({c['venue'] or 'unknown venue'}, {c['year'] or 'n.d.'})"
            for c in resolved.alternative_candidates[:3]
        )
        warnings.append(
            {
                "code": "MULTIPLE_PUBLISHED_CANDIDATES",
                "severity": "high",
                "message": f"Multiple distinct published DOIs matched this paper (possible conference vs journal-extension edition): {alt_desc}.",
                "hint": "Compare the DOI landing pages to identify the edition you intend to cite.",
            }
        )

    if resolved.title_match_ratio is not None and resolved.title_match_ratio < 0.999:
        warnings.append(
            {
                "code": "FUZZY_TITLE_MATCH",
                "severity": "medium",
                "message": (
                    f"Preprint was upgraded via non-exact title match (token Jaccard {resolved.title_match_ratio:.2f}): "
                    f"preprint={(resolved.preprint.title if resolved.preprint else '')!r} vs published={paper.title!r}."
                ),
                "hint": "Confirm both titles refer to the exact same work before saving to Zotero.",
            }
        )

    if resolved.preprint is not None and resolved.upgraded:
        pre_authors = resolved.preprint.authors
        pub_authors = paper.authors
        if pre_authors and pub_authors and len(pre_authors) != len(pub_authors):
            warnings.append(
                {
                    "code": "AUTHOR_COUNT_CHANGED",
                    "severity": "medium",
                    "message": (
                        f"Author count changed between preprint ({len(pre_authors)}) and published version ({len(pub_authors)})."
                    ),
                    "hint": "Verify the author list on the publisher's page.",
                }
            )
        pre_year = extract_year(resolved.preprint)
        pub_year = extract_year(paper)
        if pre_year and pub_year and pub_year < pre_year:
            warnings.append(
                {
                    "code": "PUBLICATION_YEAR_ANOMALY",
                    "severity": "medium",
                    "message": f"Published year ({pub_year}) is earlier than preprint year ({pre_year}).",
                    "hint": "Verify publication date on the publisher landing page.",
                }
            )
    return warnings


def _audit_venue_and_fallbacks(
    paper: Paper,
    pub_status: str,
    entry_type: str,
    zotero: dict[str, Any],
) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    crossref_type = paper.biblio.crossref_type.lower()
    venue_text = display_venue(paper, entry_type)

    if zotero.get("itemType") == "bookSection" and CONFERENCE_SERIES_RE.search(venue_text):
        warnings.append(
            {
                "code": "TYPE_AMBIGUITY_BOOK_CHAPTER_VS_CONF",
                "severity": "medium",
                "message": f"Crossref classifies {venue_text!r} as 'book-chapter' (mapped to Zotero 'bookSection'), which for LNCS/proceedings series is often cited as 'conferencePaper'.",
                "hint": "Check your target citation style or inspect the proceedings page.",
            }
        )
    elif crossref_type == "journal-article" and CONF_VENUE_RE.search(venue_text) and not JOURNAL_VENUE_RE.search(venue_text):
        warnings.append(
            {
                "code": "TYPE_AMBIGUITY_JOURNAL_VS_CONF",
                "severity": "medium",
                "message": f"Crossref lists 'journal-article' for conference-sounding venue {venue_text!r}.",
                "hint": "Verify whether this venue is a journal-published proceedings track (e.g. PACMPL) or a conference paper.",
            }
        )

    if paper.preprint.resolved_via_openreview_fallback:
        warnings.append(
            {
                "code": "OPENREVIEW_VIA_OPENALEX_FALLBACK",
                "severity": "medium",
                "message": "OpenReview direct lookup required an interactive challenge; metadata was resolved via OpenAlex fallback.",
                "hint": "Open the OpenReview forum in a built-in browser or via CDP to verify acceptance status and the official proceedings title.",
            }
        )

    if paper.preprint.resolved_via_arxiv_fallback and paper.source != "crossref":
        warnings.append(
            {
                "code": "ARXIV_VIA_FALLBACK",
                "severity": "medium",
                "message": "arXiv API lookup failed; metadata came from OpenAlex fallback without full Crossref confirmation.",
                "hint": "Verify the title, authors, and publication status on the arXiv page.",
            }
        )

    if pub_status == "accepted_no_doi":
        warnings.append(
            {
                "code": "NO_DOI_MAGIC_WAND_UNAVAILABLE",
                "severity": "medium",
                "message": "Accepted venue has no formal publisher DOI; Zotero Magic Wand cannot build this conferencePaper cleanly (pasting arXiv ID would create a Preprint).",
                "hint": "Verify the venue on the conference website if needed, then use the structured 'zotero' JSON with zotero-local-api.",
            }
        )
    return warnings


def _is_single_source_exempt(
    paper: Paper,
    resolved: ResolutionRecord,
    pub_status: str,
) -> bool:
    if pub_status == "preprint":
        return True
    if pub_status == "repository_item" and paper.source == "zenodo":
        return True
    if pub_status == "accepted_no_doi":
        return True
    if resolved.upgrade_path == "preprint_opt_out":
        return True
    return False


def _audit_corroboration(
    paper: Paper,
    resolved: ResolutionRecord,
    pub_status: str,
) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    cc_status = resolved.cross_check_status
    detail = resolved.cross_check_detail

    if resolved.is_title_fallback and cc_status != "verified":
        severity = "high" if cc_status == "unavailable" else "medium"
        warnings.append(
            {
                "code": "UNCORROBORATED_TITLE_UPGRADE",
                "severity": severity,
                "message": (
                    "Preprint was upgraded via title search without explicit arXiv/DOI provenance "
                    "and could not be corroborated by a second authoritative source"
                    + (f" ({detail})." if detail else ".")
                ),
                "hint": "Confirm the match on the publisher's page before importing into Zotero.",
            }
        )

    if cc_status == "unavailable":
        warnings.append(
            {
                "code": "CROSS_CHECK_UNAVAILABLE",
                "severity": "medium",
                "message": (
                    "Secondary source cross-check was unavailable"
                    + (f": {detail}." if detail else ".")
                ),
                "hint": "Retry when the upstream quota resets or check the paper's landing page.",
            }
        )
    elif cc_status == "not_found" and not _is_single_source_exempt(paper, resolved, pub_status):
        warnings.append(
            {
                "code": "SINGLE_SOURCE_UNVERIFIED",
                "severity": "medium",
                "message": (
                    f"Record came from a single source ({paper.source}) and was not found in secondary cross-check"
                    + (f" ({detail})." if detail else ".")
                ),
                "hint": "Confirm the metadata on the publisher's page.",
            }
        )
    return warnings


def _audit_metadata_quality(
    paper: Paper,
    pub_status: str,
    zotero: dict[str, Any],
    creator_meta: dict[str, Any],
) -> list[dict[str, str]]:
    warnings: list[dict[str, str]] = []
    if not zotero.get("title"):
        warnings.append(
            {
                "code": "MISSING_TITLE",
                "severity": "high",
                "message": "Resolved record has an empty title.",
                "hint": "Check the title on the paper's official page.",
            }
        )
    if not zotero.get("creators"):
        warnings.append(
            {
                "code": "MISSING_AUTHORS",
                "severity": "high",
                "message": "Resolved record has no authors.",
                "hint": "Check the author list on the paper's official page.",
            }
        )
    if paper.authors_abbreviated:
        warnings.append(
            {
                "code": "ABBREVIATED_AUTHORS",
                "severity": "high",
                "message": "Authors are abbreviated initials (from Europe PMC lite metadata) rather than full names.",
                "hint": "Look up full author names via DOI/PMID on publisher page or PubMed.",
            }
        )
    if creator_meta.get("mode") == "heuristic" and creator_meta.get("ambiguous_authors"):
        sample = ", ".join(creator_meta["ambiguous_authors"][:3])
        warnings.append(
            {
                "code": "HEURISTIC_AUTHOR_SPLIT",
                "severity": "medium",
                "message": f"Author firstName/lastName was split heuristically (no native given/family fields); multi-part or non-ASCII names may be ambiguous: {sample}.",
                "hint": "Check firstName/lastName split before writing to Zotero, or use Zotero Magic Wand when a formal DOI is available.",
            }
        )
    if not zotero.get("date"):
        warnings.append(
            {
                "code": "MISSING_DATE",
                "severity": "high",
                "message": "Resolved record has no publication date.",
                "hint": "Check the publication date on the paper's official page.",
            }
        )
    if pub_status == "published" and zotero.get("itemType") in {"journalArticle", "conferencePaper"}:
        venue_key = "publicationTitle" if zotero["itemType"] == "journalArticle" else "proceedingsTitle"
        if not zotero.get(venue_key):
            warnings.append(
                {
                    "code": "MISSING_VENUE",
                    "severity": "high",
                    "message": f"Published record is missing {venue_key}.",
                    "hint": "Check the journal or proceedings title on the publisher's page.",
                }
            )
    if _is_all_caps(zotero.get("title", "")) or (
        paper.authors
        and sum(1 for a in paper.authors if _is_all_caps(a)) >= max(1, len(paper.authors) // 2)
    ):
        warnings.append(
            {
                "code": "ALL_CAPS_METADATA",
                "severity": "medium",
                "message": "Title or author names appear in ALL CAPS in upstream metadata.",
                "hint": "Normalize title/author casing before inserting into Zotero.",
            }
        )
    if not zotero.get("abstractNote"):
        warnings.append(
            {
                "code": "MISSING_ABSTRACT",
                "severity": "low",
                "message": "No abstract was available across queried metadata sources (abstractNote omitted).",
                "hint": "If needed, retrieve the abstract from the publisher's page.",
            }
        )
    return warnings


def _audit_provenance_and_suspicion(
    paper: Paper,
    resolved: ResolutionRecord,
    pub_status: str,
    zotero: dict[str, Any],
) -> list[dict[str, str]]:
    """Detect hijacked/clone DOIs, institutional-author anomalies, and sparse provenance."""
    warnings: list[dict[str, str]] = []
    item_type = str(zotero.get("itemType") or "")

    org_authors: list[str] = []
    if pub_status == "published" and item_type in {"journalArticle", "conferencePaper", "bookSection"}:
        org_authors = suspicious_institutional_authors(paper)
        if org_authors:
            warnings.append(
                {
                    "code": "INSTITUTIONAL_AUTHOR_ANOMALY",
                    "severity": "high",
                    "message": (
                        "Author list contains an institutional/affiliation string instead of an individual researcher "
                        f"({org_authors[0]!r}), which is common in hijacked or corrupted DOI metadata."
                    ),
                    "hint": "Open verification_urls in a built-in browser or via CDP to verify authorship and publisher legitimacy.",
                }
            )

    has_formal_doi = bool(
        paper.doi and not is_any_preprint_doi(paper.doi) and not is_repository_doi(paper.doi)
    )
    has_secondary_refs = bool(paper.references) or (resolved.secondary_reference_count or 0) > 0
    zero_refs_low_cites = (
        paper.reference_count == 0
        and not has_secondary_refs
        and paper.citations < _SPARSE_DOI_CITATION_THRESHOLD
    )
    if not (pub_status == "published" and has_formal_doi and zero_refs_low_cites):
        return warnings

    crossref_type = paper.biblio.crossref_type.lower()
    is_non_conf_chapter = crossref_type == "book-chapter" and not is_conference_chapter(paper)
    is_unlinked_title_upgrade = resolved.is_title_fallback and not resolved.has_preprint_provenance

    if is_unlinked_title_upgrade or is_non_conf_chapter or org_authors:
        warnings.append(
            {
                "code": "SUSPICIOUS_DOI_PROVENANCE",
                "severity": "high",
                "message": (
                    f"DOI metadata matches a high-risk clone/reprint signature "
                    f"(0 references across checked sources, citations={paper.citations}, "
                    f"type={crossref_type or item_type})."
                ),
                "hint": "Open the DOI landing page in a built-in browser or via CDP to verify the publisher's authenticity before importing into Zotero.",
            }
        )
    elif crossref_type in _SPARSE_CHECK_TYPES:
        warnings.append(
            {
                "code": "SPARSE_DOI_PROVENANCE",
                "severity": "medium",
                "message": (
                    f"Published DOI record reports 0 references (with {paper.citations} citations) "
                    "and no secondary reference list was found."
                ),
                "hint": "Open verification_urls in a built-in browser or via CDP to confirm publisher authenticity before importing into Zotero.",
            }
        )
    return warnings


def _build_verification_urls(
    paper: Paper,
    resolved: ResolutionRecord,
    identifiers: dict[str, str],
) -> list[str]:
    urls: list[str] = []

    def _add(url: str) -> None:
        cleaned = (url or "").strip()
        if cleaned and cleaned.startswith(("http://", "https://")) and cleaned not in urls:
            urls.append(cleaned)

    if identifiers.get("published_doi"):
        _add(f"https://doi.org/{identifiers['published_doi']}")
    if identifiers.get("preprint_doi"):
        _add(f"https://doi.org/{identifiers['preprint_doi']}")
    if identifiers.get("arxiv_id"):
        _add(f"https://arxiv.org/abs/{identifiers['arxiv_id']}")
    if identifiers.get("openreview_id"):
        _add(f"https://openreview.net/forum?id={identifiers['openreview_id']}")
    if identifiers.get("pmcid"):
        _add(f"https://europepmc.org/article/PMC/{identifiers['pmcid']}")
    if identifiers.get("pmid"):
        _add(f"https://pubmed.ncbi.nlm.nih.gov/{identifiers['pmid']}/")
    if identifiers.get("zenodo_id"):
        _add(f"https://zenodo.org/records/{identifiers['zenodo_id']}")
    if identifiers.get("core_id"):
        _add(f"https://core.ac.uk/works/{identifiers['core_id']}")
    for extra_url in resolved.extra_verification_urls:
        _add(extra_url)
    _add(paper.url)
    return urls


def build_verification_audit(
    *,
    paper: Paper,
    resolved: ResolutionRecord,
    pub_status: str,
    entry_type: str,
    identifiers: dict[str, str],
    zotero: dict[str, Any],
    creator_meta: dict[str, Any],
    field_warnings: list[dict[str, str]],
    prefer_published: bool,
) -> dict[str, Any]:
    warnings: list[dict[str, str]] = list(field_warnings)
    warnings.extend(_audit_upgrade_signals(paper, resolved, pub_status, prefer_published))
    warnings.extend(_audit_corroboration(paper, resolved, pub_status))
    warnings.extend(resolved.cross_check_warnings)
    warnings.extend(_audit_venue_and_fallbacks(paper, pub_status, entry_type, zotero))
    warnings.extend(_audit_provenance_and_suspicion(paper, resolved, pub_status, zotero))
    warnings.extend(_audit_metadata_quality(paper, pub_status, zotero, creator_meta))

    deduped_warnings: list[dict[str, str]] = []
    seen_w: set[tuple[str, str]] = set()
    for w in warnings:
        wk = (w["code"], w["message"])
        if wk not in seen_w:
            seen_w.add(wk)
            entry = dict(w)
            # Older META records can carry obsolete tool-specific instructions.
            if resolved.cached and w["code"] in _CROSS_CHECK_HINTS:
                entry["hint"] = _CROSS_CHECK_HINTS[w["code"]]
            entry.setdefault(
                "category",
                "upstream" if entry.get("code") in _UPSTREAM_WARNING_CODES else "data",
            )
            deduped_warnings.append(entry)

    actionable = [w for w in deduped_warnings if w["severity"] in {"high", "medium"}]
    needs_verification = bool(actionable)
    has_high = any(w["severity"] == "high" for w in deduped_warnings)
    has_upstream = any(w["category"] == "upstream" for w in actionable)
    data_warning_count = sum(1 for w in actionable if w["category"] == "data")
    if has_upstream and data_warning_count > 0:
        verification_reason = "upstream_and_data"
    elif has_upstream:
        verification_reason = "upstream_unavailable"
    elif data_warning_count > 0:
        verification_reason = "data_issue"
    else:
        verification_reason = "verified"

    if has_high:
        confidence = "low"
        status = "needs_verification"
    elif needs_verification:
        confidence = "medium"
        status = "needs_verification"
    else:
        confidence = "high"
        status = "verified"

    return {
        "status": status,
        "confidence": confidence,
        "needs_verification": needs_verification,
        "verification_reason": verification_reason,
        "warnings": deduped_warnings,
        "checks": {
            "primary_source": paper.source,
            "creator_split_mode": creator_meta.get("mode", "none"),
            "upgrade_path": resolved.upgrade_path or ("direct" if not resolved.upgraded else "upgraded"),
            "cross_check_status": resolved.cross_check_status or "not_applicable",
            "cross_check": resolved.cross_check_detail or "none",
            "title_match_ratio": resolved.title_match_ratio,
            "upstream_degraded": has_upstream,
            "data_warnings": data_warning_count,
            "magic_wand_suppressed": False,
        },
        "verification_urls": _build_verification_urls(paper, resolved, identifiers),
    }
