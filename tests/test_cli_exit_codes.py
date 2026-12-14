"""CLI-level regression tests: exit-code contract and batch wiring.

Offline and single-process: the search function is injected, so nothing here
opens a socket. The exit-code contract is the part scripts depend on, which is
why it gets its own tests rather than only living inside the verify scripts.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from paperx.cli import app, commands, search_batch
from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from paperx.core.health import SourceHealth
from paperx.core.model import Paper
from paperx.core.store import HTML, Artifact
from paperx.sources import SearchResult


def _clean(query, sources=None, **kwargs):
    return SearchResult(papers=[], health={}, query=query)


def _partial_with_papers(query, sources=None, **kwargs):
    return SearchResult(
        papers=[Paper(title="Hit", source="arxiv")],
        health={
            "arxiv": SourceHealth.ok("arxiv", 1),
            "core": SourceHealth.from_error("core", message="HTTP 429"),
        },
        query=query,
    )


def _empty_with_source_error(query, sources=None, **kwargs):
    return SearchResult(
        papers=[],
        health={
            "arxiv": SourceHealth.ok("arxiv", 0),
            "core": SourceHealth.from_error("core", message="HTTP 429"),
        },
        query=query,
    )


@pytest.fixture()
def batch_paths(tmp_path: Path):
    query_file = tmp_path / "queries.json"
    query_file.write_text(json.dumps(["a", "b"]), encoding="utf-8")
    return query_file, tmp_path / "results.json"


class TestTableSelection:
    @pytest.fixture()
    def paper(self, monkeypatch, tmp_path):
        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        path = tmp_path / "paper.html"
        path.write_text(
            '<article class="ltx_document"><figure class="ltx_table" id="S6.T2">'
            '<figcaption>Table 1: newstest2014 and -1</figcaption>'
            '<table id="T1"><tr><td>27.3</td></tr></table>'
            '<figcaption>Table 2: Ensembles</figcaption>'
            '<table id="T2"><tr><td>3.57</td></tr></table>'
            '</figure></article>', encoding="utf-8",
        )
        artifact = Artifact("test", path, path.stat().st_size, HTML)
        monkeypatch.setattr(commands, "ensure", lambda *args, **kwargs: artifact)
        return ["html", "1706.03762", "--json", "--table"]

    @pytest.mark.parametrize("selector", ["0", " 0 ", "2014", "4", "-1", "+2014", " ", "9" * 5000])
    def test_invalid_positions_cannot_select_caption_substrings(self, paper, selector, capsys):
        assert app.main([*paper, selector]) == EXIT_NOT_FOUND
        payload = json.loads(capsys.readouterr().out)
        assert "table" not in payload and len(payload["available"]) == 2

    @pytest.mark.parametrize("selector", ["2", "02", "t2", "ENSEMBLES"])
    def test_position_id_and_caption_return_the_same_table(self, paper, selector, capsys):
        assert app.main([*paper, selector]) == EXIT_OK
        table = json.loads(capsys.readouterr().out)["table"]
        assert table["id"] == "T2" and "3.57" in table["markdown"]
        assert table["caption"] == "Table 2: Ensembles"


class TestSearchExitCodes:
    def test_partial_failure_with_papers_without_flag_exits_zero(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _partial_with_papers)
        assert app.main(["search", "q", "--json"]) == EXIT_OK

    def test_partial_failure_with_papers_and_flag_exits_partial(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _partial_with_papers)
        assert app.main(["search", "q", "--fail-on-source-error", "--json"]) == EXIT_PARTIAL

    def test_zero_papers_with_source_error_exits_partial_even_without_flag(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _empty_with_source_error)
        assert app.main(["search", "q", "--json"]) == EXIT_PARTIAL
        assert app.main(["search", "q", "--fail-on-source-error", "--json"]) == EXIT_PARTIAL

    def test_clean_run_with_flag_exits_zero(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _clean)
        assert app.main(["search", "q", "--fail-on-source-error", "--json"]) == EXIT_OK

    def test_search_forwards_merge_fuzzy_and_rejects_invalid_numeric_bounds(self, monkeypatch, capsys):
        seen: list[dict] = []

        def spy(query, sources=None, **kwargs):
            seen.append(kwargs)
            return SearchResult(papers=[], health={}, query=query)

        monkeypatch.setattr(commands, "search_all_sync", spy)
        assert app.main(["search", "q", "--merge-fuzzy", "--json"]) == EXIT_OK
        assert seen[0]["merge_fuzzy"] is True

        for bad_argv in (
            ["search", ""],
            ["search", "   "],
            ["search", "q", "--timeout", "0"],
            ["search", "q", "--timeout", "-5"],
            ["search", "q", "--timeout", "nan"],
            ["search", "q", "--timeout", "inf"],
            ["search", "q", "-n", "0"],
            ["search", "q", "-n", "-2"],
            ["search-batch", "in.json", "-o", "out.json", "--timeout", "0"],
            ["search-batch", "in.json", "-o", "out.json", "-n", "0"],
            ["graph", "1706.03762", "--timeout", "0"],
            ["graph", "1706.03762", "-n", "0"],
            ["watch", "check", "--timeout", "-1"],
            ["watch", "check", "-n", "0"],
            ["tex", "1706.03762", "--offset", "-1"],
            ["tex", "1706.03762", "--max-chars", "0"],
            ["tex", "1706.03762", "--page", "0"],
            ["tex", "1706.03762", "--dpi", "0"],
            ["html", "1706.03762", "--offset", "-1"],
            ["html", "1706.03762", "--max-chars", "0"],
        ):
            assert app.main(bad_argv) == EXIT_USAGE, f"expected EXIT_USAGE for {bad_argv!r}"
        capsys.readouterr()

    def test_fetch_forwards_deep_flag(self, monkeypatch):
        seen: list[dict] = []

        class _FakeResult:
            artifacts: dict = {}
            notes: dict = {}

        def fake_ensure_all(identifier, **kwargs):
            seen.append(kwargs)
            return _FakeResult()

        monkeypatch.setattr(commands, "ensure_all", fake_ensure_all)
        app.main(["fetch", "10.1038/nature12373", "--pdf", "--deep", "--json"])
        assert seen[0]["deep"] is True


class TestSearchBatch:
    def test_partial_source_failure_exits_partial(self, monkeypatch, batch_paths):
        query_file, output = batch_paths

        def fake(query, sources, **kwargs):
            if query == "b":
                return SearchResult(
                    papers=[],
                    health={"arxiv": SourceHealth.from_error("arxiv", message="boom")},
                    query=query,
                )
            return SearchResult(
                papers=[Paper(title="Hit", source="arxiv")],
                health={"arxiv": SourceHealth.ok("arxiv", 1)},
                query=query,
            )

        monkeypatch.setattr(search_batch, "search_all_sync", fake)
        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_PARTIAL

        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["failed"] == 1
        assert saved["stats"]["error"] == 1
        assert saved["stats"]["ok"] == 1

    def test_partial_with_papers_tolerates_by_default_and_exits_partial_with_flag(
        self, monkeypatch, batch_paths, capsys
    ):
        query_file, output = batch_paths

        def fake(query, sources, **kwargs):
            if query == "b":
                return SearchResult(
                    papers=[Paper(title="Hit", source="arxiv")],
                    health={
                        "arxiv": SourceHealth.ok("arxiv", 1),
                        "openalex": SourceHealth.from_error(
                            "openalex", message="QuotaExhausted: resets in 3600s"
                        ),
                    },
                    query=query,
                )
            return SearchResult(
                papers=[Paper(title="Ok", source="arxiv")],
                health={"arxiv": SourceHealth.ok("arxiv", 1)},
                query=query,
            )

        monkeypatch.setattr(search_batch, "search_all_sync", fake)
        assert app.main(["search-batch", str(query_file), "-o", str(output)]) == EXIT_OK
        captured = capsys.readouterr()
        assert "2 queries: 1 ok, 1 partial, 0 cached, 0 failed, 1 source error" in captured.out
        assert "q002: openalex: QuotaExhausted: resets in 3600s" in captured.err
        assert "one or more sources failed" not in captured.err

        assert (
            app.main(
                [
                    "search-batch",
                    str(query_file),
                    "-o",
                    str(output),
                    "--fresh",
                    "--fail-on-source-error",
                ]
            )
            == EXIT_PARTIAL
        )
        capsys.readouterr()

    def test_search_and_batch_exit_codes_match_for_single_query(
        self, monkeypatch, tmp_path: Path
    ):
        query_file = tmp_path / "single.json"
        query_file.write_text(json.dumps(["transformer"]), encoding="utf-8")

        for factory in (_clean, _partial_with_papers, _empty_with_source_error):
            monkeypatch.setattr(commands, "search_all_sync", factory)
            monkeypatch.setattr(search_batch, "search_all_sync", factory)
            for strict in (False, True):
                out_path = tmp_path / f"out_{factory.__name__}_{strict}.json"
                search_argv = ["search", "transformer", "--json"]
                batch_argv = ["search-batch", str(query_file), "-o", str(out_path), "--json"]
                if strict:
                    search_argv.append("--fail-on-source-error")
                    batch_argv.append("--fail-on-source-error")
                assert app.main(search_argv) == app.main(batch_argv)

    def test_successful_run_then_resume(self, monkeypatch, batch_paths):
        query_file, output = batch_paths

        def hit(query, sources=None, **kwargs):
            return SearchResult(
                papers=[Paper(title=f"Hit {query}", source="arxiv")],
                health={"arxiv": SourceHealth.ok("arxiv", 1)},
                query=query,
            )

        monkeypatch.setattr(search_batch, "search_all_sync", hit)

        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK
        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK

        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["stats"]["cached"] == 2

    def test_empty_results_rerun_unless_trust_empty_is_passed(self, monkeypatch, batch_paths):
        query_file, output = batch_paths
        calls: list[str] = []

        def empty(query, sources=None, **kwargs):
            calls.append(query)
            return SearchResult(
                papers=[],
                health={"arxiv": SourceHealth.ok("arxiv", 0)},
                query=query,
            )

        monkeypatch.setattr(search_batch, "search_all_sync", empty)

        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK
        saved1 = json.loads(output.read_text(encoding="utf-8"))
        assert saved1["stats"]["empty"] == 2

        # Default resume re-queries empty entries so silent zero-recall is not frozen.
        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK
        assert len(calls) == 4

        # Explicit --trust-empty reuses cached empty entries.
        assert (
            app.main(["search-batch", str(query_file), "-o", str(output), "--trust-empty", "--json"])
            == EXIT_OK
        )
        assert len(calls) == 4
        saved3 = json.loads(output.read_text(encoding="utf-8"))
        assert saved3["stats"]["cached"] == 2

    def test_fresh_flag_ignores_cache(self, monkeypatch, batch_paths):
        query_file, output = batch_paths
        monkeypatch.setattr(search_batch, "search_all_sync", _clean)

        app.main(["search-batch", str(query_file), "-o", str(output), "--json"])
        assert (
            app.main(
                ["search-batch", str(query_file), "-o", str(output), "--fresh", "--json"]
            )
            == EXIT_OK
        )
        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["stats"]["cached"] == 0

    def test_missing_input_file_is_a_usage_error(self, tmp_path):
        assert (
            app.main(["search-batch", str(tmp_path / "absent.json"), "-o", str(tmp_path / "o")])
            == EXIT_USAGE
        )

    def test_batch_is_registered_and_renders(self, monkeypatch, batch_paths):
        query_file, output = batch_paths
        monkeypatch.setattr(search_batch, "search_all_sync", _clean)
        # Table rendering must not raise (the renderer is separate from the payload).
        assert app.main(["search-batch", str(query_file), "-o", str(output)]) == EXIT_OK


class TestGraphExitCodes:
    def test_graph_distinguishes_not_found_from_quota_and_upstream_errors(self, monkeypatch):
        from paperx import sources as sources_pkg
        from paperx.sources.openalex_relations import OpenAlexRelationError

        def run_with_error(err: OpenAlexRelationError) -> int:
            class _Stub:
                def get_references(self, *args, **kwargs):
                    raise err

            monkeypatch.setattr(sources_pkg, "build", lambda name, **kw: _Stub())
            return app.main(["graph", "1706.03762", "--references", "--json"])

        assert run_with_error(OpenAlexRelationError("OpenAlex work was not found (HTTP 404)", kind="not_found")) == EXIT_NOT_FOUND
        assert run_with_error(OpenAlexRelationError("OpenAlex skipped: quota resets in 2h56m", kind="quota")) == EXIT_PARTIAL
        assert run_with_error(OpenAlexRelationError("OpenAlex quota exhausted; server says it resets in 3600s", kind="quota")) == EXIT_PARTIAL
        assert run_with_error(OpenAlexRelationError("OpenAlex lookup exceeded its time budget", kind="timeout")) == EXIT_PARTIAL


class TestResolveExitCodes:
    def test_resolve_distinguishes_not_found_from_upstream_outages(self, monkeypatch, capsys):
        from paperx import resolve as resolve_mod

        def run_with_results(results: list[resolve_mod.ResolveResult]) -> int:
            monkeypatch.setattr(resolve_mod, "resolve_many", lambda *a, **kw: results)
            return app.main(["resolve", "10.1145/12345", "--json"])

        assert (
            run_with_results(
                [
                    resolve_mod.ResolveResult(
                        identifier="10.1145/12345",
                        error="no metadata available",
                        error_kind="not_found",
                    )
                ]
            )
            == EXIT_NOT_FOUND
        )
        assert (
            run_with_results(
                [
                    resolve_mod.ResolveResult(
                        identifier="10.1145/12345",
                        error="crossref lookup failed: ConnectionError: down",
                        error_kind="network",
                    )
                ]
            )
            == EXIT_PARTIAL
        )
        # Mixed batch with at least one failed item returns EXIT_PARTIAL (3).
        assert (
            run_with_results(
                [
                    resolve_mod.ResolveResult(identifier="1706.03762", publication_status="preprint"),
                    resolve_mod.ResolveResult(
                        identifier="10.1145/12345",
                        error="crossref lookup failed: Timeout: slow",
                        error_kind="timeout",
                    ),
                ]
            )
            == EXIT_PARTIAL
        )
        # Mixed batch with a not_found entry also returns EXIT_PARTIAL (3).
        assert (
            run_with_results(
                [
                    resolve_mod.ResolveResult(identifier="1706.03762", publication_status="preprint"),
                    resolve_mod.ResolveResult(
                        identifier="10.9999/missing",
                        error="no metadata available",
                        error_kind="not_found",
                    ),
                ]
            )
            == EXIT_PARTIAL
        )
        # All-failed batch with one not_found and one upstream failure returns EXIT_PARTIAL.
        assert (
            run_with_results(
                [
                    resolve_mod.ResolveResult(
                        identifier="10.9999/missing",
                        error="no metadata available",
                        error_kind="not_found",
                    ),
                    resolve_mod.ResolveResult(
                        identifier="PMID:42238349",
                        error="europepmc lookup failed: Timeout: slow",
                        error_kind="timeout",
                    ),
                ]
            )
            == EXIT_PARTIAL
        )
        capsys.readouterr()

    def test_resolve_json_stats_and_table_crosscheck_display(self, monkeypatch, capsys):
        from paperx import resolve as resolve_mod

        ok_entry = resolve_mod.ResolveResult(
            identifier="doi:10.1038/nature14539",
            publication_status="published",
            source="crossref",
            venue="Nature",
            pub_type="article",
            doi="10.1038/nature14539",
            cached=True,
            identifiers={
                "magic_wand_id": "10.1038/nature14539",
                "magic_wand_kind": "doi",
                "published_doi": "10.1038/nature14539",
            },
            zotero={"itemType": "journalArticle", "title": "Deep learning", "creators": []},
            verification={
                "status": "needs_verification",
                "confidence": "medium",
                "needs_verification": True,
                "verification_reason": "upstream_unavailable",
                "warnings": [
                    {
                        "code": "CROSS_CHECK_UNAVAILABLE",
                        "severity": "medium",
                        "category": "upstream",
                        "message": "Secondary source cross-check was unavailable.",
                        "hint": "Retry when the upstream quota resets or check the paper's landing page.",
                    }
                ],
                "checks": {
                    "cross_check_status": "unavailable",
                    "upstream_degraded": True,
                    "data_warnings": 0,
                },
                "verification_urls": ["https://doi.org/10.1038/nature14539"],
            },
        )
        err_entry = resolve_mod.ResolveResult(
            identifier="totally-bogus-id",
            error="unrecognised identifier",
            error_kind="not_found",
        )
        monkeypatch.setattr(resolve_mod, "resolve_many", lambda *a, **kw: [ok_entry, err_entry])

        assert app.main(["resolve", "10.1038/nature14539", "totally-bogus-id", "--json"]) == EXIT_PARTIAL
        payload = json.loads(capsys.readouterr().out)
        assert payload["stats"] == {
            "total": 2,
            "succeeded": 1,
            "failed": 1,
            "cached": 1,
            "upgraded": 0,
            "needs_verification": 1,
        }
        assert len(payload["entries"]) == 2

        assert app.main(["resolve", "10.1038/nature14539", "totally-bogus-id"]) == EXIT_PARTIAL
        captured = capsys.readouterr()
        assert "cross_check=unavailable" in captured.out
        assert "reason=upstream_unavailable" in captured.out
        assert "summary: 2 total, 1 succeeded, 1 failed, 1 need verification" in captured.out
        assert "totally-bogus-id: unrecognised identifier" in captured.err


class TestFetchTexHtmlWatchExitCodes:
    def test_tex_and_html_distinguish_not_available_from_upstream_outages(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from paperx.fetch.errors import FetchFailed

        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))

        # 1. Not available (ensure returns None) -> EXIT_NOT_FOUND (2).
        monkeypatch.setattr(commands, "ensure", lambda *a, **kw: None)
        assert app.main(["tex", "1706.03762", "--json"]) == EXIT_NOT_FOUND
        tex_miss = json.loads(capsys.readouterr().out)
        assert "no LaTeX source" in tex_miss["error"]

        assert app.main(["html", "1706.03762", "--json"]) == EXIT_NOT_FOUND
        html_miss = json.loads(capsys.readouterr().out)
        assert "no HTML rendering" in html_miss["error"]

        # 2. Upstream outage (ensure raises FetchFailed) -> EXIT_PARTIAL (3).
        def raise_403(*a, **kw):
            raise FetchFailed("HTTP 403 (access denied)", status=403, kind="http_4xx")

        monkeypatch.setattr(commands, "ensure", raise_403)
        assert app.main(["tex", "1706.03762", "--json"]) == EXIT_PARTIAL
        tex_err = json.loads(capsys.readouterr().out)
        assert tex_err["error_kind"] == "http_4xx"

        assert app.main(["html", "1706.03762", "--json"]) == EXIT_PARTIAL
        html_err = json.loads(capsys.readouterr().out)
        assert html_err["error_kind"] == "http_4xx"

        # 3. Timeout on fetch_latex / fetch_html propagates through ensure() -> EXIT_PARTIAL (3).
        import requests

        from paperx import fetch as fetch_mod
        from paperx.core.ids import parse_id
        from paperx.core.store import Store
        from paperx.fetch.html import fetch_html
        from paperx.fetch.tex import fetch_latex

        class _TimeoutSession:
            def get(self, *a, **kw):
                raise requests.Timeout("read timed out")

        store = Store(tmp_path / "store")
        with pytest.raises(FetchFailed) as tex_to:
            fetch_latex(parse_id("1706.03762"), store=store, session=_TimeoutSession(), sleep=lambda _s: None)
        assert tex_to.value.kind == "timeout"

        with pytest.raises(FetchFailed) as html_to:
            fetch_html(parse_id("1706.03762"), store=store, session=_TimeoutSession(), sleep=lambda _s: None)
        assert html_to.value.kind == "timeout"

        class _NotFoundResp:
            status_code = 404
            headers: dict = {}
            def __enter__(self): return self
            def __exit__(self, *a): return None

        class _NotFoundSession:
            def get(self, *a, **kw):
                return _NotFoundResp()

        assert fetch_mod.ensure("1706.03762", "latex", store=store, session=_NotFoundSession()) is None
        assert fetch_mod.ensure("1706.03762", "html", store=store, session=_NotFoundSession()) is None
        assert fetch_mod.ensure("1706.03762", "pdf", store=store, session=_NotFoundSession()) is None

        with pytest.raises(FetchFailed) as pdf_to:
            fetch_mod.ensure("1706.03762", "pdf", store=store, session=_TimeoutSession(), sleep=lambda _s: None)
        assert pdf_to.value.kind == "timeout"

    def test_fetch_exit_codes_for_arxiv_outage_vs_paywall_vs_partial(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from paperx.core.ids import parse_id
        from paperx.core.store import LATEX, Artifact
        from paperx.fetch import EnsureResult

        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))

        # 1. All formats unavailable -> EXIT_NOT_FOUND (2).
        monkeypatch.setattr(
            commands,
            "ensure_all",
            lambda ident, **kw: EnsureResult(
                identifier=ident,
                notes={"pdf": "no retrievable copy found"},
                errors={"latex": "not_available", "html": "not_available", "pdf": "not_available"},
            ),
        )
        assert app.main(["fetch", "10.1038/paywalled", "--json"]) == EXIT_NOT_FOUND
        capsys.readouterr()

        # 2. Upstream outage with 0 artifacts -> EXIT_PARTIAL (3).
        monkeypatch.setattr(
            commands,
            "ensure_all",
            lambda ident, **kw: EnsureResult(
                identifier=ident,
                notes={"pdf": "arxiv: timeout"},
                errors={"latex": "timeout", "html": "not_available", "pdf": "timeout"},
            ),
        )
        assert app.main(["fetch", "1706.03762", "--json"]) == EXIT_PARTIAL
        capsys.readouterr()

        # 3. Best-effort: at least 1 artifact collected despite another failing -> EXIT_OK (0).
        art = Artifact(kind=LATEX, digest="a" * 64, size=10, path=tmp_path / "dummy.tar.gz")
        art.path.write_bytes(b"%PDF-1.4\n")
        monkeypatch.setattr(
            commands,
            "ensure_all",
            lambda ident, **kw: EnsureResult(
                identifier=parse_id("1706.03762"),
                artifacts={LATEX: art},
                notes={"html": "failed: timeout"},
                errors={"html": "timeout"},
            ),
        )
        assert app.main(["fetch", "1706.03762", "--json"]) == EXIT_OK
        capsys.readouterr()

    def test_pdf_403_distinguishes_confirmed_paywall_from_unconfirmed_block(
        self, tmp_path: Path, monkeypatch
    ):
        from paperx.core.ids import parse_id
        from paperx.core.model import Paper
        from paperx.core.store import Store
        from paperx.fetch.pdf import fetch_pdf

        class _Resp:
            def __init__(self, status_code: int, json_data: Any = None) -> None:
                self.status_code = status_code
                self._json_data = json_data
                self.headers: dict = {}
            def json(self):
                return self._json_data
            def __enter__(self): return self
            def __exit__(self, *a): return None

        class _Router:
            def __init__(self, fn):
                self.fn = fn
                self.headers: dict = {}
            def get(self, url, **kw):
                return self.fn(url)

        doi = parse_id("10.1145/12345")
        paper = Paper(title="Blocked ACM", source="crossref", doi="10.1145/12345", pdf_url="https://dl.acm.org/doi/pdf/10.1145/12345")

        # Without Unpaywall email, publisher 403 is unconfirmed -> http_4xx (exit 3).
        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
        monkeypatch.delenv("PAPERX_UNPAYWALL_EMAIL", raising=False)
        monkeypatch.delenv("EMAIL", raising=False)
        monkeypatch.delenv("PAPERX_EMAIL", raising=False)
        rep_unconfirmed = fetch_pdf(
            doi, store=Store(tmp_path / "s1"), session=_Router(lambda u: _Resp(403)), paper=paper, allow_title_check=False
        )
        assert rep_unconfirmed.error_kind == "http_4xx"

        # With Unpaywall email returning 200 empty -> confirmed paywall -> not_available (exit 2).
        monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")
        rep_paywall = fetch_pdf(
            doi,
            store=Store(tmp_path / "s2"),
            session=_Router(lambda u: _Resp(200, {}) if "unpaywall" in u else _Resp(403)),
            paper=paper,
            allow_title_check=False,
        )
        assert rep_paywall.error_kind == "not_available"

        # arXiv 403 even with Unpaywall 200 empty remains http_4xx (arXiv outage, exit 3).
        rep_arxiv = fetch_pdf(
            parse_id("10.48550/arXiv.1706.03762"),
            store=Store(tmp_path / "s3"),
            session=_Router(lambda u: _Resp(200, {}) if "unpaywall" in u else _Resp(403)),
            allow_title_check=False,
        )
        assert rep_arxiv.error_kind == "http_4xx"

    def test_watch_check_exit_codes_follow_search_policy(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from paperx.cli.watch import WatchStore

        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        WatchStore.from_settings().add("transformers")

        # Missing topic -> EXIT_NOT_FOUND (2).
        assert app.main(["watch", "check", "missing", "--json"]) == EXIT_NOT_FOUND
        assert app.main(["watch", "remove", "missing", "--json"]) == EXIT_NOT_FOUND

        # All sources failed and 0 papers -> EXIT_PARTIAL (3).
        monkeypatch.setattr(
            "paperx.sources.search_all_sync",
            lambda *a, **kw: SearchResult(
                papers=[],
                health={"arxiv": SourceHealth.from_error("arxiv", message="HTTP 503")},
                query="transformers",
            ),
        )
        assert app.main(["watch", "check", "transformers", "--json"]) == EXIT_PARTIAL

        # Partial failure with papers -> EXIT_OK default, EXIT_PARTIAL with --fail-on-source-error.
        monkeypatch.setattr(
            "paperx.sources.search_all_sync",
            lambda *a, **kw: SearchResult(
                papers=[Paper(title="Hit", source="arxiv")],
                health={
                    "arxiv": SourceHealth.ok("arxiv", 1),
                    "core": SourceHealth.from_error("core", message="HTTP 429"),
                },
                query="transformers",
            ),
        )
        assert app.main(["watch", "check", "transformers", "--json"]) == EXIT_OK
        assert app.main(["watch", "check", "transformers", "--fail-on-source-error", "--json"]) == EXIT_PARTIAL
        capsys.readouterr()

    @pytest.mark.parametrize("command", ["watch", "store", "config"])
    def test_nested_action_subcommands_require_action_via_argparse(self, command: str, capsys):
        assert app.main([command]) == EXIT_USAGE
        captured = capsys.readouterr()
        assert f"paperx {command}: error: the following arguments are required: <action>" in captured.err

    def test_batch_merge_fuzzy_flag_and_per_item_override(self, monkeypatch, tmp_path: Path, capsys):
        in_path = tmp_path / "queries.json"
        out_path = tmp_path / "out.json"
        in_path.write_text(json.dumps(["q1", {"id": "q2", "query": "q2", "merge_fuzzy": False}]), encoding="utf-8")
        seen: list[dict] = []

        def fake_search(query, sources=None, **kwargs):
            seen.append({"query": query, **kwargs})
            return SearchResult(
                papers=[Paper(title="A", source="arxiv")],
                health={"arxiv": SourceHealth.ok("arxiv", 1)},
                query=query,
            )

        monkeypatch.setattr(search_batch, "search_all_sync", fake_search)
        assert (
            app.main(["search-batch", str(in_path), "-o", str(out_path), "--merge-fuzzy", "--json"])
            == EXIT_OK
        )
        assert seen[0]["merge_fuzzy"] is True
        assert "merge_fuzzy" not in seen[1]
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        assert saved["config"]["merge_fuzzy"] is True
        capsys.readouterr()
