"""Tests for per-source request budgets, cancellation, and search ERR summaries."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest
import requests

from paperx.cli import app, commands
from paperx.cli.output import EXIT_OK, EXIT_PARTIAL
from paperx.core.config import Settings
from paperx.core.health import SourceHealth
from paperx.core.model import author_surname
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.sources import SearchResult
from paperx.sources.base import request_budget
from paperx.sources.core import CORESearcher
from paperx.sources.europepmc import EuropePMCSearcher


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None) -> None:
        self.status_code = status_code
        self._json_data = json_data or {}

    def json(self) -> Any:
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class _RecordingSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.timeouts: list[float] = []
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: float = 30.0, **kwargs: Any):
        self.timeouts.append(timeout)
        self.calls.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


def test_europepmc_default_timeout_and_503_retry_within_budget():
    assert EuropePMCSearcher.DEFAULT_TIMEOUT == 15.0

    session = _RecordingSession(
        [
            _FakeResponse(503),
            _FakeResponse(200, {"resultList": {"result": []}}),
        ]
    )
    src = EuropePMCSearcher(registry=_zero_registry(), session=session)
    src.sleep = lambda _s: None

    with request_budget(25.0):
        papers = src.search("graph neural networks", limit=5)

    assert papers == []
    assert len(session.timeouts) == 2
    assert all(t <= 15.0 for t in session.timeouts)


def test_request_budget_clamps_timeout_and_aborts_retry_when_exhausted():
    session = _RecordingSession(
        [
            _FakeResponse(503),
            _FakeResponse(200, {"resultList": {"result": []}}),
        ]
    )
    src = EuropePMCSearcher(registry=_zero_registry(), session=session)
    slept: list[float] = []
    src.sleep = slept.append

    # Budget of 1.0s: first request uses <= 1.0s, then remaining < backoff(1s)+0.5s,
    # so _sleep_with_budget aborts without sleeping and does not issue a 2nd HTTP call.
    with request_budget(1.0):
        with pytest.raises(requests.HTTPError):
            src.search("gnn", limit=1)

    assert len(session.timeouts) == 1
    assert session.timeouts[0] <= 1.0
    assert slept == []


def test_cancel_event_wakes_sleep_immediately():
    src = EuropePMCSearcher(registry=_zero_registry(), session=_RecordingSession([]))
    cancel_event = threading.Event()
    timer = threading.Timer(0.05, cancel_event.set)
    timer.start()
    started = time.monotonic()
    try:
        with request_budget(10.0, cancel_event):
            ok = src._sleep_with_budget(5.0)
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    assert ok is False
    assert elapsed < 1.0


def test_search_table_renders_classified_tags_while_json_keeps_int_per_source(monkeypatch, capsys):
    def fake_search(query, sources, **kwargs):
        return SearchResult(
            papers=[],
            health={
                "arxiv": SourceHealth.ok("arxiv", 2),
                "europepmc": SourceHealth.from_error(
                    "europepmc", message="timeout: exceeded the 25.0s per-source budget"
                ),
                "openalex": SourceHealth.from_error(
                    "openalex",
                    message="QuotaExhausted: quota exhausted; server says it resets in 18586s",
                ),
            },
            query=query,
        )

    monkeypatch.setattr(commands, "search_all_sync", fake_search)

    assert app.main(["search", "gnn", "-s", "arxiv,europepmc,openalex"]) == EXIT_PARTIAL
    captured = capsys.readouterr()
    assert "arxiv:2, europepmc:TIMEOUT, openalex:QUOTA  (2 failed)" in captured.out
    assert (
        "2 sources unavailable: europepmc (timeout), openalex (quota exhausted, resets in ~5h)"
        in captured.out
    )
    assert "warning: europepmc: timeout" in captured.err

    assert app.main(["--json", "search", "gnn", "-s", "arxiv,europepmc,openalex"]) == EXIT_PARTIAL
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["per_source"] == {"arxiv": 2, "europepmc": 0, "openalex": 0}
    assert "europepmc" in json_out["errors"]
    assert json_out["source_status"]["europepmc"]["kind"] == "timeout"
    assert json_out["source_status"]["openalex"] == {
        "kind": "quota",
        "retry_after": 18586,
        "message": "QuotaExhausted: quota exhausted; server says it resets in 18586s",
    }


def test_search_table_renders_bottom_unavailable_summary_with_papers(monkeypatch, capsys):
    from paperx.core.model import Paper

    def fake_search(query, sources, **kwargs):
        return SearchResult(
            papers=[Paper(title="Attention Is All You Need", source="arxiv", paper_id="1706.03762")],
            health={
                "arxiv": SourceHealth.ok("arxiv", 1),
                "core": SourceHealth.from_error("core", message="SSLError: UNEXPECTED_EOF"),
                "zenodo": SourceHealth.from_error(
                    "zenodo", message="HTTPError: 503 Server Error (HTTP 503)"
                ),
            },
            query=query,
        )

    monkeypatch.setattr(commands, "search_all_sync", fake_search)

    assert app.main(["search", "attention", "-s", "arxiv,core,zenodo"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "arxiv:1, core:NET, zenodo:HTTP5XX  (2 failed)" in out
    assert "Attention Is All You Need" in out
    assert "2 sources unavailable: core (network error), zenodo (HTTP 503)" in out


def test_cli_default_search_timeouts_are_35s():
    import inspect

    from paperx.cli.search_batch import DEFAULT_TIMEOUT
    from paperx.cli.watch import WatchStore

    parser = app.build_parser()
    assert parser.parse_args(["search", "gnn"]).timeout == 35.0
    assert parser.parse_args(["search-batch", "in.json", "-o", "out.json"]).timeout == 35.0
    assert parser.parse_args(["watch", "check"]).timeout == 35.0
    assert DEFAULT_TIMEOUT == 35.0
    assert inspect.signature(WatchStore.check).parameters["timeout"].default == 35.0


def test_core_searcher_cancel_event_raises_timeout():
    src = CORESearcher(
        api_key="test-key",
        registry=_zero_registry(),
        session=_RecordingSession([_FakeResponse(status_code=503)]),
    )
    cancel_event = threading.Event()
    cancel_event.set()
    with request_budget(10.0, cancel_event):
        with pytest.raises(requests.Timeout, match="timeout budget"):
            src.search("gnn", limit=1)


def test_europepmc_search_uses_lite_and_parses_author_string_issn_pmcid():
    assert EuropePMCSearcher.MAX_ATTEMPTS == 2
    session = _RecordingSession(
        [
            _FakeResponse(
                200,
                {
                    "resultList": {
                        "result": [
                            {
                                "id": "38000001",
                                "source": "MED",
                                "pmid": "38000001",
                                "pmcid": "PMC10700001",
                                "doi": "10.1000/epmc.lite",
                                "title": "Lite Mode Paper",
                                "authorString": "Joel W, van der Waals J, AlphaFold Team, Varadarajan S.",
                                "journalTitle": "Briefings",
                                "journalIssn": "1467-5463",
                                "pubYear": "2024",
                                "inPMC": "Y",
                                "isOpenAccess": "Y",
                                "citedByCount": 12,
                            }
                        ]
                    }
                },
            ),
            _FakeResponse(
                200,
                {
                    "resultList": {
                        "result": [
                            {
                                "id": "38000001",
                                "source": "MED",
                                "title": "Lite Mode Paper",
                                "authorList": {"author": [{"fullName": "William Joel"}]},
                                "abstractText": "Full core abstract.",
                            }
                        ]
                    }
                },
            ),
        ]
    )
    src = EuropePMCSearcher(registry=_zero_registry(), session=session)
    papers = src.search("graph neural networks", limit=5)
    assert session.calls[0]["params"]["resultType"] == "lite"
    assert len(papers) == 1
    p = papers[0]
    assert p.authors == ["Joel, W", "van der Waals, J", "AlphaFold Team", "Varadarajan, S"]
    assert author_surname(p.authors[0]) == "joel"
    assert p.biblio.issn == ("1467-5463",)
    assert p.pdf_url == "https://europepmc.org/articles/PMC10700001?pdf=render"

    # get_paper_by_id preserves resultType=core for cite fidelity.
    by_id = src.get_paper_by_id("PMID:38000001")
    assert by_id is not None
    assert session.calls[1]["params"]["resultType"] == "core"
    assert by_id.authors == ["William Joel"]
    assert by_id.abstract == "Full core abstract."


def test_europepmc_handles_null_json_fields():
    session = _RecordingSession(
        [
            _FakeResponse(200, {"resultList": None}),
            _FakeResponse(
                200,
                {
                    "resultList": {
                        "result": [
                            {
                                "id": "123",
                                "source": "MED",
                                "title": "Null Containers",
                                "authorList": None,
                                "fullTextUrlList": None,
                                "keywordList": None,
                            }
                        ]
                    }
                },
            ),
        ]
    )
    src = EuropePMCSearcher(registry=_zero_registry(), session=session)
    assert src.search("q", limit=5) == []
    papers = src.search("q", limit=5)
    assert len(papers) == 1
    assert papers[0].authors == []


def test_core_searcher_retries_ssl_and_connection_errors():
    session = _RecordingSession(
        [
            requests.exceptions.SSLError("EOF occurred in violation of protocol"),
            requests.exceptions.ConnectionError("reset"),
            _FakeResponse(200, {"results": [{"id": 7, "title": "Recovered CORE Paper"}]}),
        ]
    )
    src = CORESearcher(api_key="test-key", registry=_zero_registry(), session=session)
    slept: list[float] = []
    src.sleep = slept.append
    papers = src.search("gnn", limit=1)
    assert [p.title for p in papers] == ["Recovered CORE Paper"]
    assert len(session.calls) == 3
    assert len(slept) == 2


def test_timed_out_worker_does_not_delay_process_exit():
    """Exercise interpreter shutdown, not just the time taken by asyncio.run."""
    import subprocess
    import sys
    from pathlib import Path

    snippet = """
import threading
from paperx.sources import search_all_sync

class Slow:
    name = "arxiv"
    def search(self, query, *, limit):
        started.set()
        threading.Event().wait(30)
        return []

started = threading.Event()
result = search_all_sync("q", [Slow()], timeout=0.25)
assert started.is_set()
assert result.health["arxiv"].kind == "timeout"
"""
    proc = subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=Path(__file__).resolve().parents[1],
        timeout=10,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_cancelled_queued_search_never_runs_and_other_providers_are_isolated(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from paperx.core.model import Paper
    from paperx.sources import search_all, workers

    monkeypatch.setitem(workers._PROVIDERS, "arxiv", workers._Workers(1))
    blocked = threading.Event()
    release = threading.Event()
    calls = []

    def slow(query, **kwargs):
        calls.append(query)
        blocked.set()
        release.wait(5)
        return []

    async def run():
        source = SimpleNamespace(name="arxiv", search=slow)
        fast = SimpleNamespace(name="crossref", search=lambda *a, **kw: [Paper(title="ok", source="crossref")])
        first = asyncio.create_task(search_all("first", [source], timeout=3))
        try:
            assert await asyncio.to_thread(blocked.wait, 2)
            result = await search_all("expired", [source, fast], timeout=0.1)
            assert result.health["arxiv"].kind == "timeout"
            assert [p.title for p in result.papers] == ["ok"]
            assert not workers._PROVIDERS["arxiv"].pending
        finally:
            release.set()
            await first
        result = await search_all("last", [source], timeout=1)
        assert result.ok
        assert calls == ["first", "last"]

    asyncio.run(run())
