"""Unified secondary-source corroboration, enrichment, and error helpers."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence

from ..core.http import classify_source_error
from ..core.identity import conflicting_publications
from ..core.ids import normalise_bare_doi
from ..core.model import Paper
from .audit import crosscheck_pair
from .matching import fill_from_secondary
from .models import ResolutionRecord, SourceFactory
from .rules import (
    is_any_preprint_doi,
    is_non_published_crossref,
    is_published_candidate,
    strip_disqualified_doi,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CorroborationOutcome:
    """Result of secondary-source cross-checking and enrichment."""

    warnings: list[dict[str, str]] = field(default_factory=list)
    status: str = "not_applicable"
    detail: str = ""
    secondary_reference_count: Optional[int] = None


def effective_secondary_refs(paper: Paper) -> Optional[int]:
    if paper.reference_count is not None:
        return max(paper.reference_count, len(paper.references))
    if paper.references:
        return len(paper.references)
    return None


def checked_call(fn: Callable[[], Any]) -> tuple[Any, Optional[BaseException]]:
    """Invoke a source lookup, returning ``(result, None)`` or ``(None, exc)``."""
    try:
        # Enrichment and trace attachment mutate their working records. Never
        # publish those changes back into a connector's cache or a later query.
        result = fn()
        if isinstance(result, Paper):
            result = result.clone()
        elif isinstance(result, list):
            result = [p.clone() if isinstance(p, Paper) else p for p in result]
        return result, None
    except Exception as exc:
        logger.warning("metadata resolution lookup failed: %s", exc)
        return None, exc


def is_not_found_exc(exc: BaseException) -> bool:
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None) == 404


def is_upstream_failure(exc: Optional[BaseException]) -> bool:
    return exc is not None and not is_not_found_exc(exc) and not isinstance(exc, KeyError)


def format_unavailable(source_label: str, exc: Optional[BaseException]) -> str:
    if exc is None:
        return f"{source_label} cross-check unavailable"
    return f"{source_label} cross-check unavailable ({type(exc).__name__}: {exc})"


def upstream_error_record(
    errors: Sequence[tuple[str, BaseException]],
    *,
    verification_urls: Optional[list[str]] = None,
) -> ResolutionRecord:
    kinds = [str(classify_source_error(exc).get("kind") or "unknown") for _src, exc in errors]
    kind = next((k for k in kinds if k != "unknown"), "unknown")
    if len(errors) == 1:
        src, exc = errors[0]
        detail = f"{src} lookup failed: {type(exc).__name__}: {exc}"
    else:
        joined = "; ".join(f"{src}: {type(exc).__name__}: {exc}" for src, exc in errors)
        detail = f"upstream metadata lookup failed ({joined})"
    return ResolutionRecord(
        paper=Paper(title="", source=errors[0][0]),
        error=detail,
        error_kind=kind,
        extra_verification_urls=list(verification_urls or []),
    )


def _check_lookup_doi(requested: str, result: Paper | None) -> Paper | None:
    if result is None or not result.doi or is_any_preprint_doi(requested):
        return result
    expected = normalise_bare_doi(requested)
    if expected not in {normalise_bare_doi(result.doi), normalise_bare_doi(result.biblio.published_doi)}:
        raise ValueError(f"provider returned a different DOI for {requested}")
    return result


def lookup_published_doi_checked(
    doi: str, factory: SourceFactory
) -> tuple[Optional[Paper], list[tuple[str, BaseException]], Optional[BaseException]]:
    """Look up a DOI via Crossref first, falling back to OpenAlex.

    Returns ``(paper, fatal_errors, crossref_exc)`` so callers know whether a
    fallback OpenAlex hit occurred after a Crossref 404 vs a Crossref outage.
    """
    errors: list[tuple[str, BaseException]] = []
    cr, exc1 = checked_call(lambda: _check_lookup_doi(doi, factory("crossref").get_paper_by_doi(doi)))
    if cr is not None:
        return cr, [], None
    if is_upstream_failure(exc1):
        assert exc1 is not None
        errors.append(("crossref", exc1))
    oa, exc2 = checked_call(lambda: _check_lookup_doi(doi, factory("openalex").get_paper_by_id(f"doi:{doi}")))
    if oa is not None:
        return oa, [], exc1
    if is_upstream_failure(exc2):
        assert exc2 is not None
        errors.append(("openalex", exc2))
    return None, errors, exc1


def corroborate_pair(
    primary: Paper, secondary: Paper, primary_label: str, secondary_label: str
) -> CorroborationOutcome:
    """Check independent records before borrowing any fields, IDs or references."""
    warnings = crosscheck_pair(
        primary, secondary, primary_label=primary_label, secondary_label=secondary_label
    )
    if conflicting_publications(primary, secondary) or any(w["severity"] == "high" for w in warnings):
        detail = f"{primary_label} and {secondary_label} disagree on the work identity"
        warnings.append(
            {
                "code": "PUBLICATION_IDENTITY_CONFLICT",
                "severity": "high",
                "message": detail,
                "hint": "Check the original record and publisher before importing.",
            }
        )
        return CorroborationOutcome(warnings=warnings, status="conflict", detail=detail)

    refs = effective_secondary_refs(secondary)
    fill_from_secondary(primary, secondary)
    return CorroborationOutcome(
        warnings=warnings,
        status="verified",
        detail=f"cross-checked {primary_label} against {secondary_label}",
        secondary_reference_count=refs,
    )


def corroborate_crossref_with_openalex(
    primary: Paper,
    factory: SourceFactory,
) -> CorroborationOutcome:
    """Enrich and cross-check a Crossref published record against OpenAlex."""
    doi = (primary.doi or "").strip()
    if not doi or is_any_preprint_doi(doi) or not is_published_candidate(primary):
        return CorroborationOutcome(status="not_applicable")
    oa, oa_exc = checked_call(lambda: factory("openalex").get_paper_by_id(f"doi:{doi}"))
    if oa is not None:
        return corroborate_pair(primary, oa, "Crossref", "OpenAlex")
    if is_upstream_failure(oa_exc):
        return CorroborationOutcome(
            status="unavailable",
            detail=format_unavailable("OpenAlex", oa_exc),
        )
    return CorroborationOutcome(
        status="not_found",
        detail="doi not indexed in OpenAlex",
    )


def enrich_published_from_crossref(
    record: Paper,
    factory: SourceFactory,
    *,
    record_label: str,
    sync_ids: Optional[Callable[[Paper], None]] = None,
) -> tuple[Paper, CorroborationOutcome, bool]:
    """Promote/enrich a non-Crossref record via Crossref and produce cross-check status.

    Returns ``(final_paper, corroboration, promoted_to_crossref)``.
    """
    doi = (record.doi or "").strip()
    cr_exc: Optional[BaseException] = None
    if doi and not is_any_preprint_doi(doi):
        cr, cr_exc = checked_call(lambda: factory("crossref").get_paper_by_doi(doi))
        if cr is not None:
            if is_published_candidate(cr):
                cc = corroborate_pair(cr, record, "Crossref", record_label)
                if cc.status == "conflict":
                    return record, cc, False
                if sync_ids is not None:
                    sync_ids(cr)
                return cr, cc, True
            if is_non_published_crossref(cr):
                strip_disqualified_doi(record, doi)
                if not record.preprint.preprint_doi:
                    record.preprint.preprint_doi = doi
                doi = ""

    if doi and not is_any_preprint_doi(doi) and is_published_candidate(record):
        if record.source != "openalex":
            oa, oa_exc = checked_call(lambda: factory("openalex").get_paper_by_id(f"doi:{doi}"))
            if oa is not None:
                cc = corroborate_pair(record, oa, record_label, "OpenAlex")
                if sync_ids is not None:
                    sync_ids(record)
                return record, cc, False
            if is_upstream_failure(cr_exc) or is_upstream_failure(oa_exc):
                return (
                    record,
                    CorroborationOutcome(
                        status="unavailable",
                        detail=format_unavailable("Crossref/OpenAlex", cr_exc or oa_exc),
                    ),
                    False,
                )
            return (
                record,
                CorroborationOutcome(
                    status="not_found",
                    detail="doi not indexed in Crossref or OpenAlex",
                ),
                False,
            )

        if is_upstream_failure(cr_exc):
            return (
                record,
                CorroborationOutcome(
                    status="unavailable",
                    detail=format_unavailable("Crossref", cr_exc),
                ),
                False,
            )
        return (
            record,
            CorroborationOutcome(
                status="not_found",
                detail="doi not indexed in Crossref",
            ),
            False,
        )

    if record.source in {"openreview", "zenodo"} and not doi:
        return (record, CorroborationOutcome(status="not_applicable"), False)
    if not is_published_candidate(record) and record.source != "core":
        return (record, CorroborationOutcome(status="not_applicable"), False)
    return (
        record,
        CorroborationOutcome(
            status="not_found",
            detail="no formal DOI for secondary cross-check",
        ),
        False,
    )
