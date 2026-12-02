"""The fetch layer: identifier in, stored artifact out.

Layering rule, stated once here because everything below depends on it:

* 'sources/' decides *which papers exist* and hands back metadata with a
  'pdf_url'. It never downloads.
* 'fetch/' is the only layer that touches the network for bytes, and the only
  layer that writes to the store.
* 'texsource' / 'htmlsource' read stored artifacts and never touch the network.

The entry point is 'ensure()'. It is deliberately boring: consult the store,
then the network, then the store again. Everything interesting -- candidate
ordering, validation, atomic writes -- lives in the modules it calls.

    ensure(id, kind="pdf")   -> Artifact | None
    ensure_all(id)           -> dict of everything we could get

'None' means "no retrievable copy exists", which is an answer, not an error.
Genuine failures raise 'FetchFailed' so the caller can tell the difference
between a paywalled paper and a broken network.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

import requests

from ..core.config import Settings
from ..core.ids import PaperId, canonicalize_arxiv_alias, parse_id
from ..core.ratelimit import RateLimiterRegistry
from ..core.store import HTML, LATEX, PDF, Artifact, Store
from .download import DownloadResult, download_to_tempfile
from .errors import FetchError, FetchFailed, NotAPdf, NotAvailable, TitleMismatch
from .fallback import (
    CORE_API,
    EUROPEPMC_SEARCH,
    OPENAIRE_API,
    UNPAYWALL_API,
    Candidate,
    ResolverIssue,
    candidates_for,
    resolve_core,
    resolve_europepmc,
    resolve_openaire,
    resolve_unpaywall,
    resolver_chain,
)
from .html import HtmlReport, fetch_html
from .pdf import Attempt, FetchReport, fetch_pdf
from .tex import LatexReport, fetch_latex
from .verify import (
    TITLE_SIMILARITY_THRESHOLD,
    looks_like_pdf,
    pdf_support_available,
    title_similarity,
    titles_match,
    verify_pdf_title,
)

logger = logging.getLogger(__name__)

#: Kinds 'ensure' can produce, in the order 'ensure_all' tries them.
#: LaTeX first: it is the highest-fidelity input, and if it is there the parse
#: layer never needs the other two.
PREFERRED_ORDER = (LATEX, HTML, PDF)


@dataclass(slots=True)
class EnsureResult:
    """What 'ensure_all' managed to collect."""

    identifier: PaperId
    artifacts: dict[str, Artifact] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    def __getitem__(self, kind: str) -> Optional[Artifact]:
        return self.artifacts.get(kind)

    def __contains__(self, kind: str) -> bool:
        return kind in self.artifacts

    @property
    def best(self) -> Optional[Artifact]:
        """The highest-fidelity artifact available, or None."""
        for kind in PREFERRED_ORDER:
            if kind in self.artifacts:
                return self.artifacts[kind]
        return None

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(self.artifacts)

    @property
    def error_kind(self) -> str:
        """Return a representative failure kind when no artifact was collected."""
        if self.artifacts:
            return ""
        for kind in self.errors.values():
            if kind and kind not in {"not_available", "not_found"}:
                return kind
        return "not_available" if self.errors else ""


def _resolve_fetch_id(identifier: str | PaperId) -> PaperId:
    parsed = identifier if isinstance(identifier, PaperId) else parse_id(identifier)
    return canonicalize_arxiv_alias(parsed)


def ensure(
    identifier: str | PaperId,
    kind: str = PDF,
    *,
    store: Optional[Store] = None,
    session: Optional[requests.Session] = None,
    paper: Any = None,
    registry: Optional[RateLimiterRegistry] = None,
    **kwargs: Any,
) -> Optional[Artifact]:
    """Get the artifact for 'identifier', fetching it if necessary.

    Args:
        identifier: A bare string or a parsed 'PaperId'.
        kind: 'pdf' | 'latex' | 'html'.
        store: Store instance; defaults to the one under Settings.
        session: Shared requests session.
        paper: Optional 'Paper' whose title/pdf_url improve the fetch.
        registry: Rate limiter registry, shared with the search layer.
        **kwargs: Forwarded to the specific fetcher (deadline, use_cache, ...).

    Returns:
        The Artifact, or None when no retrievable copy exists.

    Raises:
        ValueError: for an unknown 'kind'.
        FetchFailed: when a transfer was attempted and failed for a technical
            reason. Note that a fetch which *found* the paper but was served a
            wrong file reports None after trying every candidate; that is a
            corpus answer, not a transport failure.
    """
    paper_id = _resolve_fetch_id(identifier)
    resolved_store = store or Store.from_settings()
    # The registry parameter used to be documented but never wired: the fetch
    # layer talked to arxiv.org and the OA resolvers with no pacing at all,
    # which is a structural bypass of the search layer's carefully shared
    # gates (the quiet half of the batch-search 429 incidents). Resolving it
    # here once means every fetcher shares the same per-host gates as search.
    from ..core.ratelimit import default_registry as _default_registry

    resolved_registry = registry if registry is not None else _default_registry()

    # 'ensure_all' forwards one kwargs dict to every kind, but the fetchers do
    # not take the same arguments: 'allow_title_check' is meaningless for LaTeX.
    # Filter per kind rather than making every fetcher accept a superset it
    # would have to ignore.
    if kind == PDF:
        report = fetch_pdf(
            paper_id,
            store=resolved_store,
            session=session,
            paper=paper,
            registry=resolved_registry,
            **_filter_kwargs(kwargs, PDF_KWARGS),
        )
        if report.artifact is None:
            err_kind = report.error_kind
            if err_kind and err_kind not in {"not_available", "not_found"}:
                raise FetchFailed(
                    report.reason,
                    status=report.error_status,
                    kind=err_kind,
                )
        return report.artifact

    if kind == LATEX:
        latex = fetch_latex(
            paper_id, store=resolved_store, session=session,
            registry=resolved_registry,
            **_filter_kwargs(kwargs, LATEX_KWARGS),
        )
        return latex.artifact

    if kind == HTML:
        html = fetch_html(
            paper_id, store=resolved_store, session=session,
            registry=resolved_registry,
            **_filter_kwargs(kwargs, HTML_KWARGS),
        )
        return html.artifact

    raise ValueError(f"unknown artifact kind {kind!r}; expected one of {PREFERRED_ORDER}")


#: Which keyword arguments each fetcher understands. Keeping this explicit is
#: what lets 'ensure_all' take a single kwargs dict without silently dropping
#: or mis-routing an option.
PDF_KWARGS = frozenset({"extra_urls", "deadline", "allow_title_check", "use_cache", "deep", "sleep"})
LATEX_KWARGS = frozenset({"deadline", "use_cache", "sleep"})
HTML_KWARGS = frozenset({"deadline", "use_cache", "sleep"})


def _filter_kwargs(kwargs: dict[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if key in allowed}


def ensure_all(
    identifier: str | PaperId,
    *,
    store: Optional[Store] = None,
    session: Optional[requests.Session] = None,
    paper: Any = None,
    kinds: tuple[str, ...] = PREFERRED_ORDER,
    registry: Optional[RateLimiterRegistry] = None,
    **kwargs: Any,
) -> EnsureResult:
    """Fetch every requested kind, best-effort.

    Unlike 'ensure', a failure for one kind never prevents the others: the
    result records what succeeded and notes what did not.
    """
    paper_id = _resolve_fetch_id(identifier)
    from ..core.ratelimit import default_registry as _default_registry

    resolved_registry = registry if registry is not None else _default_registry()
    resolved_store = store or Store.from_settings()
    result = EnsureResult(identifier=paper_id)

    for kind in kinds:
        if kind == PDF:
            # The PDF path returns a report; going through 'ensure' would throw
            # away the resolver diagnostics that explain *why* nothing was
            # found. That explanation is the whole point when a DOI has no OA
            # copy and the user has not configured a contact address.
            try:
                report = fetch_pdf(
                    paper_id,
                    store=resolved_store,
                    session=session,
                    paper=paper,
                    registry=resolved_registry,
                    **_filter_kwargs(kwargs, PDF_KWARGS),
                )
            except NotAvailable as exc:
                result.notes[kind] = str(exc)
                result.errors[kind] = exc.kind or "not_available"
                continue
            except (FetchFailed, FetchError) as exc:
                result.notes[kind] = f"failed: {exc}"
                result.errors[kind] = exc.kind or "unknown"
                continue
            if report.artifact is not None:
                result.artifacts[kind] = report.artifact
            else:
                result.notes[kind] = report.reason
                result.errors[kind] = report.error_kind or "not_available"
            continue

        try:
            if kind == LATEX:
                latex = fetch_latex(
                    paper_id,
                    store=resolved_store,
                    session=session,
                    registry=resolved_registry,
                    **_filter_kwargs(kwargs, LATEX_KWARGS),
                )
                artifact = latex.artifact
                note = latex.note
            elif kind == HTML:
                html = fetch_html(
                    paper_id,
                    store=resolved_store,
                    session=session,
                    registry=resolved_registry,
                    **_filter_kwargs(kwargs, HTML_KWARGS),
                )
                artifact = html.artifact
                note = html.note
            else:
                artifact = ensure(
                    paper_id,
                    kind,
                    store=resolved_store,
                    session=session,
                    paper=paper,
                    registry=resolved_registry,
                    **kwargs,
                )
                note = ""
        except NotAvailable as exc:
            result.notes[kind] = str(exc) or "not available"
            result.errors[kind] = exc.kind or "not_available"
            continue
        except FetchFailed as exc:
            result.notes[kind] = f"failed: {exc}"
            result.errors[kind] = exc.kind or "unknown"
            continue
        except FetchError as exc:
            result.notes[kind] = str(exc)
            result.errors[kind] = exc.kind or "unknown"
            continue
        if artifact is not None:
            result.artifacts[kind] = artifact
        else:
            result.notes[kind] = note or "not available"
            result.errors[kind] = "not_available"

    return result


def fetch_report(
    identifier: str | PaperId,
    *,
    store: Optional[Store] = None,
    session: Optional[requests.Session] = None,
    paper: Any = None,
    registry: Optional[RateLimiterRegistry] = None,
    **kwargs: Any,
) -> FetchReport:
    """Like 'ensure' for PDFs, but returns the full attempt log.

    The CLI uses this to explain failures; 'ensure' is for callers that only
    care whether it worked.
    """
    paper_id = _resolve_fetch_id(identifier)
    from ..core.ratelimit import default_registry as _default_registry

    resolved_registry = registry if registry is not None else _default_registry()
    return fetch_pdf(
        paper_id,
        store=store or Store.from_settings(),
        session=session,
        paper=paper,
        registry=resolved_registry,
        **kwargs,
    )


__all__ = [
    "CORE_API",
    "Candidate",
    "DownloadResult",
    "EUROPEPMC_SEARCH",
    "EnsureResult",
    "FetchError",
    "FetchFailed",
    "FetchReport",
    "HtmlReport",
    "LatexReport",
    "NotAPdf",
    "NotAvailable",
    "OPENAIRE_API",
    "PREFERRED_ORDER",
    "ResolverIssue",
    "TITLE_SIMILARITY_THRESHOLD",
    "TitleMismatch",
    "UNPAYWALL_API",
    "Attempt",
    "candidates_for",
    "download_to_tempfile",
    "ensure",
    "ensure_all",
    "fetch_html",
    "fetch_latex",
    "fetch_pdf",
    "fetch_report",
    "looks_like_pdf",
    "pdf_support_available",
    "resolve_core",
    "resolve_europepmc",
    "resolve_openaire",
    "resolve_unpaywall",
    "resolver_chain",
    "title_similarity",
    "titles_match",
    "verify_pdf_title",
]
