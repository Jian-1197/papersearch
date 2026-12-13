"""Regression tests for the pacing, retry-classification and layering fixes.

Every test here is offline and single-process: injected sessions, injected
clocks, no sockets, no subprocesses. The previous attempt at this work ended
with a machine reboot while a real multi-process file-lock test was running,
so anything that spawns processes is deliberately out of scope here.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional

import pytest
import requests

from paperx.core.http import (
    LONG_RETRY_AFTER,
    QuotaExhausted,
    classify_rate_limit,
    classify_source_error,
    quota_reset,
    retry_after,
)
from paperx.core.quota import HTTP_4XX_COOLDOWN_SECONDS, MAX_QUOTA_TTL_SECONDS, QuotaCache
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

        saved = {name: mod for name, mod in sys.modules.items() if name == "paperx" or name.startswith("paperx.")}
        try:
            for name in list(saved):
                del sys.modules[name]
            import paperx.fetch  # noqa: F401

            loaded = [name for name in sys.modules if name.startswith("paperx.sources")]
            assert not loaded, f"fetch must not import sources, got {loaded}"
        finally:
            for name in list(sys.modules):
                if name == "paperx" or name.startswith("paperx."):
                    del sys.modules[name]
            sys.modules.update(saved)

    def test_core_http_is_dependency_free(self):
        """core.http must not import a third-party package.

        Asserted against the module's own imports rather than sys.modules:
        pytest itself has already imported 'requests', so a sys.modules check
        in-process would test pytest's imports, and spawning a clean
        interpreter is refused by this host's sandbox.
        """
        import ast
        from pathlib import Path

        import paperx.core.health as health_module
        import paperx.core.http as http_module

        for mod_name, module in (("core.http", http_module), ("core.health", health_module)):
            source = Path(module.__file__).read_text(encoding="utf-8")
            tree = ast.parse(source)
            imported: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported.add(node.module.split(".")[0])
            third_party = imported - sys.stdlib_module_names - {"paperx"}
            assert not third_party, f"{mod_name} imports third-party modules: {sorted(third_party)}"


class TestSourceErrorClassificationAndQuotaCache:
    def test_epoch_reset_header_is_converted_to_remaining_seconds(self, monkeypatch):
        monkeypatch.setattr("paperx.core.http.time.time", lambda: 1_700_000_000.0)
        resp = FakeResponse(429, {"X-RateLimit-Reset": "1700003600"})
        reset = quota_reset(resp)
        assert reset == 3600.0
        err = classify_rate_limit(resp)
        assert isinstance(err, QuotaExhausted)
        assert err.reset_in == 3600.0

    def test_classify_source_error_covers_all_kinds(self):
        assert classify_source_error(
            QuotaExhausted("quota exhausted; server says it resets in 1800s", reset_in=1800)
        ) == {
            "kind": "quota",
            "message": "QuotaExhausted: quota exhausted; server says it resets in 1800s",
            "retry_after": 1800,
        }
        assert classify_source_error(requests.Timeout("read timed out"))["kind"] == "timeout"
        assert classify_source_error(requests.exceptions.SSLError("UNEXPECTED_EOF"))["kind"] == "network"

        http_400 = requests.HTTPError("bad request", response=FakeResponse(400))
        http_503 = requests.HTTPError("unavailable", response=FakeResponse(503))
        assert classify_source_error(http_400)["kind"] == "http_4xx"
        assert classify_source_error(http_400)["status_code"] == 400
        assert classify_source_error(http_503)["kind"] == "http_5xx"
        assert classify_source_error(http_503)["status_code"] == 503

        # String-only fallbacks for custom connector exceptions (OpenReviewError / ArxivSearcher).
        assert classify_source_error(message="OpenReviewError: OpenReview request timed out")["kind"] == "timeout"
        assert classify_source_error(message="OpenReviewError: OpenReview network request failed")["kind"] == "network"
        assert classify_source_error(message="OpenReviewError: OpenReview API returned HTTP 503")["kind"] == "http_5xx"
        assert classify_source_error(message="RequestException: arxiv search failed: HTTP 406")["kind"] == "http_4xx"
        assert classify_source_error(message="RuntimeError: unexpected boom")["kind"] == "unknown"

    def test_injected_session_is_isolated_from_on_disk_quota_cache(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        QuotaCache().record("dummy", 3600.0, reason="preexisting")
        source = make_source([FakeResponse(200)])
        assert source._quota_cache is None
        assert source._get_retrying().status_code == 200

    def test_quota_cache_skips_second_call_respects_scope_and_caps_ttl(self, tmp_path: Path):
        now = [1000.0]
        cache = QuotaCache(tmp_path / "quota.json", clock=lambda: now[0])
        from paperx.sources.base import BaseSource

        class Dummy(BaseSource):
            name = "openalex"
            BASE_URL = "https://api.openalex.org/works"

            def __init__(self, session, api_key=""):
                self.api_key = api_key
                super().__init__(registry=_zero_registry(), session=session)
                self._quota_cache = cache

        first_session = FakeSession([FakeResponse(429, {"X-RateLimit-Reset": "17520"})])
        src1 = Dummy(first_session)
        with pytest.raises(QuotaExhausted) as exc1:
            src1._get_retrying()
        assert exc1.value.skipped is False
        assert len(first_session.calls) == 1

        # Second call inside the window must not hit the network.
        second_session = FakeSession([])
        src2 = Dummy(second_session)
        with pytest.raises(QuotaExhausted) as exc2:
            src2._get_retrying()
        assert exc2.value.skipped is True
        assert str(exc2.value) == "skipped: quota resets in 4h52m"
        assert second_session.calls == []

        # Changing credentials/scope invalidates the cached cooldown automatically.
        third_session = FakeSession([FakeResponse(200)])
        src3 = Dummy(third_session, api_key="paid-key")
        assert src3._get_retrying().status_code == 200
        assert len(third_session.calls) == 1

        # Excessively large reset values are clamped to MAX_QUOTA_TTL_SECONDS.
        cache.record("core", 99_999_999.0)
        active = cache.active("core")
        assert active is not None and active[0] <= MAX_QUOTA_TTL_SECONDS

        # Clearing a single source or all sources removes entries cleanly.
        assert cache.clear("openalex") is True
        assert cache.clear("openalex") is False
        assert cache.active("openalex") is None
        assert cache.clear() is True
        assert not (tmp_path / "quota.json").exists()

    def test_search_all_and_cli_config_unset_quota(self, tmp_path: Path, monkeypatch, capsys):
        from paperx.cli import app
        from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK
        from paperx.sources import search_all_sync
        from paperx.sources.openalex import OpenAlexSearcher

        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        QuotaCache().record("openalex", 3600.0, reason="quota exhausted", scope=OpenAlexSearcher(registry=_zero_registry(), session=FakeSession([]))._quota_scope())

        # Verify OpenAlexSearcher with explicit quota cache skips without touching session.
        oa = OpenAlexSearcher(registry=_zero_registry(), session=FakeSession([]))
        oa._quota_cache = QuotaCache()
        res = search_all_sync("transformers", [oa])
        assert res.errors == {"openalex": "skipped: quota resets in 1h"}
        assert res.source_status["openalex"]["kind"] == "quota"
        assert res.source_status["openalex"]["skipped"] is True

        # CLI `config unset openalex_quota` clears it cleanly.
        assert app.main(["config", "unset", "openalex_quota"]) == EXIT_OK
        assert QuotaCache().active("openalex") is None
        assert app.main(["config", "unset", "quota"]) == EXIT_NOT_FOUND
        capsys.readouterr()

    def test_openalex_relation_error_sets_structured_kind(self):
        from paperx.sources.openalex import OpenAlexSearcher
        from paperx.sources.openalex_relations import OpenAlexRelationError, related_works

        oa_404 = OpenAlexSearcher(registry=_zero_registry(), session=FakeSession([FakeResponse(404)]))
        with pytest.raises(OpenAlexRelationError) as exc_404:
            related_works(oa_404, "10.1234/missing", "cites")
        assert exc_404.value.kind == "not_found"

        oa_429 = OpenAlexSearcher(
            registry=_zero_registry(),
            session=FakeSession([FakeResponse(429, {"X-RateLimit-Reset": "3600"})]),
        )
        with pytest.raises(OpenAlexRelationError) as exc_429:
            related_works(oa_429, "10.1234/quota", "cites")
        assert exc_429.value.kind == "quota"

    def test_repeated_403_triggers_short_cooldown_and_recovers(self, tmp_path: Path, monkeypatch):
        from paperx.cli.renderers import _format_unavailable_reason
        from paperx.sources import search_all_sync
        from paperx.sources.arxiv import ArxivSearcher

        now = [1000.0]
        cache = QuotaCache(tmp_path / "quota.json", clock=lambda: now[0])
        atom_ok = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v7</id>
    <title>Attention Is All You Need</title>
    <summary>Abstract</summary>
    <published>2017-06-12T00:00:00Z</published>
    <updated>2017-06-12T00:00:00Z</updated>
    <author><name>Ashish Vaswani</name></author>
    <category term="cs.CL"/>
  </entry>
</feed>"""

        def _make_arxiv(responses: list[Any]) -> ArxivSearcher:
            src = ArxivSearcher(registry=_zero_registry(), session=FakeSession(responses))
            src.sleep = lambda _s: None
            src._quota_cache = cache
            return src

        # Failure #1 and #2 hit network; failure #2 activates the 10-minute cooldown.
        s1 = FakeSession([FakeResponse(403)])
        ax1 = ArxivSearcher(registry=_zero_registry(), session=s1)
        ax1._quota_cache = cache
        with pytest.raises(requests.HTTPError) as err1:
            ax1.search("quantum", limit=1)
        assert err1.value.response.status_code == 403
        assert len(s1.calls) == 1
        assert cache.active_cooldown("arxiv", scope=ax1._quota_scope()) is None

        s2 = FakeSession([FakeResponse(403)])
        ax2 = ArxivSearcher(registry=_zero_registry(), session=s2)
        ax2._quota_cache = cache
        with pytest.raises(requests.HTTPError):
            ax2.search("quantum", limit=1)
        assert len(s2.calls) == 1
        assert cache.active_cooldown("arxiv", scope=ax2._quota_scope()) is not None

        # Call #3 inside cooldown must not touch the network.
        s3 = FakeSession([])
        ax3 = ArxivSearcher(registry=_zero_registry(), session=s3)
        ax3._quota_cache = cache
        res = search_all_sync("quantum", [ax3])
        assert s3.calls == []
        assert res.errors["arxiv"] == "skipped: HTTP 403 repeated 2 times; cooling down for 10m"
        assert res.source_status["arxiv"] == {
            "kind": "http_4xx",
            "status_code": 403,
            "message": "skipped: HTTP 403 repeated 2 times; cooling down for 10m",
            "retry_after": int(HTTP_4XX_COOLDOWN_SECONDS),
            "skipped": True,
        }
        assert (
            _format_unavailable_reason(res.source_status["arxiv"], res.errors["arxiv"])
            == "HTTP 403, cooling down ~10m"
        )

        # Once expired, a successful response clears the cooldown state.
        now[0] += HTTP_4XX_COOLDOWN_SECONDS + 1.0
        ax4 = _make_arxiv([FakeResponse(200, body=atom_ok)])
        papers = ax4.search("all:attention", limit=1)
        assert len(papers) == 1
        assert cache.active_cooldown("arxiv", scope=ax4._quota_scope()) is None
        assert not (tmp_path / "quota.json").exists()

    def test_http_400_does_not_cooldown_and_quota_record_keeps_4xx_streak(self, tmp_path: Path):
        from paperx.sources.arxiv import ArxivSearcher

        now = [2000.0]
        cache = QuotaCache(tmp_path / "quota.json", clock=lambda: now[0])

        # HTTP 400 is a query error, not a host block: must never lock out the source.
        for _ in range(3):
            sess = FakeSession([FakeResponse(400)])
            ax = ArxivSearcher(registry=_zero_registry(), session=sess)
            ax._quota_cache = cache
            with pytest.raises(requests.HTTPError):
                ax.search("all:badquery", limit=1)
            assert len(sess.calls) == 1

        # One 403 builds streak=1; recording another source's quota keeps that streak intact.
        ax_403 = ArxivSearcher(registry=_zero_registry(), session=FakeSession([FakeResponse(403)]))
        ax_403._quota_cache = cache
        with pytest.raises(requests.HTTPError):
            ax_403.search("quantum", limit=1)
        cache.record("openalex", 3600.0, reason="quota exhausted")
        assert cache._read()["arxiv"]["failures"] == 1

        # Second 403 immediately activates cooldown because streak=1 was preserved.
        ax_403_2 = ArxivSearcher(registry=_zero_registry(), session=FakeSession([FakeResponse(403)]))
        ax_403_2._quota_cache = cache
        with pytest.raises(requests.HTTPError):
            ax_403_2.search("quantum", limit=1)
        assert cache.active_cooldown("arxiv", scope=ax_403_2._quota_scope()) is not None

        # Clearing arxiv cooldown leaves openalex quota untouched.
        assert cache.clear("arxiv") is True
        assert cache.active("openalex") is not None


def _zero_registry() -> RateLimiterRegistry:
    from paperx.core.config import Settings

    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)
