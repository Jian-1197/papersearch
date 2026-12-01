"""Command handlers: parse arguments, call one layer, hand back plain data.

Nothing here formats text and nothing here decides exit codes -- 'app.py' does
both. Keeping the handlers data-only is what makes '--json' trustworthy: the
same dict feeds the table renderer and the JSON encoder, so the two can never
disagree.

Each handler returns 'Outcome(payload, exit_code)'.
"""

from __future__ import annotations

import re
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Optional

from ..core.config import DEFAULT_SOURCES
from ..core.ids import ARXIV, DOI, OPENALEX, UNKNOWN, canonicalize_arxiv_alias, parse_id
from ..core.model import SORT_CHOICES, postprocess_papers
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
    build,
    parse_year_range,
    search_all_sync,
    validate_source_filter,
)
from .output import (
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_USAGE,
    parse_fields,
    project_many,
)
from .policy import exit_code_for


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

    names = _parse_valid_sources(args.sources)

    effective_sources = names or list(DEFAULT_SOURCES)
    kwargs: dict[str, Any] = {}

    year_raw = getattr(args, "year", None)
    if year_raw is not None:
        try:
            year_range = parse_year_range(year_raw)
        except ValueError as exc:
            raise SystemExit(_usage(str(exc)))
        if year_range is not None:
            kwargs["year"] = year_range.canonical

    sort = getattr(args, "sort", "relevance")
    if sort not in SORT_CHOICES:
        raise SystemExit(
            _usage(f"unknown sort {sort!r}; expected one of: {', '.join(SORT_CHOICES)}")
        )

    min_citations = getattr(args, "min_citations", None)
    if min_citations is not None and (
        isinstance(min_citations, bool)
        or not isinstance(min_citations, int)
        or min_citations < 0
    ):
        raise SystemExit(_usage("min-citations must be a non-negative integer"))

    filter_expr = getattr(args, "filter", None)
    if filter_expr is not None:
        try:
            kwargs["filter"] = validate_source_filter(effective_sources, filter_expr)
        except ValueError as exc:
            raise SystemExit(_usage(str(exc)))

    if getattr(args, "merge_fuzzy", False):
        kwargs["merge_fuzzy"] = True

    result: SearchResult = search_all_sync(
        args.query,
        names or None,
        limit=args.limit,
        timeout=args.timeout,
        **kwargs,
    )

    papers = postprocess_papers(
        result.papers,
        sort=sort,
        min_citations=min_citations,
    )
    records = [paper.to_dict() for paper in papers]
    payload = {
        "query": result.query,
        "count": len(papers),
        "papers": project_many(records, fields),
        "per_source": result.per_source,
        "errors": result.errors,
        "source_status": dict(result.source_status),
    }
    if fields:
        # The renderer needs to know which columns to draw, but '_fields' is
        # stripped before output so the JSON stays clean.
        payload["_fields"] = fields
    if sort == "citations" or min_citations is not None:
        payload["_show_citations"] = True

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
            sources=args.sources or None,
            limit=args.limit,
            timeout=args.timeout,
            sort=getattr(args, "sort", "relevance"),
            min_citations=getattr(args, "min_citations", None),
            resume=not args.fresh,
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
    """List the registered sources and whether their credentials are set."""
    rows = []
    for name in available():
        factory = SOURCES[name]
        rows.append(
            {
                "name": name,
                "host": _host_of(factory.BASE_URL),
                "key_optional": name in {"core", "openalex", "zenodo"},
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
            exit_code=EXIT_NOT_FOUND,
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

    payload = {
        "identifier": str(identifier),
        "store": str(store.root),
        "artifacts": {
            kind: _artifact_payload(artifact)
            for kind, artifact in result.artifacts.items()
        },
        "notes": dict(result.notes),
    }
    exit_code = exit_code_for("fetch", found=bool(result.artifacts))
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
            exit_code=EXIT_NOT_FOUND,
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
            exit_code=EXIT_NOT_FOUND,
        )

    store = Store.from_settings()
    try:
        artifact = ensure(identifier, LATEX, store=store)
    except FetchFailed as exc:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"could not fetch the source package: {exc}",
                "hint": f"paperx fetch {identifier} --pdf --json",
            },
            kind="tex",
            exit_code=EXIT_NOT_FOUND,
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
            exit_code=EXIT_NOT_FOUND,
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
                exit_code=EXIT_NOT_FOUND,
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
                exit_code=EXIT_NOT_FOUND,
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

        chunk, next_start = texsource.chunk_text(
            document.text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", texsource.DEFAULT_MAX_CHARS),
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
            exit_code=EXIT_NOT_FOUND,
        )
    if index < 1 or index > len(figures):
        return Outcome(
            payload={
                **base,
                "error": f"figure {index} out of range (1..{len(figures)})",
                "figures": [figure.to_dict() for figure in figures],
            },
            kind="tex-render",
            exit_code=EXIT_NOT_FOUND,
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
            exit_code=EXIT_NOT_FOUND,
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
                exit_code=EXIT_NOT_FOUND,
            )
        except (ValueError, OSError) as exc:
            return Outcome(
                payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
                kind="tex-render",
                exit_code=EXIT_NOT_FOUND,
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
            exit_code=EXIT_NOT_FOUND,
        )
    except (ValueError, OSError) as exc:
        return Outcome(
            payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
            kind="tex-render",
            exit_code=EXIT_NOT_FOUND,
        )

    return Outcome(
        payload={**base, "figure": figure.to_dict(), "rendered": info, "text": ""},
        kind="tex-render",
    )


def _artifact_payload(artifact) -> dict:
    """Shape an artifact for output, with its format sniffed from the bytes."""
    from .. import texsource

    try:
        fmt = texsource.detect_format(Path(artifact.path))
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
            exit_code=EXIT_NOT_FOUND,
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
            exit_code=EXIT_NOT_FOUND,
        )

    store = Store.from_settings()
    try:
        artifact = ensure(identifier, HTML, store=store)
    except FetchFailed as exc:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": f"could not fetch the HTML rendering: {exc}",
                "hint": f"paperx fetch {identifier} --pdf --json",
            },
            kind="html",
            exit_code=EXIT_NOT_FOUND,
        )

    if artifact is None:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "error": "arXiv has no HTML rendering for this paper",
                "hint": f"paperx tex {identifier}   (or fetch --pdf --json)",
            },
            kind="html",
            exit_code=EXIT_NOT_FOUND,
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
                exit_code=EXIT_NOT_FOUND,
            )
        chunk, next_start = texsource_chunk(
            text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", 12000),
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
            exit_code=EXIT_NOT_FOUND,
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
                exit_code=EXIT_NOT_FOUND,
            )
        return Outcome(
            payload={**base, "table": found.to_dict(), "text": ""},
            kind="html-table",
        )

    if getattr(args, "files", False):
        return Outcome(payload={**base, "text": ""}, kind="html-files")

    chunk, next_start = texsource_chunk(
        document.markdown,
        start=getattr(args, "offset", 0),
        max_chars=getattr(args, "max_chars", 12000),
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


def texsource_chunk(text: str, *, start: int = 0, max_chars: int = 12000):
    """Paginate without importing the whole texsource module for one helper."""
    from ..texsource import chunk_text

    return chunk_text(text, start=start, max_chars=max_chars)

# -- cite ------------------------------------------------------------------


def cmd_cite(args: Any) -> Outcome:
    """Emit a citation entry for one or more identifiers."""
    from ..cite import cite_many

    store = Store.from_settings()
    prefer_published = not bool(getattr(args, "preprint", False))
    use_cache = not bool(getattr(args, "force", False))
    results = cite_many(
        args.identifiers,
        fmt=args.format,
        store=store,
        prefer_published=prefer_published,
        use_cache=use_cache,
    )
    entries = [result.to_dict() for result in results]
    missing = [entry for entry in entries if "error" in entry]
    return Outcome(
        payload={"format": args.format, "entries": entries},
        kind="cite",
        exit_code=exit_code_for(
            "cite", found=not (missing and len(missing) == len(entries))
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
        identifier, note = _graph_identifier(raw)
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


def _graph_identifier(raw: str) -> tuple[str, str]:
    """Translate a user-supplied identifier into one OpenAlex accepts.

    Returns (identifier, note) where 'note' is empty unless a substitution was
    made. Raises ValueError for input that cannot be resolved.
    """
    parsed = parse_id(raw)

    if parsed.kind == ARXIV:
        # arXiv assigns every paper a DataCite DOI of this shape, which is how
        # OpenAlex indexes arXiv preprints.
        doi = f"10.48550/arXiv.{parsed.value}"
        return doi, f"arXiv id translated to its DataCite DOI: {doi}"

    if parsed.kind == DOI:
        return parsed.value, ""

    if parsed.kind == OPENALEX:
        return parsed.value, ""

    raise ValueError(
        "citation graphs need a DOI or an OpenAlex work ID "
        f"(got {raw!r}); a title is ambiguous, and PMID/PMCID are not "
        "indexed by OpenAlex"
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
        record = watches.add(args.topic, sources=_parse_valid_sources(args.sources) or None)
        return Outcome(payload={"watch": record}, kind="watch-add")

    if args.action == "check":
        try:
            results = watches.check(args.topic, limit=args.limit, timeout=args.timeout)
        except KeyError as exc:
            # A typo'd topic must not look like "no new papers" (exit 0).
            return Outcome(
                payload={"topic": args.topic, "error": str(exc.args[0])},
                kind="read",
                exit_code=EXIT_NOT_FOUND,
            )
        return Outcome(payload={"results": results}, kind="watch-check")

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
                exit_code=EXIT_NOT_FOUND,
            )
        reveal = bool(getattr(args, "reveal", False))
        raw_value = values[key]
        display_value = (
            raw_value if (reveal or not is_secret_key(key)) else mask_secret(raw_value)
        )
        return Outcome(payload={"key": key, "value": display_value}, kind="config-get")

    raise SystemExit(_usage(f"unknown config action {args.action!r}"))


_QUOTA_SOURCES_FOR_CONFIG_KEY: dict[str, tuple[str, ...]] = {
    "email": ("openalex", "crossref", "acm"),
    "openalex_email": ("openalex",),
    "openalex_api_key": ("openalex",),
    "crossref_email": ("crossref", "acm"),
    "core_api_key": ("core",),
    "zenodo_access_token": ("zenodo",),
}


def _invalidate_quota_for_config_key(key: str) -> None:
    targets = _QUOTA_SOURCES_FOR_CONFIG_KEY.get(key)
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
                "human": _human_bytes(stats["bytes"]),
                "by_kind": kinds,
            },
            kind="store-stats",
        )

    if args.action == "gc":
        return Outcome(
            payload=_collect_garbage(store, dry_run=not args.yes),
            kind="store-gc",
        )

    raise SystemExit(_usage(f"unknown store action {args.action!r}"))


def _collect_garbage(store: Store, *, dry_run: bool) -> dict:
    """Delete objects no index entry points at.

    Every digest referenced by any index file is kept. Objects are removed only
    when nothing points at them, which is the safe direction: an orphaned
    object wastes space, a deleted live one breaks a cached paper.
    """
    referenced: set[str] = set()
    for _kind, payload in store.iter_index():
        digest = payload.get("digest")
        if isinstance(digest, str):
            referenced.add(digest)

    orphans: list[tuple[str, int]] = []
    objects_root = store.root / "objects"
    for entry in sorted(objects_root.glob("*/*")) if objects_root.is_dir() else []:
        if not entry.is_file() or entry.name.startswith("."):
            continue
        if entry.name not in referenced:
            orphans.append((entry.name, entry.stat().st_size))

    freed = sum(size for _, size in orphans)
    removed = 0
    if not dry_run:
        for digest, _size in orphans:
            target = objects_root / digest[:2] / digest
            try:
                target.unlink()
                removed += 1
            except OSError:
                continue

    return {
        "root": str(store.root),
        "dry_run": dry_run,
        "referenced": len(referenced),
        "orphans": len(orphans),
        "removed": removed,
        "bytes": freed,
        "human": _human_bytes(freed),
    }


# -- helpers ---------------------------------------------------------------


def _usage(message: str) -> int:
    """Print a usage error to stderr and return the usage exit code."""
    import sys

    print(f"error: {message}", file=sys.stderr)
    return EXIT_USAGE


def _split_sources(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in re.split(r"[,\s]+", value) if part.strip()]


def _parse_valid_sources(value: Optional[str]) -> list[str]:
    names = _split_sources(value)
    unknown = [name for name in names if name not in SOURCES]
    if unknown:
        raise SystemExit(
            _usage(f"unknown source(s): {', '.join(unknown)}; available: {', '.join(available())}")
        )
    return names


def _host_of(url: str) -> str:
    from ..core.ratelimit import host_of

    return host_of(url)


def _human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"
