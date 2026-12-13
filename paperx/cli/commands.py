"""Search, retrieval and metadata commands. Keep the parser-facing API stable."""

from __future__ import annotations

from typing import Any

from ..core.ids import ARXIV, UNKNOWN, canonicalize_arxiv_alias, parse_id
from ..core.model import count_fuzzy_mergeable_duplicates
from ..core.store import HTML, LATEX, PDF, Store
from ..fetch import (
    PREFERRED_ORDER,
    FetchFailed,
    ensure,
    ensure_all,
)
from ..sources import (
    SOURCES,
    available,
    normalize_graph_identifier,
    search_all_sync,
)
from .local import cmd_config as cmd_config
from .local import cmd_store as cmd_store
from .local import cmd_watch as cmd_watch
from .outcome import Outcome, usage_error
from .output import (
    EXIT_USAGE,
    parse_fields,
    project_many,
)
from .policy import exit_code_for
from .reading import _artifact_payload, read_html, read_tex
from .reading import _render_tex_figure as _render_tex_figure
from .search_options import validate_search_options

# -- search ----------------------------------------------------------------


def cmd_search(args: Any) -> Outcome:
    """Search every requested source and list the papers."""
    if not str(getattr(args, "query", "") or "").strip():
        raise SystemExit(usage_error("query must not be empty"))

    # '--fields' is projected here rather than in the renderer, so '--json'
    # and the table view emit exactly the same projected records.
    try:
        fields = parse_fields(getattr(args, "fields", None))
    except ValueError as exc:
        raise SystemExit(usage_error(str(exc)))

    try:
        opts = validate_search_options(
            sources=getattr(args, "sources", None),
            limit=args.limit,
            year=getattr(args, "year", None),
            timeout=args.timeout,
            sort=getattr(args, "sort", "relevance"),
            min_citations=getattr(args, "min_citations", None),
            filter_expr=getattr(args, "filter", None),
            merge_fuzzy=bool(getattr(args, "merge_fuzzy", False)),
        )
    except ValueError as exc:
        raise SystemExit(usage_error(str(exc)))

    result = opts.execute(args.query, search_all_sync)
    papers = result.papers
    deduped_count = result.deduped_count
    filtered_out = result.filtered_out

    records = [paper.to_dict() for paper in papers]
    payload = {
        "query": result.query,
        "count": len(papers),
        "papers": project_many(records, fields),
        "per_source": result.per_source,
        "errors": result.errors,
        "source_status": dict(result.source_status),
    }
    if filtered_out > 0:
        payload["deduped_count"] = deduped_count
        payload["filtered_out"] = filtered_out
        if opts.min_citations is not None:
            payload["_min_citations"] = opts.min_citations
    if fields:
        # The renderer needs to know which columns to draw, but '_fields' is
        # stripped before output so the JSON stays clean.
        payload["_fields"] = fields
    if opts.sort == "citations" or opts.min_citations is not None:
        payload["_show_citations"] = True
    if not opts.merge_fuzzy and len(papers) > 1:
        duplicate_rows = count_fuzzy_mergeable_duplicates(papers)
        if duplicate_rows > 0:
            payload["_duplicate_hint"] = duplicate_rows

    for warning in result.warnings:
        payload.setdefault("warnings", []).append(warning)

    # A source that failed is reported, but it does not fail the command: the
    # user asked for papers and got them. Scripts that *do* want failure
    # semantics opt in with --fail-on-source-error.
    for name, reason in result.errors.items():
        payload.setdefault("warnings", []).append(f"{name}: {reason}")

    return Outcome(
        payload=payload,
        kind="search",
        exit_code=exit_code_for(
            "search",
            found=bool(papers),
            health=result.health,
            has_source_errors=bool(result.errors),
            strict=bool(getattr(args, "fail_on_source_error", False)),
        ),
    )


def cmd_search_batch(args: Any) -> Outcome:
    """Run a resumable batch of queries, saving progress after each one."""
    from .search_batch import BatchInputError, run_batch

    try:
        payload = run_batch(
            args.input,
            args.output,
            sources=getattr(args, "sources", None) or None,
            limit=args.limit,
            timeout=args.timeout,
            sort=getattr(args, "sort", "relevance"),
            min_citations=getattr(args, "min_citations", None),
            merge_fuzzy=bool(getattr(args, "merge_fuzzy", False)),
            resume=not args.fresh,
            trust_empty=bool(getattr(args, "trust_empty", False)),
        )
    except BatchInputError as exc:
        raise SystemExit(usage_error(str(exc)))

    exit_code = exit_code_for(
        "search-batch",
        has_failed_entries=bool(payload.get("failed")),
        has_source_errors=bool(payload.get("source_errors")),
        strict=bool(getattr(args, "fail_on_source_error", False)),
    )
    return Outcome(payload=payload, kind="search-batch", exit_code=exit_code)


def cmd_sources(args: Any) -> Outcome:
    """List the registered sources, their role, and whether keys are optional."""
    from ..core.config import DEFAULT_SOURCES

    default_set = set(DEFAULT_SOURCES)
    rows = []
    for name in available():
        factory = SOURCES[name]
        if name in default_set:
            role = "default-search"
        elif name == "core":
            role = "opt-in (fetch OA)"
        elif name == "zenodo":
            role = "opt-in (dataset/repo)"
        else:
            role = "opt-in"
        rows.append(
            {
                "name": name,
                "role": role,
                "host": _host_of(factory.BASE_URL),
                "key_optional": bool(getattr(factory, "KEY_OPTIONAL", False)),
            }
        )
    return Outcome(payload={"sources": rows}, kind="sources")


# -- fetch -----------------------------------------------------------------


def cmd_fetch(args: Any) -> Outcome:
    """Download artifacts for one identifier into the store."""
    identifier = canonicalize_arxiv_alias(parse_id(args.identifier))
    store = Store.from_settings()

    wanted: tuple[str, ...]
    if args.tex:
        wanted = (LATEX,)
    elif args.html:
        wanted = (HTML,)
    elif args.pdf:
        wanted = (PDF,)
    else:
        wanted = PREFERRED_ORDER

    if identifier.kind == UNKNOWN:
        # Neither an archive URL nor a PDF: nothing to fetch.
        return Outcome(
            payload={"identifier": args.identifier, "artifacts": {}, "notes": {
                "identifier": "not a recognised paper id (expected arXiv id, DOI, PMID or PMCID)"
            }},
            kind="fetch",
            exit_code=exit_code_for("fetch", found=False, error_kind="not_found"),
        )

    fetch_kwargs: dict[str, Any] = {"use_cache": not args.force}
    if getattr(args, "deep", False):
        fetch_kwargs["deep"] = True

    result = ensure_all(
        identifier,
        store=store,
        kinds=wanted,
        **fetch_kwargs,
    )

    result_errors = dict(getattr(result, "errors", {}) or {})
    error_kind = getattr(result, "error_kind", "")
    if not error_kind and not result.artifacts and result_errors:
        error_kind = next(
            (k for k in result_errors.values() if k and k not in {"not_available", "not_found"}),
            "not_available",
        )

    payload: dict[str, Any] = {
        "identifier": str(identifier),
        "store": str(store.root),
        "artifacts": {
            kind: _artifact_payload(artifact)
            for kind, artifact in result.artifacts.items()
        },
        "notes": dict(result.notes),
    }
    if result_errors:
        payload["errors"] = result_errors
    exit_code = exit_code_for(
        "fetch",
        found=bool(result.artifacts),
        error_kind=error_kind,
    )
    return Outcome(payload=payload, kind="fetch", exit_code=exit_code)



# -- tex -------------------------------------------------------------------


def cmd_tex(args: Any) -> Outcome:
    """Show a paper's LaTeX source, ungarbled and complete.

    This replaces the old 'read' command. It deliberately returns the *source*
    rather than a cleaned-up rendering: every transformation that decides what
    a reader does not need -- dropping tables, figures, equations, or citations
    -- loses content that is present in the paper and visible in the compiled
    PDF. Splicing \\input files and stripping comments are the only edits made
    here, and neither removes anything that renders.
    """
    identifier = canonicalize_arxiv_alias(parse_id(args.identifier))
    if identifier.kind == UNKNOWN:
        return Outcome(
            payload={
                "identifier": args.identifier,
                "error": "not a recognised paper id (expected arXiv id, DOI, PMID or PMCID)",
            },
            kind="tex",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )

    # LaTeX source exists only for arXiv. Saying so plainly -- and naming the
    # command that *does* work for this identifier -- is the difference between
    # an agent retrying a dead path and one that switches to the PDF.
    if identifier.kind != ARXIV:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"LaTeX source is only available for arXiv papers; "
                         f"{identifier.kind} identifiers have no source package",
                "hint": f"paperx fetch {identifier} --pdf --json  "
                        f"then read the file at payload.artifacts.pdf.path",
            },
            kind="tex",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )

    store = Store.from_settings()
    try:
        artifact = ensure(identifier, LATEX, store=store)
    except FetchFailed as exc:
        err_kind = exc.kind or "unknown"
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"could not fetch the source package: {exc}",
                "error_kind": err_kind,
                "hint": f"paperx fetch {identifier} --pdf --json",
            },
            kind="tex",
            exit_code=exit_code_for("tex", found=False, error_kind=err_kind),
        )

    if artifact is None:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": "arXiv has no LaTeX source for this paper",
                "hint": f"paperx fetch {identifier} --pdf --json  "
                        f"or  paperx fetch {identifier} --html --json",
            },
            kind="tex",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )

    return read_tex(args, identifier, artifact)


# -- html ------------------------------------------------------------------


def cmd_html(args: Any) -> Outcome:
    """Show a paper's arXiv HTML rendering, projected to Markdown or raw.

    This is the second way to read a paper, not a replacement for 'tex'. It
    exists because the LaTeXML build carries structure the source only implies:
    table cells with rowspan/colspan already applied, and papers whose LaTeX
    package is missing tables that the HTML build still has. Where a table was
    published as an image, it says so instead of inventing cells.
    """
    identifier = canonicalize_arxiv_alias(parse_id(args.identifier))
    if identifier.kind == UNKNOWN:
        return Outcome(
            payload={
                "identifier": args.identifier,
                "error": "not a recognised paper id (expected arXiv id, DOI, PMID or PMCID)",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind="not_found"),
        )

    if identifier.kind != ARXIV:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"HTML rendering is only available for arXiv papers; "
                         f"{identifier.kind} identifiers have none",
                "hint": f"paperx fetch {identifier} --pdf --json  "
                        f"then read the file at payload.artifacts.pdf.path",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind="not_available"),
        )

    store = Store.from_settings()
    try:
        artifact = ensure(identifier, HTML, store=store)
    except FetchFailed as exc:
        err_kind = exc.kind or "unknown"
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"could not fetch the HTML rendering: {exc}",
                "error_kind": err_kind,
                "hint": f"paperx fetch {identifier} --pdf --json",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind=err_kind),
        )

    if artifact is None:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": "arXiv has no HTML rendering for this paper",
                "hint": f"paperx tex {identifier}   (or fetch --pdf --json)",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind="not_available"),
        )

    return read_html(args, identifier, artifact)


# -- resolve ---------------------------------------------------------------


def cmd_resolve(args: Any) -> Outcome:
    """Resolve authoritative IDs and Zotero-ready metadata for one or more identifiers."""
    from ..resolve import resolve_many

    store = Store.from_settings()
    prefer_published = not bool(getattr(args, "preprint", False))
    use_cache = not bool(getattr(args, "force", False))
    results = resolve_many(
        args.identifiers,
        store=store,
        prefer_published=prefer_published,
        use_cache=use_cache,
    )
    entries = [result.to_dict() for result in results]
    found = any(not result.error for result in results)
    has_failed_entries = any(bool(result.error) for result in results)
    succeeded = sum(1 for result in results if not result.error)
    failed = len(results) - succeeded
    stats = {
        "total": len(results),
        "succeeded": succeeded,
        "failed": failed,
        "cached": sum(1 for result in results if not result.error and result.cached),
        "upgraded": sum(1 for result in results if not result.error and result.upgraded),
        "needs_verification": sum(
            1
            for result in results
            if not result.error and bool((result.verification or {}).get("needs_verification"))
        ),
    }
    error_kind = ""
    if not found:
        kinds = [
            result.error_kind or "not_found"
            for result in results
            if result.error
        ]
        error_kind = next((k for k in kinds if k != "not_found"), "not_found")
    return Outcome(
        payload={"stats": stats, "entries": entries},
        kind="resolve",
        exit_code=exit_code_for(
            "resolve",
            found=found,
            has_failed_entries=has_failed_entries,
            error_kind=error_kind,
        ),
    )


# -- graph -----------------------------------------------------------------


def cmd_graph(args: Any) -> Outcome:
    """One hop of the citation graph for one work.

    OpenAlex accepts only a DOI or an OpenAlex W-id; a bare arXiv id is not an
    identifier it knows. Since typing an arXiv id is the most natural thing to
    do in this CLI, it is translated to its DataCite DOI (10.48550/arXiv.<id>)
    first, and the payload records that substitution so the output is not
    mysterious.
    """
    from ..sources import OpenAlexRelationError, build

    raw = args.identifier
    # Default is references: "what did this build on" is the common question,
    # and it is the cheaper direction to read. The flags are named after the
    # seed ("this paper cites" / "this paper is cited by"), so the resolution
    # here is a direct read of the flag, not a translation between two
    # vocabularies. 'references_mode' is accepted but not required: an omitted
    # direction means references.
    cited_by = bool(getattr(args, "cited_by", False))
    direction = "cited-by" if cited_by else "references"
    try:
        identifier, note = normalize_graph_identifier(raw)
    except ValueError as exc:
        return Outcome(
            payload={"identifier": raw, "direction": direction, "error": str(exc)},
            kind="graph",
            exit_code=EXIT_USAGE,
        )

    searcher = build("openalex")
    try:
        if cited_by:
            result = searcher.get_citations(
                identifier,
                max_results=args.limit,
                filter=args.filter or "",
                max_requests=args.max_requests,
                timeout_seconds=args.timeout,
            )
        else:
            result = searcher.get_references(
                identifier,
                max_results=args.limit,
                filter=args.filter or "",
                max_requests=args.max_requests,
                timeout_seconds=args.timeout,
            )
    except ValueError as exc:
        return Outcome(
            payload={"identifier": identifier, "direction": direction, "error": str(exc)},
            kind="graph",
            exit_code=EXIT_USAGE,
        )
    except OpenAlexRelationError as exc:
        error_kind = getattr(exc, "kind", "") or (
            "not_found" if "not found" in str(exc).lower() else "unknown"
        )
        return Outcome(
            payload={"identifier": identifier, "direction": direction, "error": str(exc)},
            kind="graph",
            exit_code=exit_code_for("graph", error_kind=error_kind),
        )

    payload = {
        "identifier": identifier,
        "requested": raw,
        "direction": direction,
        "work_id": result["work_id"],
        "count": result["total"],
        "total_available": result["total_available"],
        "truncated": result["truncated"],
        "stop_reason": result["stop_reason"],
        "papers": result["papers"],
    }
    if note:
        payload["note"] = note
    if (
        direction == "references"
        and not result["total"]
        and str(identifier).startswith("10.48550/arXiv.")
    ):
        # OpenAlex's records for arXiv preprints (keyed by the DataCite DOI)
        # frequently carry an empty referenced_works list even when the
        # published version has a full bibliography. Saying nothing made this
        # look like "the paper cites nothing", which is almost never true.
        extra = (
            "the OpenAlex record for this arXiv preprint lists no "
            "references; try the published version's DOI if one exists"
        )
        payload["note"] = f"{payload.get('note', '')}; {extra}" if payload.get("note") else extra
    return Outcome(
        payload=payload,
        kind="graph",
        exit_code=exit_code_for("graph", found=bool(result["total"])),
    )


def _host_of(url: str) -> str:
    from ..core.ratelimit import host_of

    return host_of(url)
