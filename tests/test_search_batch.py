"""Offline tests for resumable batch searching."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from paperx.cli import search_batch
from paperx.cli.search_batch import BatchInputError, load_queries, run_batch
from paperx.core.config import DEFAULT_SOURCES
from paperx.core.health import SourceHealth
from paperx.core.model import Paper
from paperx.sources import SearchResult


def write_input(path: Path, value: Any, *, jsonl: bool = False) -> Path:
    if jsonl:
        text = "\n".join(json.dumps(item) for item in value) + "\n"
    else:
        text = json.dumps(value)
    path.write_text(text, encoding="utf-8")
    return path


def result(query: str = "", title: str = "A paper", **kwargs: Any) -> SearchResult:
    kwargs.setdefault("health", {"arxiv": SourceHealth.ok("arxiv", 1)})
    return SearchResult(
        papers=[Paper(title=title, source="arxiv")],
        query=query,
        **kwargs,
    )


class TestInput:
    def test_json_array_strings_get_default_ids_and_options(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["first", " second "])
        queries = load_queries(path, sources="arxiv,crossref", limit=4, timeout=12)
        assert [item["id"] for item in queries] == ["q001", "q002"]
        assert queries[0] == {
            "id": "q001",
            "query": "first",
            "sources": ["arxiv", "crossref"],
            "limit": 4,
            "year": None,
            "timeout": 12.0,
            "cache_key": queries[0]["cache_key"],
        }
        assert queries[0]["cache_key"] != queries[1]["cache_key"]

    def test_jsonl_objects_accept_source_string_array_and_overrides(self, tmp_path: Path):
        path = write_input(
            tmp_path / "queries.jsonl",
            [
                {"id": "custom", "query": "one", "sources": "arxiv, crossref"},
                {"query": "two", "sources": ["openalex"], "limit": 2, "year": 2024, "timeout": 3.5},
            ],
            jsonl=True,
        )
        queries = load_queries(path)
        assert queries[0]["sources"] == ["arxiv", "crossref"]
        assert queries[0]["limit"] == 10
        assert queries[0]["timeout"] == 35.0
        assert queries[1] == {
            "id": "q002",
            "query": "two",
            "sources": ["openalex"],
            "limit": 2,
            "year": 2024,
            "timeout": 3.5,
            "cache_key": queries[1]["cache_key"],
        }

    @pytest.mark.parametrize(
        "value, message",
        [
            (["  "], "non-empty string query"),
            ([{"id": "same", "query": "a"}, {"id": "same", "query": "b"}], "duplicate query id"),
            ([{"query": "a", "limit": 0}], "limit"),
            ([{"query": "a", "limit": True}], "limit"),
            ([{"query": "a", "year": 2024.0}], "year"),
            ([{"query": "a", "timeout": 0}], "timeout"),
            ([{"query": "a", "timeout": float("inf")}], "timeout"),
            ([{"query": "a", "sources": []}], "sources"),
            ([{"query": "a", "sources": "arxiv,arxiv"}], "duplicates"),
            ([{"query": "a", "sources": "unknown"}], "unknown source"),
            ([{"query": "a", "extra": 1}], "unknown field"),
            ([42], "string or an object"),
        ],
    )
    def test_rejects_invalid_entries(self, tmp_path: Path, value: Any, message: str):
        path = write_input(tmp_path / "bad.json", value)
        with pytest.raises(BatchInputError, match=message):
            load_queries(path)

    def test_invalid_jsonl_reports_line(self, tmp_path: Path):
        path = tmp_path / "bad.jsonl"
        path.write_text('"valid"\n{not json}\n', encoding="utf-8")
        with pytest.raises(BatchInputError, match="line 2"):
            load_queries(path)


class TestExecution:
    def test_serial_calls_use_existing_signature_and_save_results(self, tmp_path: Path):
        path = write_input(
            tmp_path / "queries.json",
            [
                {"query": "one", "sources": "arxiv", "year": 2023},
                {"query": "two", "sources": ["crossref"], "limit": 3, "timeout": 7},
            ],
        )
        output = tmp_path / "nested" / "results.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append((query, sources, kwargs))
            return result(query, title=query)

        payload = run_batch(path, output, limit=5, timeout=11, search_fn=fake_search)
        assert calls == [
            ("one", ["arxiv"], {"limit": 5, "timeout": 11.0, "year": 2023}),
            ("two", ["crossref"], {"limit": 3, "timeout": 7.0}),
        ]
        assert [entry["status"] for entry in payload["queries"]] == ["ok", "ok"]
        assert payload["failed"] == 0
        assert payload["source_errors"] == {}
        assert payload["stats"]["papers"] == 2
        assert json.loads(output.read_text(encoding="utf-8")) == payload
        assert payload["schema_version"] == 1
        assert len(payload["config_fingerprint"]) == 64

    def test_defaults_match_single_search_cli(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append((query, sources, kwargs))
            return SearchResult(query=query)

        run_batch(path, tmp_path / "out.json", search_fn=fake_search)
        assert calls == [("one", list(DEFAULT_SOURCES), {"limit": 10, "timeout": 35.0})]

    def test_exception_marks_one_error_and_continues(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one", "two", "three"])
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(query)
            if query == "two":
                raise RuntimeError("offline failure")
            return result(query)

        payload = run_batch(path, tmp_path / "out.json", search_fn=fake_search)
        assert calls == ["one", "two", "three"]
        assert [entry["status"] for entry in payload["queries"]] == ["ok", "error", "ok"]
        assert payload["queries"][1]["error"] == "RuntimeError: offline failure"
        assert payload["queries"][1]["papers"] == []
        assert payload["failed"] == payload["stats"]["failed"] == 1
        assert payload["stats"]["completed"] == 3

    def test_partial_source_failure_keeps_results_and_diagnostics(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])

        def fake_search(query, sources, **kwargs):
            return SearchResult(
                papers=[Paper(title="partial", source="arxiv")],
                health={
                    "arxiv": SourceHealth.ok("arxiv", 1),
                    "crossref": SourceHealth.from_error(
                        "crossref", message="TimeoutError: timed out"
                    ),
                },
                query=query,
            )

        payload = run_batch(path, tmp_path / "out.json", search_fn=fake_search)
        entry = payload["queries"][0]
        assert entry["status"] == "partial"
        assert entry["error"] is None
        assert len(entry["papers"]) == 1
        assert entry["errors"] == {"crossref": "TimeoutError: timed out"}
        assert entry["source_status"] == {
            "crossref": {"kind": "timeout", "message": "TimeoutError: timed out"}
        }
        assert entry["retry_after"] is None
        assert isinstance(entry["completed_at"], float)
        assert payload["failed"] == 0
        assert payload["stats"]["partial"] == 1
        assert payload["stats"]["error"] == 0
        assert payload["source_errors"] == {"q001": entry["errors"]}
        assert payload["stats"]["papers"] == 1
        assert payload["stats"]["source_errors"] == 1

    def test_empty_source_failure_is_marked_error_and_failed(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])

        def fake_search(query, sources, **kwargs):
            return SearchResult(
                papers=[],
                health={
                    "arxiv": SourceHealth.ok("arxiv", 0),
                    "crossref": SourceHealth.from_error(
                        "crossref", message="TimeoutError: timed out"
                    ),
                },
                query=query,
            )

        payload = run_batch(path, tmp_path / "out.json", search_fn=fake_search)
        entry = payload["queries"][0]
        assert entry["status"] == "error"
        assert entry["error"] == "one or more sources failed"
        assert payload["failed"] == 1
        assert payload["stats"]["error"] == 1
        assert payload["stats"]["partial"] == 0
        assert payload["source_errors"] == {"q001": entry["errors"]}


class TestResume:
    def test_success_is_cached_and_resume_does_not_search(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one", "two"])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(query)
            return result(query)

        first = run_batch(path, output, search_fn=fake_search)
        second = run_batch(path, output, search_fn=fake_search)
        assert calls == ["one", "two"]
        assert first["stats"]["ok"] == 2
        assert [entry["status"] for entry in second["queries"]] == ["cached", "cached"]
        assert second["stats"]["cached"] == second["stats"]["completed"] == 2

    def test_zero_result_entry_is_marked_empty_and_retried_unless_trusted(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["none"])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(query)
            return SearchResult(query=query, health={"arxiv": SourceHealth.ok("arxiv", 0)})

        first = run_batch(path, output, search_fn=fake_search)
        assert first["queries"][0]["status"] == "empty"
        assert first["stats"]["empty"] == 1
        assert first["stats"]["ok"] == 0

        resumed = run_batch(path, output, search_fn=fake_search)
        assert calls == ["none", "none"]
        assert resumed["queries"][0]["status"] == "empty"
        assert resumed["failed"] == 0

        trusted = run_batch(path, output, trust_empty=True, search_fn=fake_search)
        assert calls == ["none", "none"]
        assert trusted["queries"][0]["status"] == "cached"
        assert trusted["failed"] == 0

    def test_error_is_retried_while_success_is_cached(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["bad", "good"])
        output = tmp_path / "out.json"
        calls = []

        def failing(query, sources, **kwargs):
            calls.append(query)
            if query == "bad":
                raise RuntimeError("try again")
            return result(query)

        run_batch(path, output, search_fn=failing)

        def succeeding(query, sources, **kwargs):
            calls.append(query)
            return result(query)

        resumed = run_batch(path, output, search_fn=succeeding)
        assert calls == ["bad", "good", "bad"]
        assert [entry["status"] for entry in resumed["queries"]] == ["ok", "cached"]
        assert resumed["failed"] == 0

    def test_source_error_with_zero_papers_is_retried(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])
        output = tmp_path / "out.json"
        calls = []

        def failing(query, sources, **kwargs):
            calls.append(query)
            return SearchResult(
                query=query, health={"arxiv": SourceHealth.from_error("arxiv", message="boom")}
            )

        run_batch(path, output, search_fn=failing)
        resumed = run_batch(path, output, search_fn=lambda *args, **kwargs: result("one"))
        assert calls == ["one"]
        assert resumed["queries"][0]["status"] == "ok"

    def test_partial_with_retry_after_is_cached_inside_window_and_refetched_after_expiry(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])
        output = tmp_path / "out.json"
        calls = []
        now = [1000.0]

        def partial(query, sources, **kwargs):
            calls.append((query, now[0]))
            return SearchResult(
                papers=[Paper(title="partial hit", source="arxiv")],
                health={
                    "arxiv": SourceHealth.ok("arxiv", 1),
                    "openalex": SourceHealth(
                        name="openalex",
                        kind="quota",
                        message="QuotaExhausted: quota exhausted; server says it resets in 3600s",
                        retry_after=3600,
                    ),
                },
                query=query,
            )

        first = run_batch(path, output, search_fn=partial, clock=lambda: now[0])
        now[0] = 2000.0
        second = run_batch(path, output, search_fn=partial, clock=lambda: now[0])
        now[0] = 3500.0
        third = run_batch(path, output, search_fn=partial, clock=lambda: now[0])
        assert calls == [("one", 1000.0)]
        assert first["queries"][0]["status"] == "partial"
        assert first["queries"][0]["retry_after"] == 3600
        assert second["queries"][0]["status"] == "cached"
        assert third["queries"][0]["status"] == "cached"
        assert second["failed"] == 0
        assert second["stats"]["cached"] == 1
        assert second["source_errors"] == {
            "q001": {"openalex": "QuotaExhausted: quota exhausted; server says it resets in 3600s"}
        }

        # Once the retry_after window passes, even an entry previously marked 'cached'
        # must expire and refetch rather than staying degraded forever.
        now[0] = 4600.0
        fourth = run_batch(
            path,
            output,
            search_fn=lambda query, sources, **kwargs: result(query),
            clock=lambda: now[0],
        )
        assert fourth["queries"][0]["status"] == "ok"
        assert fourth["source_errors"] == {}

    def test_partial_without_retry_after_is_retried_on_resume(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])
        output = tmp_path / "out.json"
        calls = []

        def timeout_partial(query, sources, **kwargs):
            calls.append(query)
            return SearchResult(
                papers=[Paper(title="partial hit", source="arxiv")],
                health={
                    "arxiv": SourceHealth.ok("arxiv", 1),
                    "crossref": SourceHealth.from_error(
                        "crossref", message="TimeoutError: timed out"
                    ),
                },
                query=query,
            )

        first = run_batch(path, output, search_fn=timeout_partial)
        second = run_batch(path, output, search_fn=lambda query, sources, **kwargs: result(query))
        assert calls == ["one"]
        assert first["queries"][0]["status"] == "partial"
        assert first["queries"][0]["retry_after"] is None
        assert second["queries"][0]["status"] == "ok"

    def test_global_config_mismatch_forces_new_search(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one"])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(kwargs)
            return result(query)

        old = run_batch(path, output, limit=10, search_fn=fake_search)
        new = run_batch(path, output, limit=11, search_fn=fake_search)
        assert len(calls) == 2
        assert old["config_fingerprint"] != new["config_fingerprint"]
        assert new["queries"][0]["status"] == "ok"
        assert new["queries"][0]["options"]["limit"] == 11

    def test_changed_item_options_do_not_reuse_cache(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", [{"query": "one", "limit": 2}])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(kwargs["limit"])
            return result(query)

        run_batch(path, output, search_fn=fake_search)
        write_input(path, [{"query": "one", "limit": 3}])
        run_batch(path, output, search_fn=fake_search)
        assert calls == [2, 3]

    def test_changed_timeout_does_not_invalidate_cache_or_resume(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", [{"id": "q1", "query": "one", "timeout": 25}])
        output = tmp_path / "out.json"
        calls: list[float] = []

        def fake_search(query, sources, **kwargs):
            calls.append(kwargs["timeout"])
            return result(query)

        first = run_batch(path, output, timeout=25.0, search_fn=fake_search)
        assert calls == [25.0]
        assert first["queries"][0]["timeout"] if "timeout" in first["queries"][0] else first["queries"][0]["options"]["timeout"] == 25.0

        # Change both global default timeout and per-item timeout -> cache still hits!
        write_input(path, [{"id": "q1", "query": "one", "timeout": 60}])
        resumed = run_batch(path, output, timeout=45.0, search_fn=fake_search)
        assert calls == [25.0]
        assert first["config_fingerprint"] == resumed["config_fingerprint"]
        assert resumed["config"]["timeout"] == 45.0
        assert resumed["queries"][0]["status"] == "cached"

    def test_changed_query_with_same_id_does_not_reuse_cache(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", [{"id": "x", "query": "old"}])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(query)
            return result(query)

        run_batch(path, output, search_fn=fake_search)
        write_input(path, [{"id": "x", "query": "new"}])
        run_batch(path, output, search_fn=fake_search)
        assert calls == ["old", "new"]

    def test_resume_false_forces_rerun(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one", "two"])
        output = tmp_path / "out.json"
        calls = []

        def fake_search(query, sources, **kwargs):
            calls.append(query)
            return result(query)

        run_batch(path, output, search_fn=fake_search)
        forced = run_batch(path, output, resume=False, search_fn=fake_search)
        assert calls == ["one", "two", "one", "two"]
        assert [entry["status"] for entry in forced["queries"]] == ["ok", "ok"]

    def test_keyboard_interrupt_preserves_completed_and_pending(self, tmp_path: Path):
        path = write_input(tmp_path / "queries.json", ["one", "two", "three"])
        output = tmp_path / "out.json"
        calls = []

        def interrupted(query, sources, **kwargs):
            calls.append(query)
            if query == "two":
                raise KeyboardInterrupt
            return result(query)

        with pytest.raises(KeyboardInterrupt):
            run_batch(path, output, search_fn=interrupted)
        saved = json.loads(output.read_text(encoding="utf-8"))
        assert calls == ["one", "two"]
        assert [entry["status"] for entry in saved["queries"]] == ["ok", "pending", "pending"]
        assert saved["stats"]["completed"] == 1

        def succeeding(query, sources, **kwargs):
            calls.append(query)
            return result(query)

        resumed = run_batch(path, output, search_fn=succeeding)
        assert calls == ["one", "two", "two", "three"]
        assert [entry["status"] for entry in resumed["queries"]] == ["cached", "ok", "ok"]


class TestPersistence:
    def test_saves_after_each_item(self, tmp_path: Path, monkeypatch):
        path = write_input(tmp_path / "queries.json", ["one", "two"])
        snapshots = []
        real_save = search_batch._atomic_save

        def recording_save(destination, document):
            snapshots.append([entry["status"] for entry in document["queries"]])
            real_save(destination, document)

        monkeypatch.setattr(search_batch, "_atomic_save", recording_save)
        run_batch(path, tmp_path / "out.json", search_fn=lambda *args, **kwargs: result())
        assert snapshots == [["ok", "pending"], ["ok", "ok"]]

    def test_failed_replace_keeps_old_file_and_cleans_temp(self, tmp_path: Path, monkeypatch):
        path = write_input(tmp_path / "queries.json", ["one"])
        output = tmp_path / "out.json"
        output.write_text('{"old": true}\n', encoding="utf-8")
        before = output.read_bytes()

        def fail_replace(source, destination):
            assert Path(source).parent == output.parent
            assert Path(destination) == output
            raise OSError("simulated replace failure")

        monkeypatch.setattr(search_batch.os, "replace", fail_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            run_batch(path, output, resume=False, search_fn=lambda *args, **kwargs: result())
        assert output.read_bytes() == before
        assert list(output.parent.glob("*.tmp")) == []
        assert list(output.parent.glob(".*.tmp")) == []


def test_partial_can_expire_during_resume(tmp_path):
    src = write_input(tmp_path / "queries.json", ["retry", "partial"])
    dst = tmp_path / "result.json"
    now = [1000.0]

    def first(query, *args, **kwargs):
        if query == "retry":
            raise TimeoutError()
        return SearchResult(
            papers=[Paper(title="partial", source="arxiv")],
            query=query,
            health={
                "arxiv": SourceHealth.ok("arxiv", 1),
                "openalex": SourceHealth("openalex", kind="quota", message="quota", retry_after=10),
            },
        )

    def second(query, *args, **kwargs):
        now[0] += 15
        return result(query, title="fresh " + query)

    run_batch(src, dst, search_fn=first, clock=lambda: now[0])
    now[0] += 5
    saved = run_batch(src, dst, search_fn=second, clock=lambda: now[0])
    assert saved["queries"][1]["papers"][0]["title"] == "fresh partial"
    assert saved["stats"]["ok"] == 2
