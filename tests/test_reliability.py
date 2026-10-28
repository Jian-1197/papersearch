"""Regression tests for the pacing, retry-classification and layering fixes.

Every test here is offline and single-process: injected sessions, injected
clocks, no sockets, no subprocesses. The previous attempt at this work ended
with a machine reboot while a real multi-process file-lock test was running,
so anything that spawns processes is deliberately out of scope here.
"""

from __future__ import annotations

import io
import sys
from typing import Any, Optional

import pytest
import requests

from paperx.core.http import (
    LONG_RETRY_AFTER,
    QuotaExhausted,
    classify_rate_limit,
    quota_reset,
    retry_after,
)
from paperx.core.ratelimit import RateLimiterRegistry, backoff_delay, default_registry


# --------------------------------------------------------------- helpers


class FakeResponse:
    """The smallest thing _get_retrying actually touches."""

    def __init__(self, status: int, headers: Optional[dict[str, str]] = None,
                 body: bytes = b"{}") -> None:
        self.status_code = status
        self.headers = headers or {}
        self.content = body
        self.text = body.decode("utf-8", "replace")

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def json(self) -> Any:
        return {}


class FakeSession:
    """Replays a fixed list of responses; records nothing but the calls."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[str] = []
        self.headers: dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append(url)
        if not self._responses:
            raise AssertionError(f"unexpected extra request to {url}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_source(responses: list[Any], **kwargs: Any):
    from paperx.sources.base import BaseSource

    class Dummy(BaseSource):
        name = "dummy"
        BASE_URL = "https://api.example.org/works"

    registry = RateLimiterRegistry()
    source = Dummy(registry=registry, session=FakeSession(responses), **kwargs)
    source.sleep = lambda seconds: None  # never wait in tests
    return source


# --------------------------------------------------------------- backoff


class TestBackoffJitter:
    def test_no_jitter_is_deterministic(self):
        assert backoff_delay(0, initial=10.0) == 10.0
        assert backoff_delay(2, initial=1.0, maximum=8.0) == 4.0

    def test_jitter_stays_within_bounds(self):
        values = [backoff_delay(3, initial=1.0, maximum=30.0, jitter=0.2)
                  for _ in range(100)]
        assert all(6.4 <= value <= 8.0 for value in values), f"{min(values)}..{max(values)}"

    def test_jitter_actually_varies(self):
        values = {backoff_delay(1, initial=1.0, jitter=0.2) for _ in range(30)}
        assert len(values) > 1, "jitter produced a constant delay"

    def test_retry_after_still_wins_over_jitter(self):
        for _ in range(20):
            assert backoff_delay(0, initial=1.0, retry_after=5.0, jitter=0.5) == 5.0

    def test_backoff_is_capped(self):
        assert backoff_delay(20, initial=2.0, maximum=30.0, jitter=0.2) <= 30.0


# ------------------------------------------------------- 429 classification


class TestRateLimitClassification:
    def test_bare_429_is_transient(self):
        assert classify_rate_limit(FakeResponse(429)) is None

    def test_zero_remaining_alone_proves_nothing(self):
        response = FakeResponse(429, {"X-RateLimit-Remaining": "0"})
        assert classify_rate_limit(response) is None

    def test_reset_header_means_quota_exhausted(self):
        response = FakeResponse(429, {"X-RateLimit-Reset": "3600"})
        error = classify_rate_limit(response)
        assert isinstance(error, QuotaExhausted)
        assert error.reset_in == 3600.0

    def test_short_retry_after_is_transient(self):
        assert classify_rate_limit(FakeResponse(429, {"Retry-After": "2"})) is None

    def test_long_retry_after_means_quota_exhausted(self):
        response = FakeResponse(429, {"Retry-After": str(int(LONG_RETRY_AFTER) + 1)})
        assert isinstance(classify_rate_limit(response), QuotaExhausted)

    def test_unparseable_reset_is_ignored(self):
        assert quota_reset(FakeResponse(429, {"X-RateLimit-Reset": "soon"})) is None

    def test_retry_after_parsing(self):
        assert retry_after(FakeResponse(429, {"Retry-After": "1.5"})) == 1.5
        assert retry_after(FakeResponse(429, {"Retry-After": "0"})) is None
        assert retry_after(FakeResponse(429, {"Retry-After": "-3"})) is None
        assert retry_after(FakeResponse(429, {"Retry-After": "Wed, 21 Oct"})) is None


# ---------------------------------------------------- retrying integration


class TestRetryingPath:
    def test_quota_exhausted_is_not_retried(self):
        source = make_source([FakeResponse(429, {"X-RateLimit-Reset": "3600"})])
        with pytest.raises(QuotaExhausted):
            source._get_retrying()
        assert len(source.session.calls) == 1, "must not retry a spent quota"

    def test_transient_429_retries_and_succeeds(self):
        source = make_source([FakeResponse(429), FakeResponse(200)])
        assert source._get_retrying().status_code == 200
        assert len(source.session.calls) == 2

    def test_retry_after_is_honoured(self):
        slept: list[float] = []
        source = make_source([FakeResponse(429, {"Retry-After": "3"}), FakeResponse(200)])
        source.sleep = slept.append
        source._get_retrying()
        assert slept and slept[0] >= 3.0, slept

    def test_5xx_still_retries(self):
        source = make_source([FakeResponse(503), FakeResponse(200)])
        assert source._get_retrying().status_code == 200


# --------------------------------------------------------- shared registry


class TestSharedRegistry:
    def test_arxiv_hosts_share_one_gate(self):
        registry = RateLimiterRegistry()
        assert registry.for_host("export.arxiv.org") is registry.for_host("arxiv.org")
        assert registry.for_url("https://arxiv.org/pdf/1706.03762") is registry.for_host("arxiv.org")

    def test_arxiv_gate_keeps_three_second_spacing(self):
        registry = RateLimiterRegistry()
        assert registry.for_host("arxiv.org").interval == 3.0

    def test_arxiv_merge_does_not_swallow_other_hosts(self):
        registry = RateLimiterRegistry()
        assert registry.for_host("api.openalex.org") is not registry.for_host("arxiv.org")

    def test_default_registry_is_a_singleton(self):
        assert default_registry() is default_registry()


# ------------------------------------------------------------ layering


class TestLayering:
    def test_fetch_does_not_import_sources(self):
        import subprocess as _  # noqa: F401  - see note below
        import sys

        for name in list(sys.modules):
            if name.startswith("paperx."):
                del sys.modules[name]
        import paperx.fetch  # noqa: F401

        loaded = [name for name in sys.modules if name.startswith("paperx.sources")]
        assert not loaded, f"fetch must not import sources, got {loaded}"

    def test_core_http_is_dependency_free(self):
        """core.http must not import a third-party package.

        Asserted against the module's own imports rather than sys.modules:
        pytest itself has already imported 'requests', so a sys.modules check
        in-process would test pytest's imports, and spawning a clean
        interpreter is refused by this host's sandbox.
        """
        import ast
        from pathlib import Path

        import paperx.core.http as http_module

        source = Path(http_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        third_party = imported - sys.stdlib_module_names - {"paperx"}
        assert not third_party, f"core.http imports third-party modules: {sorted(third_party)}"
