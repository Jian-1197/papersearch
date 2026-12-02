"""Command handlers: parse arguments, call one layer, hand back plain data.

Nothing here formats text and nothing here decides exit codes -- 'app.py' does
both. Keeping the handlers data-only is what makes '--json' trustworthy: the
same dict feeds the table renderer and the JSON encoder, so the two can never
disagree.

Each handler returns 'Outcome(payload, exit_code)'.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..core.ids import ARXIV, UNKNOWN, canonicalize_arxiv_alias, parse_id
from ..core.io import DEFAULT_MAX_CHARS, chunk_text, detect_format, format_bytes
from ..core.model import count_fuzzy_mergeable_duplicates, postprocess_papers
from ..core.store import HTML, LATEX, PDF, Store
from ..fetch import (
    PREFERRED_ORDER,
    FetchFailed,
    ensure,
    ensure_all,
)
from ..sources import (
    SOURCES,
    SearchResult,
    available,
    normalize_graph_identifier,
    search_all_sync,
)
from .output import (
    EXIT_OK,
    EXIT_USAGE,
    parse_fields,
    project_many,
)
from .policy import exit_code_for
from .search_options import parse_sources_value, validate_search_options


@dataclass(slots=True)
class Outcome:
    """What a handler produced: data for the renderer and an exit code."""

    payload: Any = None
    exit_code: int = EXIT_OK
    message: str = ""
    #: Set when the payload needs a bespoke rendering (e.g. chunk pagination).
    kind: str = ""


# -- search ----------------------------------------------------------------


def cmd_search(args: Any) -> Outcome:
    """Search every requested source and list the papers."""
    if not str(getattr(args, "query", "") or "").strip():
        raise SystemExit(_usage("query must not be empty"))

    # '--fields' is projected here rather than in the renderer, so '--json'
    # and the table view emit exactly the same projected records.
    try:
        fields = parse_fields(getattr(args, "fields", None))
    except ValueError as exc:
        raise SystemExit(_usage(str(exc)))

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
        raise SystemExit(_usage(str(exc)))

    search_kwargs = opts.to_search_kwargs()
    if opts.sort != "relevance":
        search_kwargs["sort"] = opts.sort
    if opts.min_citations is not None:
        search_kwargs["min_citations"] = opts.min_citations

    result: SearchResult = search_all_sync(
        args.query,
        list(opts.sources),
        **search_kwargs,
    )

    if result.deduped_count is not None:
        papers = list(result.papers)
        deduped_count = result.deduped_count
        filtered_out = result.filtered_out
    else:
        papers = postprocess_papers(
            result.papers,
            sort=opts.sort,
            min_citations=opts.min_citations,
        )
        deduped_count = len(result.papers)
        filtered_out = max(0, deduped_count - len(papers))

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
        raise SystemExit(_usage(str(exc)))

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
    import tempfile
    from .. import texsource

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

    artifact_info = _artifact_payload(artifact)

    # '--extract' hands back the unpacked tree and stops: the caller wants the
    # files themselves, including the figure binaries the text can only point at.
    if getattr(args, "extract", None):
        target = Path(args.extract).expanduser().resolve()
        try:
            files = texsource.unpack(Path(artifact.path), target)
        except texsource.TexSourceError as exc:
            return Outcome(
                payload={
                    "identifier": str(identifier),
                    "artifact": artifact_info,
                    "error": str(exc),
                    "hint": _tex_fallback_hint(identifier),
                },
                kind="tex",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "extracted_to": str(target),
                "files": files,
            },
            kind="tex-extract",
        )

    workdir = Path(tempfile.mkdtemp(prefix="paperx-tex-"))
    try:
        try:
            document = texsource.read_package(
                Path(artifact.path),
                workdir=workdir,
                entry=getattr(args, "entry", None),
                keep_comments=getattr(args, "keep_comments", False),
                include_figures=True,
            )
        except texsource.TexSourceError as exc:
            return Outcome(
                payload={
                    "identifier": str(identifier),
                    "artifact": artifact_info,
                    "error": str(exc),
                    "hint": _tex_fallback_hint(identifier),
                },
                kind="tex",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )

        base = {
            "identifier": str(identifier),
            "artifact": artifact_info,
            **document.to_dict(),
        }

        # '--render N' draws one figure and stops. It is how a vector figure
        # becomes observable at all: the file holds drawing instructions, not
        # text, so every other read of it is empty by construction.
        render_index = getattr(args, "render", None)
        if render_index is not None:
            return _render_tex_figure(
                identifier, base, document, workdir, render_index, args,
            )

        if getattr(args, "files", False):
            return Outcome(payload=base, kind="tex-files")

        chunk, next_start = chunk_text(
            document.text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
        )
        base["chunk"] = {
            "start": getattr(args, "offset", 0),
            "end": next_start,
            "total": len(document.text),
            "done": next_start >= len(document.text),
            "chars": len(chunk),
        }
        base["text"] = chunk
        return Outcome(payload=base, kind="tex")
    finally:
        import shutil as _shutil

        _shutil.rmtree(workdir, ignore_errors=True)


def _render_tex_figure(identifier, base: dict, document, workdir: Path, index: int, args) -> Outcome:
    """Rasterise or export the N-th figure from --files (1-based)."""
    from .. import texsource

    figures = document.figures
    if not figures:
        return Outcome(
            payload={**base, "error": "no figures found in this package", "text": ""},
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )
    if index < 1 or index > len(figures):
        return Outcome(
            payload={
                **base,
                "error": f"figure {index} out of range (1..{len(figures)})",
                "figures": [figure.to_dict() for figure in figures],
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )

    figure = figures[index - 1]
    if not figure.resolved or not figure.path:
        return Outcome(
            payload={
                **base,
                "figure": figure.to_dict(),
                "error": f"figure {index} ({figure.ref}) is unresolved in this package",
                "hint": f"run 'paperx tex {identifier} --files' to see which figures resolved, "
                        f"or inspect the compiled PDF (paperx fetch {identifier} --pdf --json)",
                "text": "",
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )

    source = workdir / figure.path
    explicit_output = getattr(args, "output", None)
    if explicit_output:
        destination = Path(explicit_output)
    elif figure.kind == "raster":
        ext = source.suffix.lower() or ".png"
        destination = Path.cwd() / f"figure-{index}{ext}"
    else:
        destination = Path.cwd() / f"figure-{index}.png"

    # A raster figure is copied losslessly when extensions match, or converted
    # cleanly if the caller explicitly asked for a different format (e.g. .png).
    if figure.kind == "raster":
        try:
            info = texsource.export_raster(source, destination)
        except texsource.RenderUnavailable as exc:
            return Outcome(
                payload={
                    **base,
                    "figure": figure.to_dict(),
                    "error": str(exc),
                    "hint": f"omit --output or keep {source.suffix} to copy losslessly without PyMuPDF",
                    "text": "",
                },
                kind="tex-render",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        except (ValueError, OSError) as exc:
            return Outcome(
                payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
                kind="tex-render",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        return Outcome(
            payload={**base, "figure": figure.to_dict(), "rendered": info, "text": ""},
            kind="tex-render",
        )

    try:
        info = texsource.render_figure(
            source,
            destination,
            page=getattr(args, "page", 1),
            dpi=getattr(args, "dpi", 150),
        )
    except texsource.RenderUnavailable as exc:
        return Outcome(
            payload={
                **base,
                "figure": figure.to_dict(),
                "error": str(exc),
                "hint": f"paperx fetch {identifier} --pdf --json",
                "text": "",
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )
    except (ValueError, OSError) as exc:
        return Outcome(
            payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )

    return Outcome(
        payload={**base, "figure": figure.to_dict(), "rendered": info, "text": ""},
        kind="tex-render",
    )


def _artifact_payload(artifact) -> dict:
    """Shape an artifact for output, with its format sniffed from the bytes."""
    try:
        fmt = detect_format(Path(artifact.path))
    except Exception:  # pragma: no cover - the file is in our own store
        fmt = "unknown"
    return {
        "digest": artifact.digest,
        "size": artifact.size,
        "path": str(artifact.path),
        "format": fmt,
    }


def _tex_fallback_hint(identifier) -> str:
    return (
        f"paperx fetch {identifier} --pdf --json   "
        f"(or --html) and read the file at the returned path"
    )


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

    artifact_info = _artifact_payload(artifact)

    # --raw hands back the stored markup untouched, for a caller that would
    # rather parse it itself.
    if getattr(args, "raw", False):
        try:
            text = Path(artifact.path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return Outcome(
                payload={"identifier": str(identifier), "error": str(exc)},
                kind="html",
                exit_code=exit_code_for("html", found=False, error_kind="not_available"),
            )
        chunk, next_start = chunk_text(
            text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
        )
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "chunk": {
                    "start": getattr(args, "offset", 0),
                    "end": next_start,
                    "total": len(text),
                    "done": next_start >= len(text),
                },
                "text": chunk,
            },
            kind="html-raw",
        )

    from .. import htmlsource

    try:
        document = htmlsource.project(Path(artifact.path))
    except htmlsource.HtmlSourceError as exc:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "error": str(exc),
                "hint": f"paperx tex {identifier}",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind="not_available"),
        )

    base = {"identifier": str(identifier), "artifact": artifact_info, **document.to_dict()}

    # '--table N' is the reason this command exists: fetch exactly one table
    # rather than re-reading a whole paper to find it.
    wanted = getattr(args, "table", None)
    if wanted is not None:
        found = _find_table(document.tables, wanted)
        if found is None:
            return Outcome(
                payload={
                    **base,
                    "error": f"no table matching {wanted!r}",
                    "available": [
                        f"{table.id or '?'}  {(table.caption or '')[:80]}"
                        for table in document.tables
                    ],
                },
                kind="html-table",
                exit_code=exit_code_for("html", found=False, error_kind="not_found"),
            )
        return Outcome(
            payload={**base, "table": found.to_dict(), "text": ""},
            kind="html-table",
        )

    if getattr(args, "files", False):
        return Outcome(payload={**base, "text": ""}, kind="html-files")

    chunk, next_start = chunk_text(
        document.markdown,
        start=getattr(args, "offset", 0),
        max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
    )
    base["chunk"] = {
        "start": getattr(args, "offset", 0),
        "end": next_start,
        "total": len(document.markdown),
        "done": next_start >= len(document.markdown),
    }
    base["text"] = chunk
    return Outcome(payload=base, kind="html")


def _find_table(tables, wanted):
    """Locate a table by 1-based position, LaTeXML id, or caption fragment."""
    if not tables:
        return None
    target = str(wanted).strip()
    if target.isdigit():
        index = int(target) - 1
        if 0 <= index < len(tables):
            return tables[index]
    lowered = target.casefold()
    for table in tables:
        if (table.id or "").casefold() == lowered:
            return table
    for table in tables:
        if lowered in (table.caption or "").casefold():
            return table
    return None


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


# -- watch -----------------------------------------------------------------


def cmd_watch(args: Any) -> Outcome:
    """Topic watches: a stored query plus a last-checked timestamp."""
    from .watch import WatchStore

    watches = WatchStore.from_settings()

    if args.action == "list":
        return Outcome(payload={"watches": watches.list()}, kind="watch-list")

    if args.action == "add":
        if not args.topic:
            raise SystemExit(_usage("watch add needs a topic"))
        try:
            selected_sources = list(
                parse_sources_value(
                    getattr(args, "sources", None) or None,
                    default_to_all=False,
                    allow_empty=True,
                )
            )
        except ValueError as exc:
            raise SystemExit(_usage(str(exc)))
        record = watches.add(args.topic, sources=selected_sources or None)
        return Outcome(payload={"watch": record}, kind="watch-add")

    if args.action == "remove":
        if not args.topic:
            raise SystemExit(_usage("watch remove needs a topic"))
        if watches.remove(args.topic):
            return Outcome(payload={"removed": args.topic}, kind="watch-remove")
        return Outcome(
            payload={"error": f"no watch for {args.topic!r}"},
            kind="watch-remove",
            exit_code=exit_code_for("watch-remove", found=False),
        )

    if args.action == "check":
        try:
            results = watches.check(args.topic, limit=args.limit, timeout=args.timeout)
        except KeyError as exc:
            # A typo'd topic must not look like "no new papers" (exit 0).
            return Outcome(
                payload={"topic": args.topic, "error": str(exc.args[0])},
                kind="watch-check",
                exit_code=exit_code_for("watch-check", found=False, error_kind="not_found"),
            )
        has_source_errors = any(bool(item.get("errors")) for item in results)
        found = any(int(item.get("total") or 0) > 0 for item in results)
        return Outcome(
            payload={"results": results},
            kind="watch-check",
            exit_code=exit_code_for(
                "watch-check",
                found=found,
                has_source_errors=has_source_errors,
                strict=bool(getattr(args, "fail_on_source_error", False)),
            ),
        )

    raise SystemExit(_usage(f"unknown watch action {args.action!r}"))


# -- config ----------------------------------------------------------------


def cmd_config(args: Any) -> Outcome:
    """Read or write the user config file.

    A command beats a documented environment variable here because the value
    has to survive across shells, IDE terminals and scheduled tasks; 'setx'
    only affects processes started afterwards, which fails silently once and
    then looks like a bug in the tool.
    """
    from ..core.userconfig import (
        KNOWN_KEYS,
        config_path,
        is_secret_key,
        load,
        mask_secret,
        redact_values,
        set_value,
        unset_value,
    )

    if args.action == "path":
        return Outcome(payload={"path": str(config_path())}, kind="config-path")

    if args.action == "list":
        reveal = bool(getattr(args, "reveal", False))
        raw_values = load()
        return Outcome(
            payload={
                "path": str(config_path()),
                "values": raw_values if reveal else redact_values(raw_values),
                "known": KNOWN_KEYS,
            },
            kind="config-list",
        )

    if args.action == "set":
        if not args.key or args.value is None:
            raise SystemExit(_usage("config set needs a key and a value"))
        try:
            path = set_value(args.key, args.value)
        except KeyError as exc:
            raise SystemExit(_usage(str(exc.args[0] if exc.args else exc)))
        key = args.key.strip().lower().replace("-", "_")
        _invalidate_quota_for_config_key(key)
        display_value = mask_secret(args.value) if is_secret_key(key) else args.value
        return Outcome(
            payload={"path": str(path), "key": key, "value": display_value},
            kind="config-set",
        )

    if args.action == "unset":
        if not args.key:
            raise SystemExit(_usage("config unset needs a key"))
        key = args.key.strip().lower().replace("-", "_")
        if key in {"quota", "quota_cache"}:
            from ..core.quota import QuotaCache

            removed = QuotaCache().clear()
            return Outcome(
                payload={"key": key, "removed": removed},
                kind="config-unset",
                exit_code=exit_code_for("config-unset", found=removed),
            )
        if key.endswith("_quota"):
            source_name = key[: -len("_quota")]
            if source_name in SOURCES:
                from ..core.quota import QuotaCache

                removed = QuotaCache().clear(source_name)
                return Outcome(
                    payload={"key": key, "removed": removed},
                    kind="config-unset",
                    exit_code=exit_code_for("config-unset", found=removed),
                )
        removed = unset_value(args.key)
        if removed:
            _invalidate_quota_for_config_key(key)
        return Outcome(
            payload={"key": key, "removed": removed},
            kind="config-unset",
            exit_code=exit_code_for("config-unset", found=removed),
        )

    if args.action == "get":
        if not args.key:
            raise SystemExit(_usage("config get needs a key"))
        values = load()
        key = args.key.lower().replace("-", "_")
        if key not in values:
            return Outcome(
                payload={"key": key, "value": None},
                kind="config-get",
                exit_code=exit_code_for("config-get", found=False),
            )
        reveal = bool(getattr(args, "reveal", False))
        raw_value = values[key]
        display_value = (
            raw_value if (reveal or not is_secret_key(key)) else mask_secret(raw_value)
        )
        return Outcome(payload={"key": key, "value": display_value}, kind="config-get")

    raise SystemExit(_usage(f"unknown config action {args.action!r}"))


def _invalidate_quota_for_config_key(key: str) -> None:
    from ..core.userconfig import quota_sources_for_key

    targets = quota_sources_for_key(key)
    if not targets:
        return
    from ..core.quota import QuotaCache

    cache = QuotaCache()
    for name in targets:
        cache.clear(name)


# -- store -----------------------------------------------------------------


def cmd_store(args: Any) -> Outcome:
    """Inspect or clean the artifact store."""
    store = Store.from_settings()

    if args.action == "stats":
        stats = store.stats()
        kinds: dict[str, int] = {}
        for kind, _payload in store.iter_index():
            kinds[kind] = kinds.get(kind, 0) + 1
        return Outcome(
            payload={
                "root": str(store.root),
                "objects": stats["objects"],
                "bytes": stats["bytes"],
                "human": format_bytes(stats["bytes"]),
                "by_kind": kinds,
            },
            kind="store-stats",
        )

    if args.action == "gc":
        return Outcome(
            payload=store.gc(dry_run=not args.yes),
            kind="store-gc",
        )

    raise SystemExit(_usage(f"unknown store action {args.action!r}"))


# -- helpers ---------------------------------------------------------------


def _usage(message: str) -> int:
    """Print a usage error to stderr and return the usage exit code."""
    import sys

    print(f"error: {message}", file=sys.stderr)
    return EXIT_USAGE


def _host_of(url: str) -> str:
    from ..core.ratelimit import host_of

    return host_of(url)
