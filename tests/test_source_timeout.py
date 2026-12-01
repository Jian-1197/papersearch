"""Tests for per-source request budgets, cancellation, and search ERR summaries."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest
import requests

from paperx.cli import app, commands
from paperx.cli.output import EXIT_OK
from paperx.core.config import Settings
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
        self.headers: dict[str, str] = {}

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: float = 30.0, **kwargs: Any):
        self.timeouts.append(timeout)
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


def test_search_table_renders_err_while_json_keeps_int_per_source(monkeypatch, capsys):
    def fake_search(query, sources, **kwargs):
        return SearchResult(
            papers=[],
            per_source={"arxiv": 2, "europepmc": 0},
            errors={"europepmc": "timeout: exceeded the 25.0s per-source budget"},
            query=query,
        )

    monkeypatch.setattr(commands, "search_all_sync", fake_search)

    assert app.main(["search", "gnn", "-s", "arxiv,europepmc"]) == EXIT_OK
    captured = capsys.readouterr()
    assert "arxiv:2, europepmc:ERR  (1 failed)" in captured.out
    assert "warning: europepmc: timeout" in captured.err

    assert app.main(["--json", "search", "gnn", "-s", "arxiv,europepmc"]) == EXIT_OK
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["per_source"] == {"arxiv": 2, "europepmc": 0}
    assert "europepmc" in json_out["errors"]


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
