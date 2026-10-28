"""Rate limiting: the guarantee is spacing, not concurrency."""

from __future__ import annotations

import threading
import time

import pytest

from paperx.core.config import Settings
from paperx.core.ratelimit import (
    DEFAULT_INTERVAL,
    GateTimeout,
    RateLimiter,
    RateLimiterRegistry,
    backoff_delay,
    host_of,
)


class FakeClock:
    """Deterministic monotonic clock; sleep advances it instead of waiting."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_limiter(interval: float = 3.0) -> tuple[RateLimiter, FakeClock]:
    clock = FakeClock()
    return RateLimiter(interval, clock=clock.time, sleep=clock.sleep), clock


class TestSpacing:
    def test_first_call_does_not_sleep(self):
        limiter, clock = make_limiter()
        limiter.run_sync(lambda: "ok")
        assert clock.sleeps == []

    def test_second_call_waits_full_interval(self):
        limiter, clock = make_limiter(3.0)
        limiter.run_sync(lambda: None)
        limiter.run_sync(lambda: None)
        assert clock.sleeps == [3.0]

    def test_partial_elapsed_only_sleeps_remainder(self):
        limiter, clock = make_limiter(3.0)
        limiter.run_sync(lambda: None)
        clock.now += 2.0
        limiter.run_sync(lambda: None)
        assert clock.sleeps == [1.0]

    def test_no_sleep_after_interval_elapsed(self):
        limiter, clock = make_limiter(3.0)
        limiter.run_sync(lambda: None)
        clock.now += 10.0
        limiter.run_sync(lambda: None)
        assert clock.sleeps == []

    def test_seconds_until_next_slot_advisory(self):
        limiter, clock = make_limiter(3.0)
        assert limiter.seconds_until_next_slot() == 0.0
        limiter.run_sync(lambda: None)
        assert limiter.seconds_until_next_slot() == 3.0
        clock.now += 1.0
        assert limiter.seconds_until_next_slot() == 2.0


class TestGateTimeout:
    def test_timeout_raises_without_running_operation(self):
        limiter, _ = make_limiter()
        ran = []
        limiter._lock.acquire()  # simulate a caller holding the gate
        try:
            with pytest.raises(GateTimeout):
                limiter.run_sync(lambda: ran.append(1), timeout=0.01)
        finally:
            limiter._lock.release()
        assert ran == [], "operation must not run when the gate times out"

    def test_timeout_bounds_interval_sleep_too(self):
        """A free lock with an outstanding interval used to sleep past the timeout.

        'timeout' was only passed to 'lock.acquire', so a 5s interval with
        timeout=0.1 still slept the full 5 seconds and succeeded. The budget
        must cover the spacing wait as well, and a timed-out caller must not
        consume a slot.
        """
        limiter, clock = make_limiter(5.0)
        limiter.run_sync(lambda: None)  # last_started = 0
        clock.now += 0.1
        with pytest.raises(GateTimeout):
            limiter.run_sync(lambda: None, timeout=0.5)
        assert clock.sleeps == [], "timed-out caller must not sleep or consume a slot"
        assert limiter.seconds_until_next_slot() > 4.0

    def test_ample_timeout_sleeps_the_remainder(self):
        limiter, clock = make_limiter(5.0)
        limiter.run_sync(lambda: None)
        clock.now += 0.1
        limiter.run_sync(lambda: None, timeout=10.0)
        assert clock.sleeps == [4.9]

    def test_lock_released_after_operation_error(self):
        limiter, _ = make_limiter()

        def boom():
            raise ValueError("nope")

        with pytest.raises(ValueError):
            limiter.run_sync(boom)
        assert not limiter._lock.locked()
        limiter.run_sync(lambda: None)  # still usable


class TestRegistry:
    def test_same_host_same_limiter(self):
        settings = Settings.resolve(".")
        registry = RateLimiterRegistry(settings)
        a = registry.for_url("https://api.crossref.org/works")
        b = registry.for_url("https://api.crossref.org/works?x=1")
        assert a is b, "one gate per host, not per call"

    def test_different_hosts_differ(self):
        registry = RateLimiterRegistry(Settings.resolve("."))
        assert registry.for_url("https://export.arxiv.org/api") is not registry.for_url(
            "https://api.crossref.org/works"
        )

    def test_interval_from_settings(self):
        registry = RateLimiterRegistry(Settings.resolve("."))
        assert registry.for_url("https://export.arxiv.org/api").interval == 3.0
        assert registry.for_url("https://api.openalex.org/works").interval == 0.2

    def test_unknown_host_gets_default(self):
        registry = RateLimiterRegistry(Settings.resolve("."))
        assert registry.for_url("https://example.invalid/x").interval == DEFAULT_INTERVAL

    def test_host_of_variants(self):
        assert host_of("https://export.arxiv.org/api/query") == "export.arxiv.org"
        assert host_of("export.arxiv.org") == "export.arxiv.org"
        assert host_of("http://a.b/c") == "a.b"


class TestSharedGate:
    def test_concurrent_threads_are_serialized(self):
        """Two threads must not both see an empty gate."""
        limiter = RateLimiter(0.05)
        order: list[int] = []

        def worker(index: int) -> None:
            with limiter.slot():
                order.append(index)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(order) == 4


class TestBackoff:
    def test_exponential(self):
        assert backoff_delay(0, initial=2.0) == 2.0
        assert backoff_delay(1, initial=2.0) == 4.0
        assert backoff_delay(2, initial=2.0) == 8.0

    def test_capped(self):
        assert backoff_delay(20, initial=2.0, maximum=30.0) == 30.0

    def test_retry_after_wins_when_larger(self):
        assert backoff_delay(0, initial=2.0, retry_after=10.0) == 10.0

    def test_retry_after_capped(self):
        """A hostile Retry-After must not park the process for hours."""
        assert backoff_delay(0, initial=2.0, maximum=30.0, retry_after=99999.0) == 30.0

    def test_retry_after_ignored_when_smaller(self):
        assert backoff_delay(3, initial=2.0, retry_after=1.0) == 16.0
