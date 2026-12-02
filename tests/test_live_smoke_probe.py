"""Offline regression tests for live smoke test probing and skip behavior."""

from __future__ import annotations

import pytest
import requests

from paperx.core.http import QuotaExhausted, SourceCooldown
from paperx.sources.arxiv import ArxivSearcher
from tests import test_live_smoke


class _FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class _FakeSearcher:
    def __init__(self, *, result=None, exc: BaseException | None = None) -> None:
        self.result = [] if result is None else result
        self.exc = exc
        self.calls: list[tuple[str, int]] = []

    def search(self, query: str, *, limit: int = 10):
        self.calls.append((query, limit))
        if self.exc is not None:
            raise self.exc
        return self.result


class _FakeCache:
    def __init__(self) -> None:
        self._store: dict[str, object] = {}

    def get(self, key: str, default=None):
        return self._store.get(key, default)

    def set(self, key: str, value) -> None:
        self._store[key] = value


def test_probe_empty_recall_does_not_skip():
    """Upstream returning 200 with zero hits is a recall signal, not an outage."""
    searcher = _FakeSearcher(result=[])
    assert test_live_smoke._probe(searcher, "arXiv API", query="all:paperxprobe1234") == ""
    assert searcher.calls == [("all:paperxprobe1234", 1)]


@pytest.mark.parametrize(
    "exc",
    [
        requests.HTTPError("arxiv search failed: HTTP 403", response=_FakeResponse(403)),
        requests.RequestException("arxiv search failed: HTTP 403"),
        requests.HTTPError("HTTP 429", response=_FakeResponse(429)),
        requests.HTTPError("HTTP 503", response=_FakeResponse(503)),
        requests.Timeout("read timed out"),
        requests.ConnectionError("dns failure"),
        QuotaExhausted("quota exhausted", reset_in=120.0),
        SourceCooldown(
            "skipped: HTTP 403 repeated 2 times; cooling down for 10m",
            status_code=403,
            retry_after=600.0,
            failures=2,
        ),
    ],
)
def test_probe_reports_environment_outages(exc: BaseException):
    searcher = _FakeSearcher(exc=exc)
    reason = test_live_smoke._probe(searcher, "arXiv API")
    assert reason.startswith("arXiv API unreachable: ")
    assert str(exc) in reason


@pytest.mark.parametrize(
    "exc",
    [
        requests.HTTPError("arxiv search failed: HTTP 400", response=_FakeResponse(400)),
        requests.RequestException("arxiv search failed: HTTP 400"),
        requests.HTTPError("HTTP 404", response=_FakeResponse(404)),
        requests.RequestException("arxiv search failed: HTTP 406"),
        requests.exceptions.JSONDecodeError("Expecting value", "", 0),
        ValueError("bad xml payload"),
    ],
)
def test_probe_does_not_swallow_non_outage_or_4xx_query_errors(exc: BaseException):
    """Client/query 4xx errors (except 403/429) and parse bugs must fail loudly."""
    searcher = _FakeSearcher(exc=exc)
    with pytest.raises(type(exc)):
        test_live_smoke._probe(searcher, "arXiv API")


def test_ensure_reachable_tracks_skip_streak_warns_and_resets(monkeypatch):
    cache = _FakeCache()
    failing = _FakeSearcher(exc=requests.RequestException("HTTP 403"))

    with pytest.raises(pytest.skip.Exception, match=r"HTTP 403 \(skip #1\)"):
        test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=1000.0)

    with pytest.raises(pytest.skip.Exception, match=r"HTTP 403 \(skip #2, 5m elapsed\)"):
        test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=1300.0)

    for step in (3, 4):
        with pytest.raises(pytest.skip.Exception, match=rf"skip #{step}"):
            test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=1300.0 + step)

    with pytest.warns(UserWarning, match="skipped 5 consecutive runs"):
        with pytest.raises(pytest.skip.Exception, match=r"skip #5"):
            test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=1600.0)

    # Recovery clears the streak.
    test_live_smoke._ensure_reachable(_FakeSearcher(result=[]), "arXiv API", cache=cache, now=1700.0)
    assert test_live_smoke._read_skip_state(cache) == {}

    # Optional CI streak limit fails instead of skipping silently.
    monkeypatch.setenv("PAPERX_LIVE_MAX_SKIP_STREAK", "2")
    with pytest.raises(pytest.skip.Exception, match=r"skip #1"):
        test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=2000.0)
    with pytest.raises(pytest.fail.Exception, match="skipped 2 consecutive runs"):
        test_live_smoke._ensure_reachable(failing, "arXiv API", cache=cache, now=2060.0)


def test_arxiv_probe_query_stays_single_request():
    """The structured arXiv probe query avoids the two-step phrase/AND fallback."""
    assert ArxivSearcher._build_search_queries("all:paperxprobedeadbeef") == (
        "all:paperxprobedeadbeef",
    )
