"""The argparse command tree and option type validators."""

from __future__ import annotations

import argparse
import math

from .. import __version__
from . import commands
from .search_options import add_shared_search_arguments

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
    _add_resolve(subparsers, parent)
    _add_graph(subparsers, parent)
    _add_watch(subparsers, parent)
    _add_store(subparsers, parent)
    _add_config(subparsers, parent)

    return parser


def _common_parent() -> argparse.ArgumentParser:
    """Flags accepted both before and after the subcommand."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        default=argparse.SUPPRESS,
        help="emit machine-readable JSON instead of tables",
    )
    return parent


def _add_search(subparsers, parent) -> None:
    parser = subparsers.add_parser("search", help="search academic sources", parents=[parent])
    parser.add_argument("query", help="search query")
    add_shared_search_arguments(
        parser,
        positive_int=_positive_int,
        non_negative_int=_non_negative_int,
        positive_float=_positive_float,
        is_batch=False,
    )
    parser.add_argument(
        "--year",
        help="restrict by publication year or range (YYYY, YYYY-YYYY, YYYY-, -YYYY)",
    )
    parser.add_argument(
        "--filter",
        default=None,
        help="native upstream filter for a single source only (openalex, crossref)",
    )
    parser.add_argument(
        "--fields",
        metavar="LIST",
        default=argparse.SUPPRESS,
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
    add_shared_search_arguments(
        parser,
        positive_int=_positive_int,
        non_negative_int=_non_negative_int,
        positive_float=_positive_float,
        is_batch=True,
    )
    parser.add_argument(
        "--fresh", action="store_true", help="ignore successful cached queries"
    )
    parser.add_argument(
        "--trust-empty",
        action="store_true",
        help="reuse cached zero-result entries on resume instead of re-querying",
    )
    parser.set_defaults(handler=commands.cmd_search_batch)


def _add_sources(subparsers, parent) -> None:
    parser = subparsers.add_parser("sources", help="list available sources", parents=[parent])
    parser.set_defaults(handler=commands.cmd_sources)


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


def _add_tex(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "tex",
        help="show a paper's complete LaTeX source",
        parents=[parent],
    )
    parser.add_argument("identifier", help="arXiv id (LaTeX source exists only for arXiv)")
    parser.add_argument("--files", action="store_true", help="list files, figure groups and render indices")
    parser.add_argument("--entry", metavar="FILE", help="force the entry .tex file")
    parser.add_argument("--extract", metavar="DIR", help="unpack the package into DIR and stop")
    parser.add_argument(
        "--keep-comments",
        action="store_true",
        dest="keep_comments",
        help="do not strip percent comments",
    )
    parser.add_argument("--offset", type=_non_negative_int, default=0, help="start character for text mode")
    parser.add_argument(
        "--max-chars",
        type=_positive_int,
        default=12000,
        dest="max_chars",
        help="maximum characters to emit",
    )
    parser.add_argument(
        "--render",
        type=int,
        metavar="N",
        help="export image #N from --files (1-based, may differ from PDF figure numbers)",
    )
    parser.add_argument("--output", metavar="FILE", help="where to write the rendered figure")
    parser.add_argument("--page", type=_positive_int, default=1, help="page inside a multi-page figure file")
    parser.add_argument("--dpi", type=_positive_int, default=150, help="raster resolution for --render")
    parser.set_defaults(handler=commands.cmd_tex)


def _add_html(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "html",
        help="show a paper's arXiv HTML rendering (Markdown projection)",
        parents=[parent],
    )
    parser.add_argument("identifier", help="arXiv id (HTML rendering exists only for arXiv)")
    parser.add_argument(
        "--raw",
        action="store_true",
        help="emit the stored HTML untouched instead of a projection",
    )
    parser.add_argument(
        "--files",
        action="store_true",
        help="list tables and figures, no body text",
    )
    parser.add_argument(
        "--table",
        metavar="N",
        help="select by 1-based position (numeric input), id, or caption text",
    )
    parser.add_argument("--offset", type=_non_negative_int, default=0, help="start character")
    parser.add_argument(
        "--max-chars",
        type=_positive_int,
        default=12000,
        dest="max_chars",
        help="maximum characters to emit",
    )
    parser.set_defaults(handler=commands.cmd_html)


def _add_resolve(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "resolve",
        help="resolve authoritative IDs and Zotero metadata",
        parents=[parent],
    )
    parser.add_argument(
        "identifiers",
        nargs="+",
        help=(
            "one or more identifiers (arXiv id, DOI, OpenAlex W-id, OpenReview id/URL, "
            "Zenodo id/URL, CORE id/URL, PMID or PMCID)"
        ),
    )
    parser.add_argument(
        "--preprint",
        action="store_true",
        help="keep preprint metadata instead of upgrading to the published version",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="ignore cached metadata and query sources again",
    )
    parser.set_defaults(handler=commands.cmd_resolve)


def _add_graph(subparsers, parent) -> None:
    parser = subparsers.add_parser(
        "graph", help="one hop of the citation graph", parents=[parent]
    )
    parser.add_argument("identifier", help="DOI, arXiv id, or OpenAlex work ID")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--references",
        action="store_true",
        dest="references_mode",
        help="works this paper cites (default)",
    )
    group.add_argument(
        "--cited-by",
        action="store_true",
        dest="cited_by",
        help="works that cite this paper",
    )
    parser.add_argument("-n", "--limit", type=_positive_int, default=10, help="results to return")
    parser.add_argument(
        "--filter", default="", help="extra OpenAlex filter, e.g. 'from_publication_date:2024-01-01'"
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=8,
        dest="max_requests",
        help="request budget for the lookup (2-8)",
    )
    parser.add_argument("--timeout", type=_positive_float, default=30.0, help="total budget in seconds")
    parser.set_defaults(handler=commands.cmd_graph, cited_by=False, references_mode=False)


def _add_watch(subparsers, parent) -> None:
    parser = subparsers.add_parser("watch", help="save a topic and check it later", parents=[parent])
    actions = parser.add_subparsers(dest="action", metavar="<action>", required=True)

    add = actions.add_parser("add", help="save a topic", parents=[parent])
    add.add_argument("topic", help="search query to follow")
    add.add_argument("-s", "--sources", default="", help="comma-separated sources")

    actions.add_parser("list", help="show saved topics", parents=[parent])

    remove = actions.add_parser("remove", help="delete a saved topic", parents=[parent])
    remove.add_argument("topic")

    check = actions.add_parser("check", help="search saved topics for new papers", parents=[parent])
    check.add_argument("topic", nargs="?", help="only this topic")
    check.add_argument("-n", "--limit", type=_positive_int, default=5, help="results per topic")
    check.add_argument("--timeout", type=_positive_float, default=35.0)
    check.add_argument(
        "--fail-on-source-error",
        action="store_true",
        help="exit 3 if any checked source failed",
    )

    parser.set_defaults(handler=commands.cmd_watch)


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
    actions = parser.add_subparsers(dest="action", metavar="<action>", required=True)
    actions.add_parser("stats", help="show size and counts", parents=[parent])
    gc = actions.add_parser("gc", help="delete objects no index entry references", parents=[parent])
    gc.add_argument("-y", "--yes", action="store_true", help="actually delete (default: dry run)")
    parser.set_defaults(handler=commands.cmd_store)


__all__ = ["PROG", "build_parser"]
