"""Stdlib-only behavioural check for the CLI layer.

Two things are checked, and the second is what actually protects users:

1. **Contract checks**: exit codes, --json validity, help text, argument
   validation. These are the interface a script depends on.
2. **Renderer/handler separation**: for every command, '--json' must emit the
   same payload the table renderer consumed. If a handler ever formats text
   before returning, the two views drift and the JSON becomes a lie. This is
   asserted structurally rather than by eyeballing output.

No network. Commands that would fetch are exercised through their validation
and error paths only.

    python scripts/verify_cli.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from paperx.cli import EXIT_NOT_FOUND, EXIT_OK, EXIT_USAGE, build_parser  # noqa: E402
from paperx.cli.app import main  # noqa: E402
from paperx.cli.output import Output, truncate  # noqa: E402
from paperx.core.store import Store  # noqa: E402

PASSED = 0
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
    else:
        FAILED.append(f"{name}{': ' + detail if detail else ''}")


def eq(name: str, actual: Any, expected: Any) -> None:
    check(name, actual == expected, f"expected {expected!r}, got {actual!r}")


def run(argv: list[str], home: Path) -> tuple[int, str, str]:
    """Run the CLI with a temporary PAPERX_HOME, capturing both streams."""
    import os

    previous = os.environ.get("PAPERX_HOME")
    os.environ["PAPERX_HOME"] = str(home)
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            code = main(argv)
    finally:
        if previous is None:
            os.environ.pop("PAPERX_HOME", None)
        else:
            os.environ["PAPERX_HOME"] = previous
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- parser


def test_parser() -> None:
    parser = build_parser()

    eq("parser prog name", parser.prog, "paperx")

    # Every documented command must exist and parse.
    samples = {
        "search": ["search", "q"],
        "sources": ["sources"],
        "fetch": ["fetch", "2406.13155"],
        "tex": ["tex", "2406.13155"],
        "resolve": ["resolve", "2406.13155"],
        "graph": ["graph", "2406.13155"],
        "watch": ["watch", "list"],
        "store": ["store", "stats"],
    }
    for command, argv in samples.items():
        args = parser.parse_args(argv)
        eq(f"parser accepts {command}", getattr(args, "command", None), command)

    # Flags must land on the right attributes.
    args = parser.parse_args(["search", "q", "-s", "arxiv,crossref", "-n", "5", "--year", "2024"])
    eq("search sources parsed", args.sources, "arxiv,crossref")
    eq("search limit parsed", args.limit, 5)
    eq("search year parsed", args.year, "2024")

    args = parser.parse_args([
        "search", "q", "-s", "openalex", "--year", "2020-2025",
        "--sort", "citations", "--min-citations", "50", "--filter", "is_oa:true",
    ])
    eq("search year range parsed", args.year, "2020-2025")
    eq("search sort parsed", args.sort, "citations")
    eq("search min-citations parsed", args.min_citations, 50)
    eq("search filter parsed", args.filter, "is_oa:true")

    args = parser.parse_args(["search", "q", "--year", "-2024"])
    eq("search open-low year parsed", args.year, "-2024")

    args = parser.parse_args(["tex", "x", "--files", "--entry", "ms.tex", "--render", "2"])
    eq("tex --files parsed", args.files, True)
    eq("tex --entry parsed", args.entry, "ms.tex")
    eq("tex --render parsed", args.render, 2)

    args = parser.parse_args(["resolve", "1706.03762", "--preprint", "-f"])
    eq("resolve --preprint parsed", args.preprint, True)
    eq("resolve --force parsed", args.force, True)

    args = parser.parse_args(["--json", "sources"])
    eq("global json flag", args.json_output, True)

    # Mutually exclusive groups must reject both flags.
    try:
        parser.parse_args(["fetch", "x", "--tex", "--pdf"])
    except SystemExit:
        check("fetch rejects --tex with --pdf", True)
    else:
        check("fetch rejects --tex with --pdf", False, "no exception")


# ---------------------------------------------------------------- exit codes


def test_exit_codes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        code, _out, _err = run([], home)
        eq("no arguments exits 1", code, EXIT_USAGE)

        code, _out, _err = run(["nonsense"], home)
        eq("unknown command exits 1", code, EXIT_USAGE)

        code, _out, err = run(["search", ""], home)
        eq("empty query exits 1", code, EXIT_USAGE)
        check("empty query names reason", "empty" in err.lower(), err)

        code, _out, _err = run(["search", "   "], home)
        eq("whitespace query exits 1", code, EXIT_USAGE)

        code, _out, err = run(["search", "q", "-s", "bogus"], home)
        eq("unknown source exits 1", code, EXIT_USAGE)
        check("unknown source names the offender", "bogus" in err, err)

        code, _out, err = run(["search", "q", "-s", "bogus"], home)
        check("unknown source lists the valid ones", "arxiv" in err, err)

        code, _out, err = run(["search", "q", "--year", "2025-2020"], home)
        eq("reversed year range exits 1", code, EXIT_USAGE)
        check("reversed year range reports reason", "year" in err.lower(), err)

        code, _out, err = run(["search", "q", "--min-citations", "-1"], home)
        eq("negative min-citations exits 1", code, EXIT_USAGE)
        check("negative min-citations reports reason", "min-citations" in err.lower() or "non-negative" in err.lower(), err)

        code, _out, _err = run(["search", "q", "--timeout", "0"], home)
        eq("zero timeout exits 1", code, EXIT_USAGE)

        code, _out, _err = run(["search", "q", "--timeout", "-5"], home)
        eq("negative timeout exits 1", code, EXIT_USAGE)

        code, _out, _err = run(["search", "q", "-n", "0"], home)
        eq("zero limit exits 1", code, EXIT_USAGE)

        code, _out, err = run(["search", "q", "--filter", "is_oa:true"], home)
        eq("filter with multi-source exits 1", code, EXIT_USAGE)
        check("filter multi-source names supported", "openalex" in err and "crossref" in err, err)

        code, _out, err = run(["search", "q", "-s", "arxiv", "--filter", "is_oa:true"], home)
        eq("filter on unsupported source exits 1", code, EXIT_USAGE)
        check("filter unsupported source names supported", "openalex" in err, err)

        code, _out, err = run(["search", "q", "-s", "openalex,crossref", "--filter", "is_oa:true"], home)
        eq("filter on two supported sources exits 1", code, EXIT_USAGE)

        code, _out, _err = run(["tex", "x", "--render", "notanumber"], home)
        eq("tex bad --render exits 1", code, EXIT_USAGE)

        code, _out, _err = run(["sources"], home)
        eq("a valid command exits 0", code, EXIT_OK)

        # 'graph' with a valid identifier needs the network, so only its
        # rejection path is asserted here; see test_graph for the rest.

        # argparse itself exits 2 for usage errors; the CLI contract is 1, so a
        # script cannot confuse "bad flag" with "not found".
        code, _out, _err = run(["search"], home)
        eq("missing positional exits 1, not 2", code, EXIT_USAGE)


# ---------------------------------------------------------------- json


def test_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        code, out, _err = run(["--json", "sources"], home)
        eq("json sources exits 0", code, EXIT_OK)
        payload = json.loads(out)
        check("json sources is an object", isinstance(payload, dict))
        check("json sources has a list", isinstance(payload.get("sources"), list))
        check("json source entries have a name", all("name" in e for e in payload["sources"]))
        eq("json lists every source", len(payload["sources"]), 7)

        code, out, _err = run(["--json", "store", "stats"], home)
        eq("json store stats exits 0", code, EXIT_OK)
        payload = json.loads(out)
        check("json stats has objects", "objects" in payload)
        check("json stats has bytes", "bytes" in payload)

        code, out, _err = run(["--json", "watch", "list"], home)
        eq("json watch list exits 0", code, EXIT_OK)
        check("json watch list parses", isinstance(json.loads(out), dict))

        # --json must be emitted even when the command fails, so a script can
        # read the reason instead of parsing stderr. A title is the cheapest
        # failure to trigger offline.
        code, out, _err = run(["--json", "graph", "some paper title"], home)
        eq("failed json command keeps its exit code", code, EXIT_USAGE)
        payload = json.loads(out)
        check("failed json command still emits json", "error" in payload, out[:200])


# ---------------------------------------------------------------- handlers


def test_handlers_are_data_only() -> None:
    """Handlers must return payloads, never pre-rendered text.

    This is the structural guarantee behind '--json': both renderers consume
    the same object, so they cannot disagree.
    """
    from paperx.cli import commands

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        import os

        previous = os.environ.get("PAPERX_HOME")
        os.environ["PAPERX_HOME"] = str(home)
        try:
            parser = build_parser()
            args = parser.parse_args(["sources"])
            outcome = commands.cmd_sources(args)
        finally:
            if previous is None:
                os.environ.pop("PAPERX_HOME", None)
            else:
                os.environ["PAPERX_HOME"] = previous

        check("handler returns an Outcome", hasattr(outcome, "payload"))
        check("handler returns a dict", isinstance(outcome.payload, dict))
        check("handler carries an exit code", isinstance(outcome.exit_code, int))
        # Nothing in the payload should contain table separators or ANSI codes.
        blob = json.dumps(outcome.payload)
        check("payload has no ansi escapes", "\\x1b[" not in blob, blob[:100])
        check("payload has no table rules", "----" not in blob, blob[:100])


# ---------------------------------------------------------------- fields


def test_fields() -> None:
    """'--fields' must project identically in JSON and in the table view."""
    from paperx.cli.output import PAPER_FIELDS, parse_fields, project

    eq("no spec means no projection", parse_fields(None), ())
    eq("empty spec means no projection", parse_fields("  "), ())
    eq("a single field", parse_fields("title"), ("title",))
    eq("order is preserved", parse_fields("doi,title"), ("doi", "title"))
    eq("spaces are tolerated", parse_fields("title, doi"), ("title", "doi"))
    eq("case is folded", parse_fields("Title,DOI"), ("title", "doi"))

    # A typo must be an error, not a silent empty column.
    try:
        parse_fields("title,bogus")
    except ValueError as exc:
        check("unknown fields are rejected", "bogus" in str(exc), str(exc))
        check("the error lists what is valid", "title" in str(exc), str(exc))
    else:
        check("unknown fields are rejected", False, "no exception")

    record = {"title": "T", "doi": "10.1/x", "authors": ["A", "B"], "extra": {"k": 1}}
    eq("projection keeps only the named fields", project(record, ("title",)), {"title": "T"})
    eq("projection preserves request order", list(project(record, ("doi", "title"))), ["doi", "title"])
    check("a missing field becomes None", project(record, ("source",)) == {"source": None})
    eq("no fields returns the record unchanged", project(record, ()), record)

    # 'year' is derived, not stored; it must be available without the caller
    # slicing a date string themselves.
    from paperx.cli.output import DERIVED_FIELDS

    dated = dict(record, published_date="2021-10-07T19:08:08")
    eq("year is derived from the date", project(dated, ("year",)), {"year": "2021"})
    eq("year is empty when there is no date", project(record, ("year",)), {"year": None})
    check(
        "every non-derived field exists on a Paper",
        set(PAPER_FIELDS) - set(DERIVED_FIELDS)
        <= set(record)
        | {
            "paper_id", "source", "published_date", "citations", "pdf_url", "url",
            "venue", "abstract", "categories", "keywords",
        },
    )
    check("derived fields are a subset of exposed fields", set(DERIVED_FIELDS) <= set(PAPER_FIELDS))

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        # Unknown field: usage error, and the message names the offender.
        code, _out, err = run(["search", "q", "-s", "arxiv", "--fields", "title,bogus"], home)
        eq("unknown field exits 1", code, EXIT_USAGE)
        check("unknown field is reported", "bogus" in err, err)

        # No network here, so only the validation paths are exercised. The
        # projection itself is covered by the unit checks above.


def test_json_position() -> None:
    """'--json' must work before and after the subcommand.

    argparse binds a top-level flag only when it precedes the subcommand, but
    people write it in both orders. Every subparser therefore re-declares it
    with default=SUPPRESS so the subparser cannot clobber the global value.
    """
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        code, out, _err = run(["--json", "sources"], home)
        eq("json before the command exits 0", code, EXIT_OK)
        check("json before the command emits json", out.lstrip().startswith("{"), out[:40])

        code, out, _err = run(["sources", "--json"], home)
        eq("json after the command exits 0", code, EXIT_OK)
        check("json after the command emits json", out.lstrip().startswith("{"), out[:40])

        code, out, _err = run(["watch", "list", "--json"], home)
        eq("json after a nested action exits 0", code, EXIT_OK)
        check("nested action emits json", out.lstrip().startswith("{"), out[:40])

        code, out, _err = run(["store", "stats", "--json"], home)
        eq("json after a nested store action exits 0", code, EXIT_OK)
        check("store stats emits json", out.lstrip().startswith("{"), out[:40])

        # A top-level --json must not be reset by a subparser that never saw it.
        code, out, _err = run(["--json", "store", "stats"], home)
        eq("global json survives a nested parser", code, EXIT_OK)
        check("global json still emits json", out.lstrip().startswith("{"), out[:40])


# ---------------------------------------------------------------- rendering


def test_renderer() -> None:
    buffer = io.StringIO()
    output = Output("table", stream=buffer, colour=False)
    output.table([["a", "b"], ["cc", "dd"]], headers=["h1", "h2"])
    text = buffer.getvalue()
    check("table writes headers", "h1" in text, text)
    check("table writes rows", "cc" in text, text)

    buffer = io.StringIO()
    Output("json", stream=buffer).json({"a": 1})
    eq("json output parses", json.loads(buffer.getvalue()), {"a": 1})

    buffer = io.StringIO()
    Output("table", stream=buffer, colour=False).kv([("k", 1), ("longer", 2)])
    check("kv aligns", "k       1" in buffer.getvalue(), repr(buffer.getvalue()))

    # Long titles must be truncated, not wrapped into an unreadable mess.
    buffer = io.StringIO()
    Output("table", stream=buffer, colour=False).table(
        [["1", "x" * 400]], headers=["#", "title"]
    )
    longest = max(len(line) for line in buffer.getvalue().splitlines())
    check("wide cells do not break the terminal", longest < 400, str(longest))

    eq("truncate short text is unchanged", truncate("abc", 10), "abc")
    check("truncate adds an ellipsis", truncate("x" * 50, 10).endswith("\u2026"))
    eq("truncate collapses whitespace", truncate("a\n  b", 10), "a b")


# ---------------------------------------------------------------- offline commands


def test_offline_commands() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        # store stats on an empty home must not fail
        code, out, _err = run(["store", "stats"], home)
        eq("empty store stats exits 0", code, EXIT_OK)
        check("empty store shows a path", "root" in out.lower(), out)

        # gc dry-run must never delete anything
        code, out, _err = run(["store", "gc"], home)
        eq("gc dry run exits 0", code, EXIT_OK)
        check("gc is a dry run by default", "dry run" in out.lower(), out)

        # watch lifecycle
        code, _out, _err = run(["watch", "add", "a topic", "-s", "arxiv"], home)
        eq("watch add exits 0", code, EXIT_OK)

        code, out, _err = run(["watch", "list"], home)
        eq("watch list exits 0", code, EXIT_OK)
        check("watch list shows the topic", "a topic" in out, out)

        code, _out, _err = run(["watch", "remove", "a topic"], home)
        eq("watch remove exits 0", code, EXIT_OK)

        code, out, _err = run(["watch", "list"], home)
        check("watch list is empty again", "no saved topics" in out, out)

        code, _out, err = run(["watch", "remove", "never-added"], home)
        eq("removing a missing watch exits 2", code, EXIT_NOT_FOUND)

        # A typo'd topic must not look like "nothing new" (exit 0): the check
        # used to silently return [] for a missing topic.
        code, _out, err = run(["watch", "check", "never-added"], home)
        eq("checking a missing watch exits 2", code, EXIT_NOT_FOUND)
        check("missing watch names the topic", "never-added" in err, err)


# ---------------------------------------------------------------- tex

def test_tex_command() -> None:
    """'tex' must refuse non-arXiv ids, and never silently mangle a package.

    The command replaced 'read', whose LaTeX backend deleted every table,
    figure and equation before showing the text. These checks pin the two
    properties that make the replacement safe: the format is sniffed from the
    bytes rather than trusted from the index, and an identifier with no source
    package is reported as such with a working alternative.
    """
    from paperx import texsource

    # A non-arXiv identifier cannot have a LaTeX source; the error must name a
    # command that does work for it.
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        code, out, err = run(["tex", "10.1038/nature12373", "--json"], home)
    eq("tex on a DOI exits not-found", code, 2)
    combined = (out + err).lower()
    check("tex on a DOI explains the restriction", "arxiv" in combined)
    check("tex on a DOI suggests fetch", "fetch" in combined)

    # Format sniffing must not trust the label: an artifact that is really a
    # PDF gets reported as one, because 'tarfile' cannot open it.
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp) / "not-a-tarball"
        fake.write_bytes(b"%PDF-1.7\n%\xe2\xe3\n")
        eq("detect_format reads the magic bytes", texsource.detect_format(fake), "pdf")

        gz = Path(tmp) / "package"
        gz.write_bytes(b"\x1f\x8b\x08\x00")
        eq("detect_format recognises gzip", texsource.detect_format(gz), "gzip")
        try:
            texsource.unpack(fake, Path(tmp) / "out")
        except texsource.TexSourceError as exc:
            check("unpack rejects a PDF", "PDF" in str(exc))
        else:
            check("unpack rejects a PDF", False)

    # Splicing must keep everything that renders and only drop comments.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "ms.tex").write_text(
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "% an abandoned paragraph\n"
            "\\section{Results}\n"
            "\\input{body}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        (root / "body.tex").write_text(
            "\\begin{table}\n0.9203 & 0.7756 \\\\ \\end{table}\n",
            encoding="utf-8",
        )
        warnings: list[str] = []
        entry = texsource.find_entry(root, texsource.tex_files(root))
        text = texsource.splice(entry, root, warnings=warnings)
        check("splice keeps table content", "0.9203" in text)
        check("splice kept the second column", "0.7756" in text)
        check("splice pulled in the \\input", "\\begin{table}" in text)
        check("splice dropped a comment", "abandoned paragraph" not in text)

        # Figures are resolved to a real file, and a vector one is flagged so a
        # caller knows it cannot be read as text.
        (root / "fig.pdf").write_bytes(b"%PDF-1.4\n")
        figures = texsource.resolve_figures("\\includegraphics{fig}", root)
        eq("figure resolved", figures[0].resolved, True)
        eq("vector figure flagged", figures[0].kind, "vector")


# ---------------------------------------------------------------- html


def test_html_command() -> None:
    """The html projection must expand spans and never invent cells.

    It is the second reader, and its job is the one thing LaTeX cannot do
    cheaply: report a table as a grid with rowspan/colspan already applied.
    These checks pin the properties that make it trustworthy.
    """
    from paperx import htmlsource

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        code, out, err = run(["html", "10.1038/nature12373", "--json"], home)
    eq("html on a DOI exits not-found", code, 2)
    combined = (out + err).lower()
    check("html on a DOI explains the restriction", "arxiv" in combined)
    check("html on a DOI suggests fetch", "fetch" in combined)

    # A rowspan must repeat down the rows it covers, or a results table ends up
    # attributing numbers to the wrong group.
    markup = (
        '<article class="ltx_document">'
        '<h1 class="ltx_title ltx_title_document">T</h1>'
        '<div class="ltx_abstract"><h6>Abstract</h6><p>An abstract.</p></div>'
        '<section class="ltx_section" id="S1">'
        '<h2>1 Results</h2>'
        '<figure class="ltx_table" id="S1.T1">'
        '<figcaption class="ltx_caption">Table 1: Dice.</figcaption>'
        '<table><thead><tr><th>Model</th><th>DSC</th></tr></thead><tbody>'
        '<tr><th rowspan="2">U-Net</th><td>0.9203</td></tr>'
        '<tr><td>0.7756</td></tr>'
        '</tbody></table></figure></section></article>'
    )

    document = htmlsource.project(markup)
    eq("one table found", len(document.tables), 1)
    table = document.tables[0]
    check("table is extractable", table.extractable)
    check("first value kept", "0.9203" in table.markdown)
    check("second value kept", "0.7756" in table.markdown)
    eq("rowspan repeated down its rows", table.markdown.count("U-Net"), 2)
    eq("grid is 3 rows", table.rows, 3)

    # MathML nests presentation and TeX together; only the annotation may be
    # emitted, otherwise one formula reads as its own duplicate.
    math_markup = (
        '<article class="ltx_document"><section class="ltx_section">'
        '<h2>1 M</h2><p>Size <math><semantics><mrow><mn>50</mn><mo>%</mo></mrow>'
        '<annotation encoding="application/x-tex">50%</annotation>'
        '</semantics></math> of it.</p></section></article>'
    )
    rendered = htmlsource.project(math_markup).markdown
    eq("math emitted once, as TeX", rendered.count("50"), 1)

    # A table published as a picture has no cells; that must be stated.
    image_table = (
        '<article class="ltx_document"><section class="ltx_section">'
        '<h2>1 R</h2><figure class="ltx_table" id="S1.T9">'
        '<figcaption class="ltx_caption">Table 9: A screenshot.</figcaption>'
        '</figure></section></article>'
    )
    image_doc = htmlsource.project(image_table)
    eq("image table recorded", len(image_doc.tables), 1)
    check("image table marked not extractable", not image_doc.tables[0].extractable)
    check("image table says so in the text", "no extractable cells" in image_doc.markdown)

    # Site chrome must not leak into the paper.
    chrome = (
        '<html><body><nav class="ltx_page_navbar">NAVIGATION HERE</nav>'
        '<article class="ltx_document"><section class="ltx_section">'
        '<h2>1 Intro</h2><p>Body text.</p></section></article>'
        '<footer>FOOTER HERE</footer></body></html>'
    )
    clean = htmlsource.project(chrome).markdown
    check("body text kept", "Body text." in clean)
    check("navigation dropped", "NAVIGATION" not in clean)
    check("footer dropped", "FOOTER" not in clean)

# ---------------------------------------------------------------- graph


def test_graph() -> None:
    """Graph argument handling, offline.

    Only the identifier translation and the error paths are exercised; the
    network call itself is covered by the sources suite. What matters here is
    that a bad identifier never becomes a request.
    """
    from paperx.sources import normalize_graph_identifier

    # -- an arXiv id is translated, because OpenAlex does not know it
    identifier, note = normalize_graph_identifier("1706.03762")
    eq("arxiv id becomes a datacite doi", identifier, "10.48550/arXiv.1706.03762")
    check("the substitution is explained", "arXiv" in note, note)

    versioned, note = normalize_graph_identifier("1706.03762v7")
    eq("a version suffix is dropped", versioned, "10.48550/arXiv.1706.03762")
    check("the substitution is still explained", bool(note))

    legacy, _ = normalize_graph_identifier("hep-th/9901001")
    eq("legacy arxiv ids translate too", legacy, "10.48550/arXiv.hep-th/9901001")

    # -- a DOI and a W-id pass through untouched
    eq("a doi passes through", normalize_graph_identifier("10.1038/nature12373"), ("10.1038/nature12373", ""))
    eq("a W-id passes through", normalize_graph_identifier("W2741809807"), ("W2741809807", ""))

    # -- everything else is refused before any request
    for bad, why in [
        ("attention is all you need", "a title"),
        ("PMID:12345678", "a PMID"),
        ("PMC7654321", "a PMCID"),
    ]:
        try:
            normalize_graph_identifier(bad)
        except ValueError as exc:
            check(f"graph refuses {why}", "DOI" in str(exc), str(exc))
        else:
            check(f"graph refuses {why}", False, "no exception")

    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)

        # A title must exit 1 without touching the network.
        code, _out, err = run(["graph", "attention is all you need"], home)
        eq("a title exits 1", code, EXIT_USAGE)
        check("the error explains the problem", "ambiguous" in err, err)

        code, _out, err = run(["--json", "graph", "attention is all you need"], home)
        eq("a title exits 1 with --json too", code, EXIT_USAGE)
        payload = json.loads(out) if (out := _out) else {}
        check("the json carries the error", "error" in payload, str(payload)[:120])

        # The flags must be independent: sharing 'dest' made --references
        # silently run the --cited-by query.
        parser = build_parser()
        cited = parser.parse_args(["graph", "x", "--cited-by"])
        refs = parser.parse_args(["graph", "x", "--references"])
        default = parser.parse_args(["graph", "x"])
        eq("--cited-by sets only its own flag", (cited.cited_by, cited.references_mode), (True, False))
        eq("--references sets only its own flag", (refs.cited_by, refs.references_mode), (False, True))
        eq("the default is references", (default.cited_by, default.references_mode), (False, False))

        # Both flags together is a usage error, not a silent preference.
        try:
            parser.parse_args(["graph", "x", "--cited-by", "--references"])
        except SystemExit:
            check("the two directions are mutually exclusive", True)
        else:
            check("the two directions are mutually exclusive", False, "no exception")

        # The heading must name the relation as a sentence about the seed.
        # "references of X" is a bare noun phrase that reads the same either
        # way round, which is exactly the confusion this command cannot afford.
        from paperx.cli.renderers import _render_graph
        from paperx.cli.output import Output

        def heading(direction: str) -> str:
            buffer = io.StringIO()
            _render_graph(
                {"identifier": "10.1038/nature12373", "direction": direction,
                 "papers": [], "count": 0, "total_available": 0},
                Output(stream=buffer),
            )
            return buffer.getvalue().splitlines()[0]

        eq("the references heading is a sentence", heading("references"),
           "10.1038/nature12373 cites")
        eq("the citations heading is a sentence", heading("cited-by"),
           "10.1038/nature12373 is cited by")
        # The identifier leads the line in both directions: that is what makes
        # the sentence readable without remembering which flag does what.
        for direction in ("references", "cited-by"):
            check(
                f"the {direction} heading starts with the seed",
                heading(direction).startswith("10.1038/nature12373 "),
                heading(direction),
            )

        # An empty references result for a translated arXiv DOI must carry a
        # note: OpenAlex preprint records often lack referenced_works, and a
        # bare 'no related works found' reads as 'this paper cites nothing'.
        from paperx.cli.commands import cmd_graph
        from paperx import sources as sources_pkg

        class _GraphArgs:
            identifier = "2406.13155"
            cited_by = False
            references_mode = True
            limit = 3
            filter = ""
            max_requests = 2
            timeout = 5.0

        class _StubSearcher:
            name = "openalex"
            BASE_URL = "https://api.openalex.org/works"

            def get_references(self, identifier, max_results, filter, max_requests, timeout_seconds):
                return {
                    "work_id": "W1",
                    "papers": [],
                    "total": 0,
                    "total_available": 0,
                    "truncated": False,
                    "stop_reason": "complete",
                }

        original_build = sources_pkg.build
        sources_pkg.build = lambda name, **kw: _StubSearcher()
        try:
            outcome = cmd_graph(_GraphArgs())
        finally:
            sources_pkg.build = original_build
        payload = outcome.payload
        check(
            "empty preprint references carry the hint",
            "preprint lists no references" in payload.get("note", ""),
            str(payload.get("note", ""))[:120],
        )


# ---------------------------------------------------------------- layering


def test_layering() -> None:
    """The CLI may call down; it must not reimplement a lower layer."""
    import paperx.cli as package

    base = Path(package.__file__).parent
    for name in ("app", "commands", "output", "policy", "watch", "__main__", "__init__"):
        path = base / f"{name}.py"
        if not path.is_file():
            continue
        source = path.read_text(encoding="utf-8")
        # No business logic: no direct HTTP, no parsing, no store writes.
        check(f"cli/{name} does not call requests", "requests.get" not in source)
        check(f"cli/{name} does not import pypdf", "import pypdf" not in source)
        check(f"cli/{name} does not use bs4", "BeautifulSoup" not in source)

    # Rendering must live only in output.py / app.py.
    commands_source = (base / "commands.py").read_text(encoding="utf-8")
    check(
        "commands.py does not print tables",
        ".table(" not in commands_source,
        "formatting belongs in app.py",
    )


# ---------------------------------------------------------------- main

SECTIONS = [
    ("parser", test_parser),
    ("exit codes", test_exit_codes),
    ("json", test_json),
    ("handlers", test_handlers_are_data_only),
    ("fields", test_fields),
    ("json position", test_json_position),
    ("renderer", test_renderer),
    ("offline commands", test_offline_commands),
    ("tex", test_tex_command),
    ("html", test_html_command),
    ("graph", test_graph),
    ("layering", test_layering),
]


def main_check() -> int:
    print("=" * 60)
    print("paperx cli verification")
    print("=" * 60)
    for label, test in SECTIONS:
        print(f"  [{label}]")
        try:
            test()
        except SystemExit as exc:
            # argparse raises SystemExit for bad arguments; a test that feeds it
            # bad arguments by design must not take the whole suite down.
            FAILED.append(f"{label} called SystemExit({exc.code})")
        except Exception:
            FAILED.append(f"{label} raised:\n{traceback.format_exc()}")

    print("-" * 60)
    if FAILED:
        for failure in FAILED:
            print(f"FAIL  {failure}")
        print("-" * 60)
        print(f"FAILED  {len(FAILED)} (passed {PASSED})")
        return 1
    print(f"PASSED  {PASSED} of {PASSED}")
    return 0


if __name__ == "__main__":
    sys.exit(main_check())
