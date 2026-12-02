"""Unified secondary-source corroboration, enrichment, and error helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from typing import Any, Callable, Optional, Sequence

from ..core.http import classify_source_error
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
        return fn(), None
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


def lookup_published_doi_checked(
    doi: str, factory: SourceFactory
) -> tuple[Optional[Paper], list[tuple[str, BaseException]], Optional[BaseException]]:
    """Look up a DOI via Crossref first, falling back to OpenAlex.

    Returns ``(paper, fatal_errors, crossref_exc)`` so callers know whether a
    fallback OpenAlex hit occurred after a Crossref 404 vs a Crossref outage.
    """
    errors: list[tuple[str, BaseException]] = []
    cr, exc1 = checked_call(lambda: factory("crossref").get_paper_by_doi(doi))
    if cr is not None:
        return cr, [], None
    if is_upstream_failure(exc1):
        assert exc1 is not None
        errors.append(("crossref", exc1))
    oa, exc2 = checked_call(lambda: factory("openalex").get_paper_by_id(f"doi:{doi}"))
    if oa is not None:
        return oa, [], exc1
    if is_upstream_failure(exc2):
        assert exc2 is not None
        errors.append(("openalex", exc2))
    return None, errors, exc1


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
        fill_from_secondary(primary, oa)
        warnings = crosscheck_pair(
            primary,
            oa,
            primary_label=primary.source or "Crossref",
            secondary_label="OpenAlex",
        )
        return CorroborationOutcome(
            warnings=warnings,
            status="verified",
            detail="cross-checked against OpenAlex",
            secondary_reference_count=effective_secondary_refs(oa),
        )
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
                sec_refs = effective_secondary_refs(record)
                fill_from_secondary(cr, record)
                if sync_ids is not None:
                    sync_ids(cr)
                cc_warnings = crosscheck_pair(
                    cr, record, primary_label="Crossref", secondary_label=record_label
                )
                return (
                    cr,
                    CorroborationOutcome(
                        warnings=cc_warnings,
                        status="verified",
                        detail=f"cross-checked Crossref against {record_label}",
                        secondary_reference_count=sec_refs,
                    ),
                    True,
                )
            if is_non_published_crossref(cr):
                strip_disqualified_doi(record, doi)
                if not record.preprint.preprint_doi:
                    record.preprint.preprint_doi = doi
                doi = ""

    if doi and not is_any_preprint_doi(doi) and is_published_candidate(record):
        if record.source != "openalex":
            oa, oa_exc = checked_call(lambda: factory("openalex").get_paper_by_id(f"doi:{doi}"))
            if oa is not None:
                sec_refs = effective_secondary_refs(oa)
                fill_from_secondary(record, oa)
                if sync_ids is not None:
                    sync_ids(record)
                cc_warnings = crosscheck_pair(
                    record, oa, primary_label=record_label, secondary_label="OpenAlex"
                )
                return (
                    record,
                    CorroborationOutcome(
                        warnings=cc_warnings,
                        status="verified",
                        detail=f"cross-checked {record_label} against OpenAlex",
                        secondary_reference_count=sec_refs,
                    ),
                    False,
                )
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
