"""One rate limiter for every host.

Upstream had two, unaware of each other:

* arxiv-mcp-server: 'ArxivRateLimiter' with a threading.Lock, separate sync and
  async entry points sharing one gate, an advisory 'seconds_until_next_slot',
  and a GateTimeout that fails *before* calling the operation so spacing is
  never violated. This is the good one.
* paper-search-mcp: a class-level Lock plus a hard-coded sleep, per connector.

Running both at once silently doubles the request rate to arxiv.org, which is
the single most likely way to get the IP blocked. So the arxiv-mcp-server
design is kept and generalised to 'per host', and the per-connector locks are
dropped.

The async path never busy-waits on a lock: it sleeps for exactly the remaining
interval. The upstream loop polled every 10ms, which is correct but wasteful
when a 3s arXiv gate is held.
"""

from __future__ import annotations

import random
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator, Optional
from urllib.parse import urlsplit

from .config import DEFAULT_INTERVAL, Settings

#: Process-wide shared registry. The lock plus the lazy global live here (in
#: core, importable by every layer) rather than in sources.base, because the
#: fetch layer needs the *same* registry to pace its downloads without
#: importing the search layer -- a layering rule both upstream projects
#: violated by each keeping their own pacer.
_registry_lock = threading.Lock()
_shared_registry: Optional["RateLimiterRegistry"] = None


def default_registry() -> "RateLimiterRegistry":
    """The process-wide limiter registry, created on first use.

    It must be *shared*, not per caller: 'acm' and 'crossref' hit the same
    host, and fetch's downloads hit arxiv.org while search's arXiv connector
    does -- one process, one set of host gates.
    """
    global _shared_registry
    with _registry_lock:
        if _shared_registry is None:
            _shared_registry = RateLimiterRegistry()
        return _shared_registry


def set_default_registry(registry: Optional["RateLimiterRegistry"]) -> None:
    """Replace the shared registry (tests, CLI overrides)."""
    global _shared_registry
    with _registry_lock:
        _shared_registry = registry


class GateTimeout(Exception):
    """Raised when the gate could not be acquired in time.

    Deliberately raised *before* the operation runs, so a timed-out caller
    cannot slip an extra request past the rate limit.
    """


def host_of(url: str) -> str:
    """Extract the host from a URL or pass a bare host through."""
    if "://" not in url:
        return url.split("/", 1)[0]
    try:
        return urlsplit(url).netloc or url
    except ValueError:
        return url


class RateLimiter:
    """Serialize and space requests to one host, sync and async.

    A single instance must serve both call styles, otherwise the two paths
    stop seeing each other's timestamps and the spacing guarantee is lost.
    """

    __slots__ = ("interval", "_lock", "_last_started", "_clock", "_sleep")

    def __init__(
        self,
        interval: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval = max(0.0, float(interval))
        self._lock = threading.Lock()
        self._last_started: Optional[float] = None
        self._clock = clock
        self._sleep = sleep

    def _remaining(self) -> float:
        if self._last_started is None:
            return 0.0
        return max(0.0, self.interval - (self._clock() - self._last_started))

    def seconds_until_next_slot(self) -> float:
        """Advisory delay before the next request; never acquires the lock."""
        return self._remaining()

    def acquire(self, timeout: Optional[float] = None) -> None:
        """Block until this caller may proceed.

        'timeout' bounds the *whole* call -- waiting for the lock and sleeping
        out the spacing interval alike. The previous version only passed it to
        'lock.acquire', so a 5-second interval with 'timeout=0.1' still slept
        the full 5 seconds and succeeded, contradicting the documented
        contract. The interval wait is checked against the remaining budget
        and the sleep is truncated to it; a caller that cannot get a full slot
        in time fails *before* consuming one.

        Raises:
            GateTimeout: if 'timeout' elapses first. Nothing is consumed.
        """
        if timeout is not None:
            deadline = self._clock() + timeout
            acquired = self._lock.acquire(blocking=True, timeout=timeout)
            if not acquired:
                raise GateTimeout(
                    f"could not acquire rate limiter gate within {timeout}s"
                )
            try:
                delay = self._remaining()
                if delay:
                    remaining_budget = deadline - self._clock()
                    if remaining_budget <= 0 or delay > remaining_budget:
                        raise GateTimeout(
                            f"could not honour the {self.interval}s spacing "
                            f"within the {timeout}s timeout"
                        )
                    self._sleep(delay)
                self._last_started = self._clock()
            except BaseException:
                self._lock.release()
                raise
            # NOTE: the caller owns the lock from here and must call release().
            return

        acquired = self._lock.acquire(blocking=True)
        if not acquired:  # pragma: no cover - blocking acquire never returns False
            raise GateTimeout("could not acquire rate limiter gate")
        try:
            delay = self._remaining()
            if delay:
                self._sleep(delay)
            self._last_started = self._clock()
        except BaseException:
            self._lock.release()
            raise
        # NOTE: the caller owns the lock from here and must call release().

    def release(self) -> None:
        self._lock.release()

    @contextmanager
    def slot(self, timeout: Optional[float] = None) -> Iterator[None]:
        """Context manager form of acquire/release."""
        self.acquire(timeout)
        try:
            yield
        finally:
            self.release()

    def run_sync(self, operation: Callable[[], "T"], timeout: Optional[float] = None) -> "T":
        with self.slot(timeout):
            return operation()


class RateLimiterRegistry:
    """Lazily creates one RateLimiter per host.

    Hosts, not sources: 'acm' and 'crossref' both hit api.crossref.org and must
    share a gate, which no per-connector design could express.
    """

    __slots__ = ("_settings", "_lock", "_limiters")

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings or Settings.resolve()
        self._lock = threading.Lock()
        self._limiters: dict[str, RateLimiter] = {}

    def for_url(self, url: str) -> RateLimiter:
        return self.for_host(host_of(url))

    def for_host(self, host: str) -> RateLimiter:
        # arXiv applies its one-request-per-3s policy across *all* its
        # endpoints (API and site alike, per its API terms), not per hostname.
        # The API host, the website and the export mirror must therefore
        # share one gate, or two paperx components would each pace
        # "correctly" while jointly violating the policy -- the same bug
        # shape as the acm/crossref shared host, one level up.
        if host in {"arxiv.org", "export.arxiv.org", "www.arxiv.org"}:
            host = "arxiv.org"
        with self._lock:
            limiter = self._limiters.get(host)
            if limiter is None:
                interval = self._settings.host_intervals.get(host, DEFAULT_INTERVAL)
                limiter = RateLimiter(interval)
                self._limiters[host] = limiter
            return limiter

    def intervals(self) -> dict[str, float]:
        """Snapshot of the intervals actually in use."""
        with self._lock:
            return {host: lim.interval for host, lim in self._limiters.items()}


def backoff_delay(
    attempt: int,
    *,
    initial: float = 2.0,
    maximum: float = 30.0,
    retry_after: Optional[float] = None,
    jitter: float = 0.0,
) -> float:
    """Exponential backoff, honouring an upstream Retry-After.

    'attempt' is zero-based. Mirrors arxiv-mcp-server's policy: Retry-After
    wins when it is larger, but is capped at 'maximum' so a hostile header
    cannot park the process for hours.

    'jitter' in [0, 1) randomises the delay downwards so that several
    threads throttled at the same instant do not all retry at the same
    instant -- without it, a shared 429 turns into a synchronized
    thundering herd on the next round.
    """
    base = min(maximum, initial * (2 ** max(0, attempt)))
    if jitter > 0:
        base = random.uniform(base * (1.0 - min(jitter, 0.99)), base)
    if retry_after is not None and retry_after > 0:
        return min(maximum, max(base, retry_after))
    return base
