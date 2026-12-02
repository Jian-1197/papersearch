"""The argument tree. Nothing but mapping.

Every subcommand declares its flags here and forwards them to a handler in
'commands.py'. If a line in this file does anything other than describe an
argument or call a handler, it belongs somewhere else.

Why argparse and not a CLI framework: the whole point of this project is one
implementation per concern. Adding typer or click would pull in a dependency
tree (and its own help/error conventions) to express what the standard library
already does, and argparse's 'subparsers' maps onto this command tree exactly.
"""

from __future__ import annotations

import argparse
import math
import re
from typing import Any, Optional, Sequence

from .. import __version__
from ..core.config import DEFAULT_SOURCES
from ..core.health import STATUS_TAGS
from ..core.http import status_map_from_errors
from . import commands
from .output import EXIT_OK, EXIT_USAGE, Output

PROG = "paperx"


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid positive number: {raw!r}") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive finite number, got {raw!r}")
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid positive integer: {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}")
    return value


def _non_negative_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid non-negative integer: {raw!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be a non-negative integer, got {raw!r}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Construct the full command tree."""
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Unified academic paper CLI: multi-source search plus deep arXiv reading.",
        epilog="Run 'paperx <command> --help' for command-specific options.",
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="emit machine-readable JSON instead of tables",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    parent = _common_parent()

    _add_search(subparsers, parent)
    _add_search_batch(subparsers, parent)
    _add_sources(subparsers, parent)
    _add_fetch(subparsers, parent)
    _add_tex(subparsers, parent)
    _add_html(subparsers, parent)
    _add_cite(subparsers, parent)
    _add_graph(subparsers, parent)
    _add_watch(subparsers, parent)
    _add_store(subparsers, parent)
    _add_config(subparsers, parent)

    return parser


# -- search ----------------------------------------------------------------


def _common_parent() -> argparse.ArgumentParser:
    """Flags accepted both before and after the subcommand.

    'argparse' only binds a top-level flag before the subcommand, but people
    write 'paperx search --json ...' as often as the other order. A parent
    parser shared by every subparser makes both work.

    'default=SUPPRESS' is essential: a normal default would be written into
    the namespace by the subparser and would overwrite the value the top-level
    flag already set.
    """
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--json", action="store_true", dest="json_output", default=argparse.SUPPRESS,
        help="emit machine-readable JSON instead of tables",
    )
    return parent


def _add_search(subparsers, parent) -> None:
    parser = subparsers.add_parser("search", help="search academic sources", parents=[parent])
    parser.add_argument("query", help="search query")
    parser.add_argument(
        "-s", "--sources", default=",".join(DEFAULT_SOURCES),
        help="comma-separated source names (default: all)",
    )
    parser.add_argument("-n", "--limit", type=_positive_int, default=10, help="results per source")
    parser.add_argument(
        "--fail-on-source-error",
        action="store_true",
        help="exit 3 if any requested source failed (useful in scripts)",
    )
    parser.add_argument(
        "--year",
        help="restrict by publication year or range (YYYY, YYYY-YYYY, YYYY-, -YYYY)",
    )
    parser.add_argument(
        "--sort",
        choices=("relevance", "citations", "date"),
        default="relevance",
        help="post-dedupe sort order (default: relevance; arxiv/openreview/zenodo lack native citations)",
    )
    parser.add_argument(
        "--min-citations",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="keep papers with at least N post-dedupe citations (enriched across sources)",
    )
    parser.add_argument(
        "--filter",
        default=None,
        help="native upstream filter for a single source only (openalex, crossref, acm)",
    )
    parser.add_argument(
        "--timeout", type=_positive_float, default=35.0, help="per-source timeout in seconds"
    )
    parser.add_argument(
        "--merge-fuzzy",
        action="store_true",
        help="also merge records sharing normalized title and first-author surname",
    )
    # 'default=SUPPRESS' is load-bearing: without it argparse writes this
    # subparser's default into the namespace and clobbers the global '--json'
    # parsed before the subcommand.
    parser.add_argument(
        "--fields", metavar="LIST", default=argparse.SUPPRESS,
        help="comma-separated paper fields to keep (e.g. title,doi,year)",
    )
    parser.set_defaults(handler=commands.cmd_search)


def _add_search_batch(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "search-batch", help="run a resumable JSON/JSONL query batch", parents=[parent]
    )
    parser.add_argument("input", help="JSON array or JSONL query file")
    parser.add_argument(
        "-o", "--output", required=True, help="checkpoint/result JSON path"
    )
    parser.add_argument(
        "-s", "--sources", default="", help="default comma-separated sources"
    )
    parser.add_argument(
        "-n", "--limit", type=_positive_int, default=10, help="default results per source"
    )
    parser.add_argument(
        "--sort",
        choices=("relevance", "citations", "date"),
        default="relevance",
        help="default post-dedupe sort order (default: relevance)",
    )
    parser.add_argument(
        "--min-citations",
        type=_non_negative_int,
        default=None,
        metavar="N",
        help="default minimum post-dedupe citations",
    )
    parser.add_argument(
        "--timeout", type=_positive_float, default=35.0, help="per-source timeout"
    )
    parser.add_argument(
        "--fail-on-source-error",
        action="store_true",
        help="exit 3 if any query has a source error (useful in scripts)",
    )
    parser.add_argument(
        "--fresh", action="store_true", help="ignore successful cached queries"
    )
    parser.set_defaults(handler=commands.cmd_search_batch)


def _add_sources(subparsers, parent) -> None:
    parser = subparsers.add_parser("sources", help="list available sources", parents=[parent])
    parser.set_defaults(handler=commands.cmd_sources)


# -- fetch -----------------------------------------------------------------


def _add_fetch(subparsers, parent) -> None:
    parser = subparsers.add_parser("fetch", help="download a paper into the store", parents=[parent])
    parser.add_argument("identifier", help="arXiv id, DOI, PMID or PMCID")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--tex", action="store_true", help="LaTeX source only")
    group.add_argument("--html", action="store_true", help="HTML rendering only")
    group.add_argument("--pdf", action="store_true", help="PDF only")
    parser.add_argument(
        "-f", "--force", action="store_true", help="ignore the cache and refetch"
    )
    parser.add_argument(
        "--deep",
        action="store_true",
        help="also query CORE, Europe PMC and OpenAIRE when Unpaywall finds no copy",
    )
    parser.set_defaults(handler=commands.cmd_fetch)


# -- tex -------------------------------------------------------------------


def _add_tex(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "tex",
        help="show a paper's complete LaTeX source",
        parents=[parent],
    )
    parser.add_argument("identifier", help="arXiv id (LaTeX source exists only for arXiv)")
    parser.add_argument("--files", action="store_true", help="list package members and figures, no text")
    parser.add_argument("--entry", metavar="FILE", help="force the entry .tex file")
    parser.add_argument("--extract", metavar="DIR", help="unpack the package into DIR and stop")
    parser.add_argument("--keep-comments", action="store_true", dest="keep_comments",
                        help="do not strip percent comments")
    parser.add_argument("--offset", type=_non_negative_int, default=0, help="start character for text mode")
    parser.add_argument("--max-chars", type=_positive_int, default=12000, dest="max_chars",
                        help="maximum characters to emit")
    parser.add_argument("--render", type=int, metavar="N",
                        help="render or export the N-th figure from --files (1-based)")
    parser.add_argument("--output", metavar="FILE", help="where to write the rendered figure")
    parser.add_argument("--page", type=_positive_int, default=1, help="page inside a multi-page figure file")
    parser.add_argument("--dpi", type=_positive_int, default=150, help="raster resolution for --render")
    parser.set_defaults(handler=commands.cmd_tex)


# -- html ------------------------------------------------------------------


def _add_html(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "html",
        help="show a paper's arXiv HTML rendering (Markdown projection)",
        parents=[parent],
    )
    parser.add_argument("identifier", help="arXiv id (HTML rendering exists only for arXiv)")
    parser.add_argument("--raw", action="store_true",
                        help="emit the stored HTML untouched instead of a projection")
    parser.add_argument("--files", action="store_true",
                        help="list tables and figures, no body text")
    parser.add_argument("--table", metavar="N",
                        help="show one table by position (1-based), id, or caption text")
    parser.add_argument("--offset", type=_non_negative_int, default=0, help="start character")
    parser.add_argument("--max-chars", type=_positive_int, default=12000, dest="max_chars",
                        help="maximum characters to emit")
    parser.set_defaults(handler=commands.cmd_html)


# -- cite ------------------------------------------------------------------


def _add_cite(subparsers, parent) -> None:
    parser = subparsers.add_parser("cite", help="emit a citation entry", parents=[parent])
    parser.add_argument(
        "identifiers",
        nargs="+",
        help="one or more identifiers (arXiv id, DOI, OpenAlex W-id, OpenReview id/URL, PMID or PMCID)",
    )
    parser.add_argument(
        "--format", choices=("bibtex", "ris"), default="bibtex", help="citation format"
    )
    parser.add_argument(
        "--preprint",
        action="store_true",
        help="keep arXiv preprint metadata instead of upgrading to the published version",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="ignore cached citation metadata and query sources again",
    )
    parser.set_defaults(handler=commands.cmd_cite)


# -- graph -----------------------------------------------------------------


def _add_graph(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "graph", help="one hop of the citation graph", parents=[parent]
    )
    parser.add_argument("identifier", help="DOI, arXiv id, or OpenAlex work ID")
    # The flags are named after the *seed* work, which is how the question is
    # asked out loud: "what does this paper cite" / "what cites this paper".
    # OpenAlex's own filter vocabulary names the edge from the returned work
    # instead, so its 'cites:' means our '--cited-by'. Keeping the user-facing
    # names seed-oriented is what stops that inversion from leaking out.
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--references", action="store_true", dest="references_mode",
        help="works this paper cites (default)",
    )
    group.add_argument(
        "--cited-by", action="store_true", dest="cited_by",
        help="works that cite this paper",
    )
    parser.add_argument("-n", "--limit", type=_positive_int, default=10, help="results to return")
    parser.add_argument(
        "--filter", default="", help="extra OpenAlex filter, e.g. 'from_publication_date:2024-01-01'"
    )
    parser.add_argument(
        "--max-requests", type=int, default=8, dest="max_requests",
        help="request budget for the lookup (2-8)",
    )
    parser.add_argument("--timeout", type=_positive_float, default=30.0, help="total budget in seconds")
    parser.set_defaults(handler=commands.cmd_graph, cited_by=False, references_mode=False)


# -- watch -----------------------------------------------------------------


def _add_watch(subparsers, parent) -> None:
    parser = subparsers.add_parser("watch", help="save a topic and check it later", parents=[parent])
    actions = parser.add_subparsers(dest="action", metavar="<action>")

    add = actions.add_parser("add", help="save a topic", parents=[parent])
    add.add_argument("topic", help="search query to follow")
    add.add_argument("-s", "--sources", default="", help="comma-separated sources")

    actions.add_parser("list", help="show saved topics", parents=[parent])

    remove = actions.add_parser("remove", help="delete a saved topic", parents=[parent])
    remove.add_argument("topic")
    remove.set_defaults(_remove=True)

    check = actions.add_parser("check", help="search saved topics for new papers", parents=[parent])
    check.add_argument("topic", nargs="?", help="only this topic")
    check.add_argument("-n", "--limit", type=_positive_int, default=5, help="results per topic")
    check.add_argument("--timeout", type=_positive_float, default=35.0)

    parser.set_defaults(handler=commands.cmd_watch)


# -- store -----------------------------------------------------------------


def _add_config(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "config", help="read or write the user config", parents=[parent]
    )
    actions = parser.add_subparsers(dest="action", metavar="<action>", required=True)
    list_cmd = actions.add_parser("list", help="show every configured value", parents=[parent])
    list_cmd.add_argument(
        "--reveal",
        action="store_true",
        help="show unmasked secret values",
    )
    actions.add_parser("path", help="print the config file location", parents=[parent])

    get = actions.add_parser("get", help="print one value", parents=[parent])
    get.add_argument("key")
    get.add_argument(
        "--reveal",
        action="store_true",
        help="show unmasked secret value",
    )

    setter = actions.add_parser("set", help="store one value", parents=[parent])
    setter.add_argument("key")
    setter.add_argument("value")

    unsetter = actions.add_parser("unset", help="remove one value", parents=[parent])
    unsetter.add_argument("key")

    parser.set_defaults(handler=commands.cmd_config)


def _add_store(subparsers, parent) -> None:
    parser = subparsers.add_parser("store", help="inspect or clean the artifact store", parents=[parent])
    actions = parser.add_subparsers(dest="action", metavar="<action>")
    actions.add_parser("stats", help="show size and counts", parents=[parent])
    gc = actions.add_parser("gc", help="delete objects no index entry references", parents=[parent])
    gc.add_argument("-y", "--yes", action="store_true", help="actually delete (default: dry run)")
    parser.set_defaults(handler=commands.cmd_store)


# -- dispatch --------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. Returns an exit code rather than exiting, so it is testable."""
    parser = build_parser()

    # argparse calls sys.exit(2) for usage errors. This CLI reserves 2 for
    # "not found", so those are caught and remapped to 1 -- a script that
    # branches on the exit code must not confuse "no such paper" with a typo.
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_OK
        return EXIT_USAGE if code != 0 else EXIT_OK

    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    # 'watch remove' has no dedicated handler: it is a one-line state edit.
    if getattr(args, "_remove", False):
        return _watch_remove(args)

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return EXIT_USAGE

    output = Output("json" if args.json_output else "table")

    try:
        outcome = handler(args)
    except SystemExit as exc:  # raised by _usage helpers
        return int(exc.code) if exc.code is not None else EXIT_USAGE
    except KeyboardInterrupt:
        output.error("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 - a CLI must not traceback at users
        if _debug_enabled():
            raise
        output.error(f"{type(exc).__name__}: {exc}")
        return EXIT_USAGE

    render(outcome, output)
    return outcome.exit_code


def _watch_remove(args: Any) -> int:
    from .watch import WatchStore

    removed = WatchStore.from_settings().remove(args.topic)
    output = Output("json" if args.json_output else "table")
    if not removed:
        output.error(f"no watch for {args.topic!r}")
        return 2
    if args.json_output:
        output.json({"removed": args.topic})
    else:
        output.write(f"removed {args.topic!r}")
    return EXIT_OK


def _debug_enabled() -> bool:
    import os

    return bool(os.environ.get("PAPERX_DEBUG"))


# -- rendering -------------------------------------------------------------


def render(outcome: Any, output: Output) -> None:
    """Turn an Outcome's payload into whatever the user asked for.

    JSON goes out verbatim: the payload is already the data model, so the
    machine-readable and human-readable views cannot drift apart.
    """
    if output.fmt == "json":
        payload = outcome.payload
        if isinstance(payload, dict) and any(k.startswith("_") for k in payload):
            # Private hints for the table renderer; never part of the JSON API.
            payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        output.json(payload)
        return

    kind = outcome.kind
    payload = outcome.payload or {}
    renderer = _RENDERERS.get(kind, _render_default)
    renderer(payload, output)


_HTTP_STATUS_MSG_RE = re.compile(r"\bHTTP\s*(\d{3})\b", re.IGNORECASE)


def _format_short_wait(seconds: float) -> str:
    if seconds >= 3600:
        return f"~{max(1, round(seconds / 3600))}h"
    if seconds >= 60:
        return f"~{max(1, round(seconds / 60))}m"
    return f"~{max(1, int(round(seconds)))}s"


def _format_unavailable_reason(info: dict[str, Any], raw_reason: str) -> str:
    kind = str(info.get("kind") or "unknown")
    if kind == "quota":
        wait = info.get("retry_after")
        if isinstance(wait, (int, float)) and wait > 0:
            return f"quota exhausted, resets in {_format_short_wait(wait)}"
        return "quota exhausted"
    if kind == "timeout":
        return "timeout"
    if kind == "network":
        return "network error"
    if kind in {"http_4xx", "http_5xx"}:
        match = _HTTP_STATUS_MSG_RE.search(str(info.get("message") or raw_reason))
        status_label = f"HTTP {match.group(1)}" if match else "http error"
        if kind == "http_4xx" and info.get("skipped"):
            wait = info.get("retry_after")
            if isinstance(wait, (int, float)) and wait > 0:
                return f"{status_label}, cooling down {_format_short_wait(wait)}"
            return f"{status_label}, cooling down"
        return status_label
    return "failed"


def _write_unavailable_summary(
    output: Output,
    errors: dict[str, str],
    source_status: dict[str, dict[str, Any]],
) -> None:
    if not errors:
        return
    parts = [
        f"{name} ({_format_unavailable_reason(source_status.get(name) or {}, reason)})"
        for name, reason in errors.items()
    ]
    noun = "source" if len(parts) == 1 else "sources"
    output.write(f"{len(parts)} {noun} unavailable: {', '.join(parts)}")


def _render_search(payload: dict, output: Output) -> None:
    papers = payload.get("papers", [])
    fields = tuple(payload.get("_fields") or ())
    errors = payload.get("errors") or {}
    source_status = payload.get("source_status") or (
        status_map_from_errors(errors) if errors else {}
    )
    output.write(f"{payload.get('count', 0)} papers for {payload.get('query', '')!r}")
    if payload.get("per_source"):
        counts = ", ".join(
            f"{name}:{STATUS_TAGS.get(str((source_status.get(name) or {}).get('kind') or 'unknown'), 'ERR')}"
            if name in errors
            else f"{name}:{count}"
            for name, count in payload["per_source"].items()
        )
        suffix = f"  ({len(errors)} failed)" if errors else ""
        output.write(f"  {counts}{suffix}")
    for warning in payload.get("warnings", []):
        output.warn(warning)
    if not papers:
        _write_unavailable_summary(output, errors, source_status)
        return
    output.write()

    if fields:
        # A projection decides the columns, so the default layout is skipped.
        rows = [[_cell(paper.get(name)) for name in fields] for paper in papers]
        output.table(rows, headers=[name.upper() for name in fields])
        _write_unavailable_summary(output, errors, source_status)
        return

    show_citations = bool(payload.get("_show_citations"))
    rows = []
    for index, paper in enumerate(papers, start=1):
        year = str(paper.get("published_date") or "")[:4]
        row = [
            str(index),
            paper.get("source", "")[:10],
            year,
        ]
        if show_citations:
            row.append(str(paper.get("citations") or 0))
        row.extend(
            [
                _short_authors(paper.get("authors") or []),
                paper.get("title", ""),
            ]
        )
        rows.append(row)
    headers = (
        ["#", "source", "year", "cited", "authors", "title"]
        if show_citations
        else ["#", "source", "year", "authors", "title"]
    )
    output.table(rows, headers=headers)
    _write_unavailable_summary(output, errors, source_status)


def _render_search_batch(payload: dict, output: Output) -> None:
    stats = payload.get("stats", {})
    source_errors = int(stats.get("source_errors") or 0)
    summary = (
        f"{stats.get('total', 0)} queries: {stats.get('ok', 0)} ok, "
        f"{stats.get('partial', 0)} partial, "
        f"{stats.get('cached', 0)} cached, {stats.get('error', 0)} failed"
    )
    if source_errors:
        noun = "source error" if source_errors == 1 else "source errors"
        summary += f", {source_errors} {noun}"
    output.write(summary)
    for query in payload.get("queries", []):
        errors = query.get("errors") or {}
        if query.get("status") in {"error", "partial"} or errors:
            detail = (
                "; ".join(f"{name}: {reason}" for name, reason in errors.items())
                if errors
                else (query.get("error") or "failed")
            )
            output.warn(f"{query.get('id')}: {detail}")
    output.write(f"saved to {payload.get('output', '')}")


def _render_sources(payload: dict, output: Output) -> None:
    rows = [
        [entry["name"], entry["host"], "yes" if entry["key_optional"] else "no"]
        for entry in payload.get("sources", [])
    ]
    output.table(rows, headers=["source", "host", "key optional"])


def _render_fetch(payload: dict, output: Output) -> None:
    artifacts = payload.get("artifacts", {})
    output.write(f"{payload.get('identifier', '')}   store: {payload.get('store', '')}")
    if artifacts:
        # The path is the point of 'fetch' for a caller that means to open the
        # file itself. Printing only the digest forced every reader to re-run
        # the command with --json to learn where the bytes actually are.
        rows = [
            [
                kind,
                _human_size(info["size"]),
                info.get("format", "-"),
                info["digest"][:12],
                info.get("path", "-"),
            ]
            for kind, info in artifacts.items()
        ]
        output.table(rows, headers=["kind", "size", "format", "digest", "path"])
    for kind, note in payload.get("notes", {}).items():
        output.write(f"  {kind}: {note}")
    if not artifacts:
        output.write("  nothing fetched")


def _render_tex(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return

    artifact = payload.get("artifact", {})
    chunk = payload.get("chunk", {})
    output.write(
        f"{payload.get('identifier', '')}  entry={payload.get('entry', '')}  "
        f"({payload.get('chars', 0)} chars, {artifact.get('format', '?')})"
    )
    _tex_header(payload, output)
    for warning in payload.get("warnings", []):
        output.warn(warning)
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(
            f"-- {chunk.get('end')}/{chunk.get('total')} chars; "
            f"continue with --offset {chunk.get('end')}"
        )


def _render_tex_files(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return

    artifact = payload.get("artifact", {})
    output.write(
        f"{payload.get('identifier', '')}  entry={payload.get('entry', '')}  "
        f"({payload.get('chars', 0)} chars, {artifact.get('format', '?')})"
    )
    _tex_header(payload, output)

    output.heading(f"files ({len(payload.get('files', []))})")
    for name in payload.get("files", []):
        marker = " *" if name in payload.get("included", []) else "  "
        output.write(f" {marker} {name}")

    figures = payload.get("figures", [])
    if figures:
        by_kind: dict[str, int] = {}
        for figure in figures:
            by_kind[figure.get("kind") or "unresolved"] = by_kind.get(figure.get("kind") or "unresolved", 0) + 1
        summary = ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items()))
        output.heading(f"figures ({len(figures)}: {summary})")
        rows = [
            [
                str(idx),
                figure.get("label") or "-",
                figure.get("path") or figure.get("ref"),
                figure.get("kind") or "MISSING",
            ]
            for idx, figure in enumerate(figures, start=1)
        ]
        output.table(rows, headers=["#", "label", "file", "kind"])
        if by_kind.get("vector"):
            ident = payload.get("identifier") or "<id>"
            output.write()
            output.write(
                "  vector figures hold drawing instructions, not text: render them "
                f"to see them (paperx tex {ident} --render N)"
            )
    for warning in payload.get("warnings", []):
        output.warn(warning)


def _render_tex_render(payload: dict, output: Output) -> None:
    for warning in payload.get("warnings", []):
        output.warn(warning)
    figure = payload.get("figure") or {}
    if payload.get("error"):
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        if figure:
            output.write(f"  figure: {figure.get('label') or figure.get('ref')}  {figure.get('path')}")
        return
    rendered = payload.get("rendered", {})
    output.write(f"{payload.get('identifier', '')}  figure {figure.get('label') or figure.get('ref')}")
    output.write(f"  source: {figure.get('path')}  [{figure.get('kind')}]")
    if figure.get("caption"):
        output.write(f"  caption: {figure['caption']}")
    if rendered.get("copied"):
        output.write(f"  copied: {rendered.get('path')}")
    elif rendered.get("converted_from"):
        output.write(
            f"  converted ({rendered['converted_from']}): {rendered.get('path')}  "
            f"{rendered.get('width')}x{rendered.get('height')}px"
        )
    else:
        output.write(
            f"  rendered: {rendered.get('path')}  "
            f"{rendered.get('width')}x{rendered.get('height')}px @{rendered.get('dpi')}dpi"
        )


def _render_html(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(
        f"{payload.get('identifier', '')}  {payload.get('title', '')}"
    )
    tables = payload.get("tables", [])
    figures = payload.get("figures", [])
    extractable = [t for t in tables if t.get("extractable")]
    imageonly = [t for t in tables if not t.get("extractable")]
    latex_errors = payload.get("latex_errors", 0)
    output.write(
        f"  {payload.get('chars', 0)} chars | "
        f"tables: {len(extractable)} extractable"
        + (f", {len(imageonly)} as image" if imageonly else "")
        + f" | figures: {len(figures)} | math: {payload.get('math', 0)}"
        + (f" | latex errors: {latex_errors}" if latex_errors else "")
    )
    for warning in payload.get("warnings", []):
        output.warn(warning)
    chunk = payload.get("chunk", {})
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(
            f"-- {chunk.get('end')}/{chunk.get('total')} chars; "
            f"continue with --offset {chunk.get('end')}"
        )


def _render_html_table(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        for line in payload.get("available", []):
            output.write(f"  {line}")
        return
    table = payload.get("table", {})
    output.write(f"{payload.get('identifier', '')}  table {table.get('id') or '?'}")
    if table.get("caption"):
        output.write(f"  {table['caption']}")
    output.write(f"  {table.get('rows', 0)} rows x {table.get('columns', 0)} columns")
    output.write()
    if table.get("extractable"):
        output.write(table.get("markdown", ""))
    else:
        output.write("*[table published as an image; no extractable cells]*")
        for url in table.get("urls", []):
            output.write(f"![]({url})")
        if table.get("markdown"):
            output.write()
            output.write(table["markdown"])


def _render_html_files(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(f"{payload.get('identifier', '')}  {payload.get('title', '')}")
    tables = payload.get("tables", [])
    output.heading(f"tables ({len(tables)})")
    if tables:
        rows = [
            [
                t.get("id") or "-",
                f"{t.get('rows', 0)}x{t.get('columns', 0)}" if t.get("extractable") else "image",
                (t.get("caption") or "")[:70],
            ]
            for t in tables
        ]
        output.table(rows, headers=["id", "size", "caption"])
    figures = payload.get("figures", [])
    output.heading(f"figures ({len(figures)})")
    if figures:
        rows = []
        for f in figures:
            fid = f.get("id") or "-"
            kind = f.get("kind") or "-"
            urls = f.get("urls") or ([f["url"]] if f.get("url") else [])
            if urls:
                rows.append([fid, kind, urls[0]])
                for extra_url in urls[1:]:
                    rows.append(["", "", extra_url])
            elif kind == "inline-svg":
                count = f.get("inline_svg") or 1
                rows.append([fid, kind, f"({count} inline <svg> diagram(s); see PDF or --raw)"])
            elif kind == "missing":
                rows.append([fid, kind, "(missing image in HTML rendering)"])
            else:
                rows.append([fid, kind, ""])
        output.table(rows, headers=["id", "kind", "url"], truncate_last=False)
    for warning in payload.get("warnings", []):
        output.warn(warning)


def _render_html_raw(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return
    chunk = payload.get("chunk", {})
    output.write(f"{payload.get('identifier', '')}  raw HTML")
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(f"-- continue with --offset {chunk.get('end')}")

def _render_tex_extract(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(payload.get("identifier", ""))
    output.write(f"extracted to {payload.get('extracted_to', '')}")
    output.table([[name] for name in payload.get("files", [])], headers=["file"])


def _tex_header(payload: dict, output: Output) -> None:
    artifact = payload.get("artifact", {})
    if not artifact:
        return
    output.write(f"  source: {artifact.get('path', '')}")
    included = payload.get("included", [])
    if len(included) > 1:
        output.write(f"  spliced from: {', '.join(included)}")


def _render_cite(payload: dict, output: Output) -> None:
    fmt = payload.get("format", "bibtex")
    emitted = 0
    for entry in payload.get("entries", []):
        if "error" in entry:
            output.error(f"{entry.get('identifier')}: {entry['error']}")
            continue
        if emitted > 0:
            output.write()
        output.write(entry.get(fmt, ""))
        emitted += 1


def _render_graph(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return

    # The header is a sentence whose subject is the identifier, so the arrow
    # never has to be inferred: "X cites:" lists references, "X is cited by:"
    # lists citations. The old "references of X" wording was a bare noun
    # phrase that read equally well in either direction.
    direction = payload.get("direction", "")
    identifier = payload.get("identifier", "")
    if direction == "cited-by":
        output.write(f"{identifier} is cited by")
    else:
        output.write(f"{identifier} cites")
    if payload.get("note"):
        output.write(f"  ({payload['note']})")
    output.write()

    papers = payload.get("papers", [])
    if not papers:
        output.write("  no related works found")
        return

    rows = []
    for index, paper in enumerate(papers, start=1):
        year = str(paper.get("published_date") or "")[:4]
        rows.append(
            [
                str(index),
                str(paper.get("citations") or 0),
                year,
                paper.get("title", ""),
            ]
        )
    output.table(rows, headers=["#", "cited", "year", "title"])

    shown = payload.get("count", 0)
    total = payload.get("total_available", 0)
    output.write()
    output.write(f"{shown} shown of {total} available")
    if payload.get("truncated"):
        output.write(f"  stopped early: {payload.get('stop_reason')} "
                     f"(raise --max-requests or --limit for more)")


def _render_watch_list(payload: dict, output: Output) -> None:
    watches = payload.get("watches", [])
    if not watches:
        output.write("no saved topics")
        return
    rows = [
        [watch["topic"], ",".join(watch.get("sources") or []) or "all",
         watch.get("last_checked") or "never"]
        for watch in watches
    ]
    output.table(rows, headers=["topic", "sources", "last checked"])


def _render_watch_add(payload: dict, output: Output) -> None:
    watch = payload.get("watch", {})
    output.write(f"watching {watch.get('topic')!r}")
    if watch.get("sources"):
        output.write(f"  sources: {', '.join(watch['sources'])}")


def _render_watch_check(payload: dict, output: Output) -> None:
    results = payload.get("results", [])
    if not results:
        output.write("no saved topics to check")
        return
    for result in results:
        output.write(f"{result['topic']}: {result['new']} new of {result['total']}")
        for name, reason in (result.get("errors") or {}).items():
            output.warn(f"{name}: {reason}")
        for paper in result.get("papers", []):
            output.write(f"  - {paper.get('title', '')}")


def _render_store_stats(payload: dict, output: Output) -> None:
    output.kv(
        [
            ("root", payload.get("root")),
            ("objects", payload.get("objects")),
            ("size", payload.get("human")),
        ]
    )
    for kind, count in sorted((payload.get("by_kind") or {}).items()):
        output.write(f"  {kind}: {count}")


def _render_store_gc(payload: dict, output: Output) -> None:
    if payload.get("dry_run"):
        output.write("dry run (pass --yes to delete)")
    output.kv(
        [
            ("referenced objects", payload.get("referenced")),
            ("orphans", payload.get("orphans")),
            ("removed", payload.get("removed")),
            ("reclaimable", payload.get("human")),
        ]
    )


def _render_config_list(payload: dict, output: Output) -> None:
    output.write(payload.get("path", ""))
    values = payload.get("values") or {}
    if not values:
        output.write()
        output.write("no values configured")
    else:
        output.write()
        output.kv(sorted(values.items()))
    output.write()
    output.write("known keys:")
    for key, description in sorted((payload.get("known") or {}).items()):
        output.write(f"  {key:20} {description}")


def _render_config_get(payload: dict, output: Output) -> None:
    if payload.get("value") is None:
        output.write(f"{payload.get('key')} is not set")
        return
    output.write(str(payload["value"]))


def _render_config_set(payload: dict, output: Output) -> None:
    output.write(f"{payload.get('key')} = {payload.get('value')}")
    output.write(f"  saved to {payload.get('path')}")


def _render_config_unset(payload: dict, output: Output) -> None:
    if payload.get("removed"):
        output.write(f"removed {payload.get('key')}")
    else:
        output.write(f"{payload.get('key')} was not set")


def _render_config_path(payload: dict, output: Output) -> None:
    output.write(payload.get("path", ""))


def _render_default(payload: Any, output: Output) -> None:
    if isinstance(payload, dict):
        if "error" in payload:
            output.error(payload["error"])
            return
        output.kv((key, value) for key, value in payload.items() if not isinstance(value, (list, dict)))
    elif payload is not None:
        output.write(str(payload))


_RENDERERS = {
    "search": _render_search,
    "search-batch": _render_search_batch,
    "sources": _render_sources,
    "fetch": _render_fetch,
    "tex": _render_tex,
    "tex-files": _render_tex_files,
    "tex-extract": _render_tex_extract,
    "tex-render": _render_tex_render,
    "html": _render_html,
    "html-table": _render_html_table,
    "html-files": _render_html_files,
    "html-raw": _render_html_raw,
    "cite": _render_cite,
    "graph": _render_graph,
    "watch-list": _render_watch_list,
    "watch-add": _render_watch_add,
    "watch-check": _render_watch_check,
    "store-stats": _render_store_stats,
    "store-gc": _render_store_gc,
    "config-list": _render_config_list,
    "config-get": _render_config_get,
    "config-set": _render_config_set,
    "config-unset": _render_config_unset,
    "config-path": _render_config_path,
}


def _cell(value: Any) -> str:
    """Flatten one projected field for a table cell."""
    if value is None or value == "":
        return "-"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) if value else "-"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items()) or "-"
    return str(value)


def _short_authors(authors: list[str]) -> str:
    if not authors:
        return "-"
    if len(authors) == 1:
        return authors[0].split()[-1][:12]
    return authors[0].split()[-1][:12] + " et al."


def _human_size(size: int) -> str:
    value = float(size or 0)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"
