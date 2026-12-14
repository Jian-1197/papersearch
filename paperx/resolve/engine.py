"""Authoritative identifier resolution engine and provider dispatch."""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional, Sequence

from ..core.ids import (
    ARXIV,
    CORE,
    DOI,
    OPENALEX,
    OPENREVIEW,
    PMCID,
    PMID,
    UNKNOWN,
    ZENODO,
    PaperId,
    canonicalize_arxiv_alias,
    is_preprint_doi,
    is_repository_doi,
    parse_id,
    parse_zenodo_doi,
)
from ..core.model import Paper
from ..core.store import Store
from .audit import build_verification_audit
from .cache import load_meta_cache, save_meta_cache
from .corroborate import (
    checked_call,
    corroborate_crossref_with_openalex,
    enrich_published_from_crossref,
    format_unavailable,
    is_not_found_exc,
    is_upstream_failure,
    lookup_published_doi_checked,
    upstream_error_record,
)
from .models import ResolutionRecord, ResolveResult, SourceFactory, UpgradeOutcome
from .rules import (
    display_venue,
    hydrate_from_embedded_bibtex,
    infer_entry_type,
    is_any_preprint_doi,
    is_non_published_crossref,
    is_published_candidate,
)
from .upgrade import promote_openalex_work, upgrade_preprint
from .zotero import (
    apply_magic_wand_guard,
    build_identifiers_payload,
    build_zotero_payload,
    choose_pdf_lookup_id,
    determine_publication_status,
)

logger = logging.getLogger(__name__)


def resolve_many(
    identifiers: Sequence[str],
    *,
    store: Optional[Store] = None,
    prefer_published: bool = True,
    use_cache: bool = True,
    source_factory: Optional[SourceFactory] = None,
) -> list[ResolveResult]:
    """Resolve authoritative IDs, Zotero metadata, and validation audit for identifiers."""
    resolved_store = store or Store.from_settings()
    factory = source_factory or _default_source_factory()
    results: list[ResolveResult] = []

    for raw in identifiers:
        parsed = parse_id(raw)
        if parsed.kind == UNKNOWN:
            results.append(
                ResolveResult(
                    identifier=raw,
                    error=(
                        "unrecognised identifier "
                        "(expected arXiv id, DOI, OpenAlex W-id, OpenReview id/URL, "
                        "Zenodo id/URL, CORE id/URL, PMID or PMCID)"
                    ),
                    error_kind="not_found",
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
                ResolveResult(
                    identifier=str(parsed),
                    error="no metadata available",
                    error_kind="not_found",
                )
            )
            continue
        if resolved.error:
            verif = (
                {
                    "status": "unverified",
                    "confidence": "low",
                    "needs_verification": True,
                    "verification_reason": "upstream_unavailable",
                    "warnings": [
                        {
                            "code": "UPSTREAM_LOOKUP_FAILED",
                            "severity": "high",
                            "category": "upstream",
                            "message": resolved.error,
                            "hint": "Open verification_urls in a built-in browser or via CDP to verify this identifier.",
                        }
                    ],
                    "verification_urls": list(resolved.extra_verification_urls),
                }
                if resolved.extra_verification_urls
                else {}
            )
            results.append(
                ResolveResult(
                    identifier=str(parsed),
                    error=resolved.error,
                    error_kind=resolved.error_kind or "unknown",
                    verification=verif,
                )
            )
            continue

        results.append(
            _build_resolve_result(
                parsed,
                resolved,
                prefer_published=prefer_published,
            )
        )
    return results


def _build_resolve_result(
    parsed: PaperId,
    resolved: ResolutionRecord,
    *,
    prefer_published: bool,
) -> ResolveResult:
    paper = resolved.paper
    entry_type = infer_entry_type(paper)
    pub_status = determine_publication_status(paper, entry_type)
    ids_payload = build_identifiers_payload(paper, resolved.preprint, pub_status)
    zotero_payload, creator_meta, field_warnings = build_zotero_payload(
        paper, entry_type, pub_status, ids_payload
    )
    verification = build_verification_audit(
        paper=paper,
        resolved=resolved,
        pub_status=pub_status,
        entry_type=entry_type,
        identifiers=ids_payload,
        zotero=zotero_payload,
        creator_meta=creator_meta,
        field_warnings=field_warnings,
        prefer_published=prefer_published,
    )
    apply_magic_wand_guard(ids_payload, verification)
    requested = canonicalize_arxiv_alias(parsed)
    pdf_lookup_id = (
        requested.versioned if requested.kind == ARXIV and requested.version
        else choose_pdf_lookup_id(ids_payload, paper)
    )

    return ResolveResult(
        identifier=str(parsed),
        paper=paper,
        publication_status=pub_status,
        source=paper.source,
        venue=display_venue(paper, entry_type),
        pub_type=entry_type,
        doi=ids_payload.get("published_doi") or ids_payload.get("preprint_doi") or "",
        upgraded=resolved.upgraded,
        resolution_note=resolved.note,
        cached=resolved.cached,
        identifiers=ids_payload,
        zotero=zotero_payload,
        verification=verification,
        pdf_lookup_id=pdf_lookup_id,
    )


def _default_source_factory() -> SourceFactory:
    from ..sources import build

    cache: dict[str, Any] = {}

    def _get(name: str) -> Any:
        if name not in cache:
            cache[name] = build(name)
        return cache[name]

    return _get


def _record_from_upgrade(
    preprint: Paper,
    upgrade: UpgradeOutcome,
    *,
    extra_urls: Optional[list[str]] = None,
) -> ResolutionRecord:
    assert upgrade.paper is not None
    return ResolutionRecord(
        paper=upgrade.paper,
        preprint=preprint,
        upgraded=True,
        note=upgrade.note,
        checked_published=True,
        upgrade_had_error=upgrade.had_error,
        upgrade_path=upgrade.path,
        is_title_fallback=upgrade.is_title_fallback,
        title_match_ratio=upgrade.title_match_ratio,
        alternative_candidates=upgrade.alternatives,
        cross_check_warnings=upgrade.cross_check_warnings,
        cross_check_status=upgrade.cross_check_status,
        cross_check_detail=upgrade.cross_check_detail,
        has_preprint_provenance=upgrade.has_preprint_provenance,
        secondary_reference_count=upgrade.secondary_reference_count,
        extra_verification_urls=list(extra_urls or []),
    )


def _resolve_arxiv(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    arxiv_paper, exc = checked_call(lambda: factory("arxiv").get_paper_by_id(identifier.versioned))
    if arxiv_paper is None:
        if exc is not None and not is_not_found_exc(exc):
            if identifier.version:
                # OpenAlex knows only the work DOI, never the requested revision.
                return upstream_error_record(
                    [("arxiv", exc)], verification_urls=[f"https://arxiv.org/abs/{identifier.versioned}"]
                )
            oa_paper, oa_exc = checked_call(
                lambda: factory("openalex").get_paper_by_id(
                    f"doi:10.48550/arXiv.{identifier.value}"
                )
            )
            if oa_paper is not None:
                if not oa_paper.external_ids.arxiv_id:
                    oa_paper.external_ids.arxiv_id = identifier.value
                oa_paper.preprint.resolved_via_arxiv_fallback = True
                if not prefer_published:
                    return ResolutionRecord(
                        paper=oa_paper,
                        preprint=oa_paper,
                        upgraded=False,
                        note=f"arXiv API unavailable; resolved arXiv:{identifier.value} via OpenAlex",
                        checked_published=False,
                        upgrade_path="openalex_fallback_preprint",
                        cross_check_status="not_applicable",
                    )
                promoted = promote_openalex_work(
                    oa_paper,
                    oa_paper,
                    identifier.value,
                    factory,
                    via="OpenAlex",
                    is_title_fallback=False,
                )
                if promoted.paper is not None:
                    return _record_from_upgrade(oa_paper, promoted)
                fallback_upgrade = upgrade_preprint(oa_paper, identifier.value, factory)
                if fallback_upgrade.paper is not None:
                    return _record_from_upgrade(oa_paper, fallback_upgrade)
                return ResolutionRecord(
                    paper=oa_paper,
                    preprint=oa_paper,
                    upgraded=False,
                    note=f"arXiv API unavailable; keeping OpenAlex record for arXiv:{identifier.value}",
                    checked_published=False,
                    upgrade_had_error=promoted.had_error or fallback_upgrade.had_error,
                    upgrade_path="openalex_fallback",
                    cross_check_status="not_applicable",
                )
            errors: list[tuple[str, BaseException]] = [("arxiv", exc)]
            if is_upstream_failure(oa_exc):
                assert oa_exc is not None
                errors.append(("openalex", oa_exc))
            return upstream_error_record(
                errors,
                verification_urls=[f"https://arxiv.org/abs/{identifier.value}"],
            )
        return None

    if not prefer_published:
        return ResolutionRecord(
            paper=arxiv_paper,
            preprint=arxiv_paper,
            upgraded=False,
            note="preprint explicitly requested",
            checked_published=False,
            upgrade_path="preprint_opt_out",
            cross_check_status="not_applicable",
        )

    upgrade = upgrade_preprint(arxiv_paper, identifier.value, factory)
    if upgrade.paper is not None:
        return _record_from_upgrade(arxiv_paper, upgrade)
    if upgrade.had_error:
        return ResolutionRecord(
            paper=arxiv_paper,
            preprint=arxiv_paper,
            upgraded=False,
            note="upgrade check incomplete due to upstream error; keeping arXiv preprint",
            checked_published=False,
            upgrade_had_error=True,
            upgrade_path="incomplete",
            cross_check_status="not_applicable",
        )
    return ResolutionRecord(
        paper=arxiv_paper,
        preprint=arxiv_paper,
        upgraded=False,
        note="no published version found; keeping arXiv preprint",
        checked_published=True,
        upgrade_path="none_found",
        cross_check_status="not_applicable",
    )


def _resolve_doi(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    zenodo_alias = parse_zenodo_doi(identifier.value)
    if zenodo_alias is not None:
        return _resolve_zenodo(zenodo_alias, prefer_published=prefer_published, factory=factory)

    paper, errors, cr_exc = lookup_published_doi_checked(identifier.value, factory)
    if paper is None:
        if errors:
            return upstream_error_record(
                errors, verification_urls=[f"https://doi.org/{identifier.value}"]
            )
        return None

    if prefer_published and (is_non_published_crossref(paper) or is_preprint_doi(paper.doi)):
        if paper.doi and not paper.preprint.preprint_doi:
            paper.preprint.preprint_doi = paper.doi
        upgrade = upgrade_preprint(paper, "", factory)
        if upgrade.paper is not None:
            return _record_from_upgrade(paper, upgrade)
        return ResolutionRecord(
            paper=paper,
            preprint=paper,
            upgraded=False,
            note=(
                "upgrade check incomplete due to upstream error; keeping preprint DOI"
                if upgrade.had_error
                else "no published version found for preprint DOI"
            ),
            checked_published=not upgrade.had_error,
            upgrade_had_error=upgrade.had_error,
            upgrade_path="incomplete" if upgrade.had_error else "none_found",
            cross_check_status="not_applicable",
        )

    cc_warnings: list[dict[str, str]] = []
    cc_status = "not_applicable"
    cc_detail = ""
    sec_refs: Optional[int] = None
    if paper.source == "crossref" and is_published_candidate(paper):
        cc = corroborate_crossref_with_openalex(paper, factory)
        cc_warnings, cc_status, cc_detail, sec_refs = (
            cc.warnings,
            cc.status,
            cc.detail,
            cc.secondary_reference_count,
        )
    elif paper.source == "openalex" and is_published_candidate(paper):
        if is_upstream_failure(cr_exc):
            cc_status = "unavailable"
            cc_detail = format_unavailable("Crossref", cr_exc)
        else:
            cc_status = "not_found"
            cc_detail = "doi not indexed in Crossref"

    return ResolutionRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=prefer_published,
        cross_check_warnings=cc_warnings,
        cross_check_status=cc_status,
        cross_check_detail=cc_detail,
        secondary_reference_count=sec_refs,
    )


def _resolve_openalex(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    work, exc = checked_call(lambda: factory("openalex").get_paper_by_id(identifier.value))
    if work is None:
        if exc is not None and not is_not_found_exc(exc):
            return upstream_error_record(
                [("openalex", exc)],
                verification_urls=[f"https://openalex.org/{identifier.value}"],
            )
        return None

    if prefer_published:
        arx = work.arxiv_id()
        if (arx is not None or is_preprint_doi(work.doi)) and not is_published_candidate(work):
            arx_stem = arx.value if arx is not None else ""
            upgrade = upgrade_preprint(work, arx_stem, factory)
            if upgrade.paper is not None:
                return _record_from_upgrade(work, upgrade)
            if upgrade.had_error:
                return ResolutionRecord(
                    paper=work,
                    preprint=work,
                    upgraded=False,
                    note="upgrade check incomplete due to upstream error",
                    checked_published=False,
                    upgrade_had_error=True,
                    upgrade_path="incomplete",
                    cross_check_status="not_applicable",
                )
        final_paper, cc, promoted = enrich_published_from_crossref(
            work, factory, record_label="OpenAlex"
        )
        note = (
            f"enriched OpenAlex:{identifier.value} via Crossref ({final_paper.doi})"
            if promoted
            else ""
        )
        return ResolutionRecord(
            paper=final_paper,
            upgraded=False,
            note=note,
            checked_published=True,
            cross_check_warnings=cc.warnings,
            cross_check_status=cc.status,
            cross_check_detail=cc.detail,
            secondary_reference_count=cc.secondary_reference_count,
        )

    return ResolutionRecord(
        paper=work,
        upgraded=False,
        note="",
        checked_published=False,
        cross_check_status="not_applicable",
    )


def _resolve_openreview(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    paper, or_exc = checked_call(lambda: factory("openreview").get_paper_by_id(identifier.value))
    or_error_msg = str(or_exc) if or_exc is not None else ""
    forum_url = f"https://openreview.net/forum?id={identifier.value}"

    def _sync_or_id(target: Paper) -> None:
        if not target.external_ids.openreview_id:
            target.external_ids.openreview_id = identifier.value

    if paper is None:
        oa_hits, oa_exc = checked_call(
            lambda: factory("openalex").search(
                "", limit=3, filter=f"locations.landing_page_url:{forum_url}"
            )
        )
        if oa_hits:
            paper = oa_hits[0]
            _sync_or_id(paper)
            paper.preprint.resolved_via_openreview_fallback = True
            note = f"resolved openreview:{identifier.value} via OpenAlex"
            if prefer_published:
                final_paper, cc, promoted = enrich_published_from_crossref(
                    paper,
                    factory,
                    record_label="OpenAlex",
                    sync_ids=_sync_or_id,
                )
                if promoted:
                    note = f"resolved openreview:{identifier.value} via OpenAlex + Crossref ({final_paper.doi})"
                return ResolutionRecord(
                    paper=final_paper,
                    upgraded=False,
                    note=note,
                    checked_published=True,
                    cross_check_warnings=cc.warnings,
                    cross_check_status=cc.status,
                    cross_check_detail=cc.detail,
                    secondary_reference_count=cc.secondary_reference_count,
                    extra_verification_urls=[forum_url],
                )
            return ResolutionRecord(
                paper=paper,
                upgraded=False,
                note=note,
                checked_published=False,
                cross_check_status="not_applicable",
                extra_verification_urls=[forum_url],
            )
        if is_upstream_failure(oa_exc):
            errors: list[tuple[str, BaseException]] = []
            if is_upstream_failure(or_exc):
                assert or_exc is not None
                errors.append(("openreview", or_exc))
            assert oa_exc is not None
            errors.append(("openalex", oa_exc))
            return upstream_error_record(errors, verification_urls=[forum_url])
        if or_error_msg and "challenge" in or_error_msg.lower():
            return ResolutionRecord(
                paper=Paper(title="", source="openreview"),
                error=(
                    f"{or_error_msg}, and OpenAlex has no indexed record for this forum URL. "
                    "Check the OpenReview forum in a built-in browser or via CDP, or resolve using an arXiv ID or DOI."
                ),
                error_kind="http_4xx",
                extra_verification_urls=[forum_url],
            )
        if is_upstream_failure(or_exc):
            assert or_exc is not None
            return upstream_error_record([("openreview", or_exc)], verification_urls=[forum_url])
        return None

    hydrate_from_embedded_bibtex(paper)
    _sync_or_id(paper)
    if prefer_published:
        final_paper, cc, promoted = enrich_published_from_crossref(
            paper,
            factory,
            record_label="OpenReview",
            sync_ids=_sync_or_id,
        )
        return ResolutionRecord(
            paper=final_paper,
            upgraded=False,
            note=(
                f"enriched OpenReview:{identifier.value} via Crossref ({final_paper.doi})"
                if promoted
                else ""
            ),
            checked_published=True,
            cross_check_warnings=cc.warnings,
            cross_check_status=cc.status,
            cross_check_detail=cc.detail,
            secondary_reference_count=cc.secondary_reference_count,
            extra_verification_urls=[forum_url],
        )
    return ResolutionRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=False,
        cross_check_status="not_applicable",
        extra_verification_urls=[forum_url],
    )


def _resolve_europepmc(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    paper, exc = checked_call(lambda: factory("europepmc").get_paper_by_id(identifier.value))
    if paper is None:
        if is_upstream_failure(exc):
            assert exc is not None
            return upstream_error_record([("europepmc", exc)])
        return None

    if prefer_published and paper.biblio.pub_type.lower() == "preprint":
        upgrade = upgrade_preprint(paper, "", factory)
        if upgrade.paper is not None:
            return _record_from_upgrade(paper, upgrade)

    if prefer_published:
        final_paper, cc, promoted = enrich_published_from_crossref(
            paper, factory, record_label="EuropePMC"
        )
        return ResolutionRecord(
            paper=final_paper,
            upgraded=False,
            note=f"enriched {identifier} via Crossref ({final_paper.doi})" if promoted else "",
            checked_published=True,
            cross_check_warnings=cc.warnings,
            cross_check_status=cc.status,
            cross_check_detail=cc.detail,
            secondary_reference_count=cc.secondary_reference_count,
        )
    return ResolutionRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=False,
        cross_check_status="not_applicable",
    )


def _resolve_zenodo(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    record_url = f"https://zenodo.org/records/{identifier.value}"
    paper, exc = checked_call(lambda: factory("zenodo").get_paper_by_id(identifier.value))
    if paper is None:
        if is_upstream_failure(exc):
            assert exc is not None
            return upstream_error_record([("zenodo", exc)], verification_urls=[record_url])
        return None

    if not paper.external_ids.zenodo_id:
        paper.external_ids.zenodo_id = identifier.value

    def _sync_zenodo(target: Paper) -> None:
        if not target.external_ids.zenodo_id:
            target.external_ids.zenodo_id = identifier.value

    if (
        prefer_published
        and paper.doi
        and not is_any_preprint_doi(paper.doi)
        and not is_repository_doi(paper.doi)
    ):
        final_paper, cc, promoted = enrich_published_from_crossref(
            paper, factory, record_label="Zenodo", sync_ids=_sync_zenodo
        )
        return ResolutionRecord(
            paper=final_paper,
            upgraded=False,
            note=(
                f"enriched zenodo:{identifier.value} via Crossref ({final_paper.doi})"
                if promoted
                else ""
            ),
            checked_published=True,
            cross_check_warnings=cc.warnings,
            cross_check_status=cc.status,
            cross_check_detail=cc.detail,
            secondary_reference_count=cc.secondary_reference_count,
            extra_verification_urls=[record_url],
        )

    return ResolutionRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=prefer_published,
        cross_check_status="not_applicable",
        extra_verification_urls=[record_url],
    )


def _resolve_core(
    identifier: PaperId,
    *,
    prefer_published: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    work_url = f"https://core.ac.uk/works/{identifier.value}"
    paper, exc = checked_call(lambda: factory("core").get_paper_by_id(identifier.value))
    if paper is None:
        if is_upstream_failure(exc):
            assert exc is not None
            return upstream_error_record([("core", exc)], verification_urls=[work_url])
        return None

    if not paper.external_ids.core_id:
        paper.external_ids.core_id = identifier.value

    def _sync_core(target: Paper) -> None:
        if not target.external_ids.core_id:
            target.external_ids.core_id = identifier.value

    if prefer_published:
        arx = paper.arxiv_id()
        if (arx is not None or is_preprint_doi(paper.doi)) and not is_published_candidate(paper):
            arx_stem = arx.value if arx is not None else ""
            upgrade = upgrade_preprint(paper, arx_stem, factory)
            if upgrade.paper is not None:
                _sync_core(upgrade.paper)
                return _record_from_upgrade(paper, upgrade, extra_urls=[work_url])
            if upgrade.had_error:
                return ResolutionRecord(
                    paper=paper,
                    preprint=paper,
                    upgraded=False,
                    note="upgrade check incomplete due to upstream error",
                    checked_published=False,
                    upgrade_had_error=True,
                    upgrade_path="incomplete",
                    cross_check_status="not_applicable",
                    extra_verification_urls=[work_url],
                )
        final_paper, cc, promoted = enrich_published_from_crossref(
            paper, factory, record_label="CORE", sync_ids=_sync_core
        )
        return ResolutionRecord(
            paper=final_paper,
            upgraded=False,
            note=(
                f"enriched core:{identifier.value} via Crossref ({final_paper.doi})"
                if promoted
                else ""
            ),
            checked_published=True,
            cross_check_warnings=cc.warnings,
            cross_check_status=cc.status,
            cross_check_detail=cc.detail,
            secondary_reference_count=cc.secondary_reference_count,
            extra_verification_urls=[work_url],
        )

    return ResolutionRecord(
        paper=paper,
        upgraded=False,
        note="",
        checked_published=False,
        cross_check_status="not_applicable",
        extra_verification_urls=[work_url],
    )


_ResolverFn = Callable[..., Optional[ResolutionRecord]]

_RESOLVERS: dict[str, _ResolverFn] = {
    ARXIV: _resolve_arxiv,
    DOI: _resolve_doi,
    OPENALEX: _resolve_openalex,
    OPENREVIEW: _resolve_openreview,
    PMID: _resolve_europepmc,
    PMCID: _resolve_europepmc,
    ZENODO: _resolve_zenodo,
    CORE: _resolve_core,
}


def _resolve_one(
    identifier: PaperId,
    *,
    store: Store,
    prefer_published: bool,
    use_cache: bool,
    factory: SourceFactory,
) -> Optional[ResolutionRecord]:
    effective_id = canonicalize_arxiv_alias(identifier)

    if use_cache:
        cached = load_meta_cache(store, effective_id, prefer_published=prefer_published)
        if cached is not None:
            return cached

    resolver = _RESOLVERS.get(effective_id.kind)
    if resolver is None:
        return None
    resolved = resolver(
        effective_id,
        prefer_published=prefer_published,
        factory=factory,
    )

    if resolved is not None and not resolved.error:
        save_meta_cache(store, effective_id, resolved)
    return resolved
