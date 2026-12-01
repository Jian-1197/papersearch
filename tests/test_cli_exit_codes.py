"""CLI-level regression tests: exit-code contract and batch wiring.

Offline and single-process: the search function is injected, so nothing here
opens a socket. The exit-code contract is the part scripts depend on, which is
why it gets its own tests rather than only living inside the verify scripts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from paperx.cli import app
from paperx.cli import commands
from paperx.cli import search_batch
from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from paperx.core.model import Paper
from paperx.sources import SearchResult


def _clean(query, sources=None, **kwargs):
    return SearchResult(papers=[], per_source={}, errors={}, query=query)


def _partial_with_papers(query, sources=None, **kwargs):
    return SearchResult(
        papers=[Paper(title="Hit", source="arxiv")],
        per_source={"arxiv": 1, "core": 0},
        errors={"core": "HTTP 429"},
        query=query,
    )


def _empty_with_source_error(query, sources=None, **kwargs):
    return SearchResult(
        papers=[], per_source={"arxiv": 0}, errors={"core": "HTTP 429"}, query=query
    )


@pytest.fixture()
def batch_paths(tmp_path: Path):
    query_file = tmp_path / "queries.json"
    query_file.write_text(json.dumps(["a", "b"]), encoding="utf-8")
    return query_file, tmp_path / "results.json"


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
            return SearchResult(papers=[], per_source={}, errors={}, query=query)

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
                    papers=[], per_source={}, errors={"arxiv": "boom"}, query=query
                )
            return SearchResult(papers=[], per_source={"arxiv": 1}, errors={}, query=query)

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
                    per_source={"arxiv": 1, "openalex": 0},
                    errors={"openalex": "QuotaExhausted: resets in 3600s"},
                    query=query,
                )
            return SearchResult(papers=[Paper(title="Ok", source="arxiv")], per_source={"arxiv": 1}, errors={}, query=query)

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
        monkeypatch.setattr(search_batch, "search_all_sync", _clean)

        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK
        assert app.main(["search-batch", str(query_file), "-o", str(output), "--json"]) == EXIT_OK

        saved = json.loads(output.read_text(encoding="utf-8"))
        assert saved["stats"]["cached"] == 2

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
