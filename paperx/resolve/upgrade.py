"""Preprint-to-published upgrade strategies (Tier 1 provenance and Tier 2 title fallback)."""

from __future__ import annotations

import logging
from typing import Optional

from ..core.ids import normalise_bare_doi, parse_doi
from ..core.model import Paper, normalize_title_key
from .corroborate import (
    checked_call,
    corroborate_crossref_with_openalex,
    corroborate_pair,
    format_unavailable,
    is_upstream_failure,
    lookup_published_doi_checked,
)
from .matching import (
    attach_preprint_trace,
    collect_distinct_edition_candidates,
    collect_published_matches,
    has_identity_conflict,
    score_and_pick_match,
    title_token_jaccard,
)
from .models import SourceFactory, UpgradeOutcome
from .rules import (
    hydrate_from_embedded_bibtex,
    is_any_preprint_doi,
    is_non_published_crossref,
    is_published_candidate,
    strip_disqualified_doi,
)

logger = logging.getLogger(__name__)


def _has_independent_preprint_link(
    candidate: Paper, preprint: Paper, arxiv_stem: str
) -> bool:
    """True when ``candidate`` explicitly links back to ``preprint`` before trace copying."""
    if arxiv_stem:
        cand_arx = candidate.arxiv_id()
        if cand_arx is not None and cand_arx.value.lower() == arxiv_stem.lower():
            return True
    pre_doi = normalise_bare_doi(preprint.doi)
    if pre_doi:
        if normalise_bare_doi(candidate.preprint.preprint_doi) == pre_doi:
            return True
        for rel_ids in candidate.preprint.relations.values():
            for raw_id in rel_ids:
                if normalise_bare_doi(str(raw_id)) == pre_doi:
                    return True
    if arxiv_stem:
        arx_doi = f"10.48550/arxiv.{arxiv_stem.lower()}"
        for rel_ids in candidate.preprint.relations.values():
            for raw_id in rel_ids:
                if normalise_bare_doi(str(raw_id)) == arx_doi:
                    return True
    return False


def promote_openalex_work(
    work: Paper,
    preprint: Paper,
    arxiv_stem: str,
    factory: SourceFactory,
    *,
    via: str,
    is_title_fallback: bool = False,
) -> UpgradeOutcome:
    """Promote an OpenAlex work, preferring Crossref metadata when a formal DOI exists."""
    pre_label = (
        f"arXiv:{arxiv_stem}"
        if arxiv_stem
        else f"preprint:{preprint.doi or preprint.paper_id}"
    )
    if has_identity_conflict(preprint, work):
        return UpgradeOutcome(paper=None, note="OpenAlex identity conflict")
    pub_doi = work.biblio.published_doi or (
        work.doi if work.doi and not is_any_preprint_doi(work.doi) else ""
    )
    had_error = False
    cr_exc = None
    if pub_doi:
        cr, cr_exc = checked_call(lambda: factory("crossref").get_paper_by_doi(pub_doi))
        had_error = is_upstream_failure(cr_exc)
        if cr is not None:
            if is_published_candidate(cr):
                title_ratio = (
                    title_token_jaccard(preprint.title, cr.title)
                    if preprint.title and cr.title
                    else 1.0
                )
                if has_identity_conflict(preprint, cr):
                    logger.warning(
                        "Rejecting mismatched OpenAlex->Crossref link for %s: %r vs %r",
                        pre_label,
                        preprint.title,
                        cr.title,
                    )
                    return UpgradeOutcome(paper=None, note="", had_error=had_error)
                provenance_link = _has_independent_preprint_link(
                    work, preprint, arxiv_stem
                ) or _has_independent_preprint_link(cr, preprint, arxiv_stem)
                cc = corroborate_pair(cr, work, "Crossref", "OpenAlex")
                if cc.status == "conflict":
                    preprint.extra.setdefault("rejected_publication_dois", []).append(pub_doi)
                    return UpgradeOutcome(paper=None, note=cc.detail)
                attach_preprint_trace(cr, preprint, arxiv_stem)
                return UpgradeOutcome(
                    paper=cr,
                    note=f"upgraded from {pre_label} via {via} + Crossref ({pub_doi})",
                    had_error=False,
                    path=f"{via.lower().replace(' ', '_')}+crossref",
                    is_title_fallback=is_title_fallback,
                    title_match_ratio=title_ratio if title_ratio < 0.999 else None,
                    cross_check_warnings=cc.warnings,
                    cross_check_status=cc.status,
                    cross_check_detail=cc.detail,
                    has_preprint_provenance=provenance_link,
                    secondary_reference_count=cc.secondary_reference_count,
                )
            if is_non_published_crossref(cr):
                strip_disqualified_doi(work, pub_doi)
                if not work.preprint.preprint_doi:
                    work.preprint.preprint_doi = pub_doi

    if is_published_candidate(work):
        title_ratio = (
            title_token_jaccard(preprint.title, work.title)
            if preprint.title and work.title
            else 1.0
        )
        provenance_link = _has_independent_preprint_link(work, preprint, arxiv_stem)
        attach_preprint_trace(work, preprint, arxiv_stem)
        if is_upstream_failure(cr_exc):
            cc_status = "unavailable"
            cc_detail = format_unavailable("Crossref", cr_exc)
        else:
            cc_status = "not_found"
            cc_detail = (
                "doi not indexed in Crossref"
                if pub_doi
                else "no publisher DOI for Crossref cross-check"
            )
        return UpgradeOutcome(
            paper=work,
            note=f"upgraded from {pre_label} via {via}",
            had_error=had_error,
            path=via.lower().replace(" ", "_"),
            is_title_fallback=is_title_fallback,
            title_match_ratio=title_ratio if title_ratio < 0.999 else None,
            cross_check_status=cc_status,
            cross_check_detail=cc_detail,
            has_preprint_provenance=provenance_link,
        )

    return UpgradeOutcome(paper=None, note="", had_error=had_error)


def upgrade_preprint(
    preprint: Paper,
    arxiv_stem: str,
    factory: SourceFactory,
) -> UpgradeOutcome:
    """Attempt to resolve a formal published version for an arXiv or DOI preprint."""
    had_error = False
    pre_label = (
        f"arXiv:{arxiv_stem}"
        if arxiv_stem
        else f"preprint:{preprint.doi or preprint.paper_id}"
    )

    # Tier 1a: explicit publisher DOI / Crossref relation declared on the preprint
    candidate_rel_dois: list[str] = []
    if preprint.doi and not is_any_preprint_doi(preprint.doi):
        candidate_rel_dois.append(preprint.doi)
    for rel_key in ("is-preprint-of", "has-version", "is-version-of", "is-identical-to"):
        for raw_id in preprint.preprint.relations.get(rel_key) or []:
            parsed_rel = parse_doi(str(raw_id))
            if parsed_rel is not None and not is_any_preprint_doi(parsed_rel.value):
                if parsed_rel.value.lower() not in {d.lower() for d in candidate_rel_dois}:
                    candidate_rel_dois.append(parsed_rel.value)

    for rel_doi in candidate_rel_dois:
        enriched, errors, cr_exc = lookup_published_doi_checked(rel_doi, factory)
        had_error = had_error or bool(errors)
        if enriched is not None and is_published_candidate(enriched):
            if has_identity_conflict(preprint, enriched):
                logger.warning("Rejected conflicting DOI %s for %s", rel_doi, pre_label)
                preprint.extra.setdefault("rejected_publication_dois", []).append(rel_doi)
                strip_disqualified_doi(preprint, rel_doi)
                continue
            sec_refs: Optional[int] = None
            if enriched.source == "crossref":
                cc = corroborate_crossref_with_openalex(enriched, factory)
                cc_warnings, cc_status, cc_detail = cc.warnings, cc.status, cc.detail
                sec_refs = cc.secondary_reference_count
            elif is_upstream_failure(cr_exc):
                cc_warnings, cc_status, cc_detail = (
                    [],
                    "unavailable",
                    format_unavailable("Crossref", cr_exc),
                )
            else:
                cc_warnings, cc_status, cc_detail = (
                    [],
                    "not_found",
                    "doi not indexed in Crossref",
                )
            attach_preprint_trace(enriched, preprint, arxiv_stem)
            return UpgradeOutcome(
                paper=enriched,
                note=f"upgraded from {pre_label} via declared DOI ({rel_doi})",
                had_error=False,
                path="declared_doi",
                is_title_fallback=False,
                cross_check_warnings=cc_warnings,
                cross_check_status=cc_status,
                cross_check_detail=cc_detail,
                has_preprint_provenance=True,
                secondary_reference_count=sec_refs,
            )

    # Tier 1b: direct OpenAlex lookup via arXiv DataCite DOI
    oa_lookup_doi = (
        f"doi:10.48550/arXiv.{arxiv_stem}"
        if arxiv_stem
        else (f"doi:{preprint.doi}" if preprint.doi else "")
    )
    if oa_lookup_doi:
        oa_direct, exc = checked_call(
            lambda: factory("openalex").get_paper_by_id(oa_lookup_doi)
        )
        had_error = had_error or is_upstream_failure(exc)
        if oa_direct is not None:
            promoted = promote_openalex_work(
                oa_direct,
                preprint,
                arxiv_stem,
                factory,
                via="OpenAlex",
                is_title_fallback=False,
            )
            had_error = had_error or promoted.had_error
            if promoted.paper is not None:
                return promoted

    # Tier 2: gated title fallback across OpenAlex, Crossref, and OpenReview
    clean_title = normalize_title_key(preprint.title)
    if clean_title:
        oa_hits, exc = checked_call(
            lambda: factory("openalex").search(clean_title, limit=8)
        )
        had_error = had_error or is_upstream_failure(exc)
        oa_matches = collect_published_matches(preprint, oa_hits or [])

        cr_hits, exc = checked_call(
            lambda: factory("crossref").search(clean_title, limit=5)
        )
        had_error = had_error or is_upstream_failure(exc)
        cr_matches = collect_published_matches(preprint, cr_hits or [])

        alternatives = collect_distinct_edition_candidates(oa_matches + cr_matches)
        best_oa = score_and_pick_match(preprint, oa_matches) if oa_matches else None
        best_cr = score_and_pick_match(preprint, cr_matches) if cr_matches else None
        prefer_cr_over_oa = (
            best_oa is not None
            and best_cr is not None
            and (best_oa.reference_count or 0) == 0
            and not best_oa.references
            and ((best_cr.reference_count or 0) > 0 or bool(best_cr.references))
        )

        if best_oa is not None and not prefer_cr_over_oa:
            promoted = promote_openalex_work(
                best_oa,
                preprint,
                arxiv_stem,
                factory,
                via="OpenAlex title match",
                is_title_fallback=True,
            )
            had_error = had_error or promoted.had_error
            if promoted.paper is not None:
                winner_doi = normalise_bare_doi(promoted.paper.doi)
                promoted.alternatives = [
                    alt
                    for alt in alternatives
                    if normalise_bare_doi(alt.get("doi", "")) != winner_doi
                ]
                promoted.title_match_ratio = title_token_jaccard(
                    preprint.title, promoted.paper.title
                )
                return promoted

        if best_cr is not None:
            cc = corroborate_crossref_with_openalex(best_cr, factory)
            provenance_link = _has_independent_preprint_link(
                best_cr, preprint, arxiv_stem
            )
            attach_preprint_trace(best_cr, preprint, arxiv_stem)
            winner_doi = normalise_bare_doi(best_cr.doi)
            filtered_alts = [
                alt
                for alt in alternatives
                if normalise_bare_doi(alt.get("doi", "")) != winner_doi
            ]
            suffix = f" ({best_cr.doi})" if best_cr.doi else ""
            return UpgradeOutcome(
                paper=best_cr,
                note=f"upgraded from {pre_label} via Crossref title match{suffix}",
                had_error=False,
                path="crossref_title_match",
                is_title_fallback=True,
                title_match_ratio=title_token_jaccard(preprint.title, best_cr.title),
                alternatives=filtered_alts,
                cross_check_warnings=cc.warnings,
                cross_check_status=cc.status,
                cross_check_detail=cc.detail,
                has_preprint_provenance=provenance_link,
                secondary_reference_count=cc.secondary_reference_count,
            )

    if preprint.title:
        or_hits, exc = checked_call(
            lambda: factory("openreview").search(preprint.title, limit=5, accepted_only=True)
        )
        had_error = had_error or is_upstream_failure(exc)
        or_matches = collect_published_matches(preprint, or_hits or [])
        best_or = score_and_pick_match(preprint, or_matches)
        if best_or is not None:
            hydrate_from_embedded_bibtex(best_or)
            attach_preprint_trace(best_or, preprint, arxiv_stem)
            return UpgradeOutcome(
                paper=best_or,
                note=f"upgraded from {pre_label} via OpenReview ({best_or.venue})",
                had_error=False,
                path="openreview_title_match",
                is_title_fallback=True,
                title_match_ratio=title_token_jaccard(preprint.title, best_or.title),
                cross_check_status="not_found",
                cross_check_detail="OpenReview accepted record without publisher DOI cross-check",
            )

    return UpgradeOutcome(paper=None, note="", had_error=had_error)
