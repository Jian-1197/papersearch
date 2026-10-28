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
from paperx.cli.output import EXIT_OK, EXIT_PARTIAL, EXIT_USAGE
from paperx.sources import SearchResult


def _clean(query, sources=None, **kwargs):
    return SearchResult(papers=[], per_source={}, errors={}, query=query)


def _partial(query, sources=None, **kwargs):
    return SearchResult(
        papers=[], per_source={"arxiv": 0}, errors={"core": "HTTP 429"}, query=query
    )


@pytest.fixture()
def batch_paths(tmp_path: Path):
    query_file = tmp_path / "queries.json"
    query_file.write_text(json.dumps(["a", "b"]), encoding="utf-8")
    return query_file, tmp_path / "results.json"


class TestSearchExitCodes:
    def test_partial_failure_without_flag_exits_zero(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _partial)
        assert app.main(["search", "q", "--json"]) == EXIT_OK

    def test_partial_failure_with_flag_exits_partial(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _partial)
        assert app.main(["search", "q", "--fail-on-source-error", "--json"]) == EXIT_PARTIAL

    def test_clean_run_with_flag_exits_zero(self, monkeypatch):
        monkeypatch.setattr(commands, "search_all_sync", _clean)
        assert app.main(["search", "q", "--fail-on-source-error", "--json"]) == EXIT_OK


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
