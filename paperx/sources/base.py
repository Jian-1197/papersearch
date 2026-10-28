"""Shared plumbing for the nine connectors.

Upstream paper-search-mcp gave every connector its own requests session, its own
copy of the User-Agent string, and -- for arXiv -- its own lock-based pacer. The
pacer is why this module exists: a per-connector lock cannot see that 'acm' and
'crossref' both call api.crossref.org, so searching both at once sent two
requests where the host allows one. Pacing now lives in core.ratelimit, keyed by
host; a connector only asks for a slot.

Three smaller things are unified here too:

* 'get_env' reads credentials the same way everywhere, and never *requires* one
  -- six of the nine sources work without a key.
* 'sleep' is an attribute rather than a bare 'time.sleep' call, so the retry
  paths can be exercised without real waits.
* there is no 'download_pdf' / 'read_paper'. Fetching bytes and parsing them are
  different layers with different failure modes; a search layer that can write
  to disk is exactly the coupling this project dropped on purpose.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Optional, Protocol, runtime_checkable

import requests

from .. import __version__
from ..core.env import get_env
from ..core.http import classify_rate_limit, retry_after
from ..core.model import Paper
from ..core.ratelimit import (
    RateLimiter,
    RateLimiterRegistry,
    backoff_delay,
    default_registry,
)

@runtime_checkable
class Source(Protocol):
    """What 'search_all' needs from a connector, and nothing more.

    Contract:

    * return at most 'limit' records;
    * return an empty list when the source answered and had no matches;
    * **raise** when the source could not answer at all.

    The last point is a deliberate break from upstream, where every connector
    returned [] for both "no results" and "the API is down". That made a dead
    service indistinguishable from a rare query, and 'SearchResult.errors'
    would have had nothing to report.
    """

    name: str

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]: ...


class BaseSource:
    """Shared session, rate limiter and request path.

    Subclasses set 'name' and 'BASE_URL' and implement 'search'. Every network
    call goes through '_get' so that no connector can accidentally bypass the
    host gate.
    """

    name: str = ""
    BASE_URL: str = ""
    USER_AGENT: str = f"paperx/{__version__}"
    ACCEPT: str = "application/json"
    DEFAULT_TIMEOUT: float = 30.0

    #: Retry policy shared by every connector that does not need a bespoke one.
    #: arXiv overrides the numbers because its API signals throttling in its own
    #: way; CORE overrides because it also has a key-fallback branch.
    MAX_ATTEMPTS: int = 3
    RETRYABLE_STATUS_CODES: frozenset[int] = frozenset((429, 500, 502, 503, 504))
    BACKOFF_INITIAL: float = 1.0
    BACKOFF_MAXIMUM: float = 8.0
    #: Downward jitter fraction for retry delays (0.2 = -20% .. 0).  Without
    #: it, several threads throttled by the same 429 sleep identical delays
    #: and retry in a synchronized herd, re-triggering the limit together.
    BACKOFF_JITTER: float = 0.2

    #: Indirection so tests can drive retry paths without real waits.
    sleep: Callable[[float], None] = staticmethod(time.sleep)

    def __init__(
        self,
        *,
        registry: Optional[RateLimiterRegistry] = None,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.registry = registry if registry is not None else default_registry()
        # Looked up once: 'for_url' hashes the URL every call otherwise, and a
        # connector only ever talks to one host per base URL.
        self._limiter: Optional[RateLimiter] = (
            self.registry.for_url(self.BASE_URL) if self.BASE_URL else None
        )
        self.session = session if session is not None else self._new_session()

    # -- construction -----------------------------------------------------

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": self.USER_AGENT, "Accept": self.ACCEPT})
        return session

    # -- request path -----------------------------------------------------

    @property
    def limiter(self) -> Optional[RateLimiter]:
        """The host gate this source uses. None only for URL-less sources."""
        return self._limiter

    def _get(
        self,
        url: Optional[str] = None,
        *,
        params: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        **kwargs: Any,
    ) -> requests.Response:
        """One rate-limited GET.

        The slot is held for exactly one request, never across a retry loop:
        a gate held while sleeping through a backoff would block every other
        caller of the same host for no benefit.
        """
        if self._limiter is None:
            raise RuntimeError(
                f"{type(self).__name__} has no BASE_URL, so its requests cannot be rate limited"
            )
        with self._limiter.slot():
            return self.session.get(
                self._resolve_url(url),
                params=params,
                headers=headers,
                timeout=self.DEFAULT_TIMEOUT if timeout is None else timeout,
                **kwargs,
            )

    def _resolve_url(self, url: Optional[str]) -> str:
        """Turn a connector's path into an absolute URL.

        Plain concatenation, not urljoin: urljoin treats a leading '/path' as
        absolute and would drop CORE's '/v3' segment, silently sending requests
        to the wrong endpoint.
        """
        if not url:
            return self.BASE_URL
        if url.startswith(("http://", "https://")):
            return url
        return f"{self.BASE_URL.rstrip('/')}/{url.lstrip('/')}"

    def _get_retrying(
        self,
        url: Optional[str] = None,
        *,
        params: Optional[dict[str, Any]] = None,
        **kwargs: Any,
    ) -> requests.Response:
        """GET, retrying the statuses every one of these APIs documents as
        transient.

        Upstream left this to each connector and only a few of them bothered
        (of the connectors kept here: arXiv and CORE). The others failed outright on a single
        503, which in a concurrent search shows up as one column silently
        disappearing from the results. Europe PMC was observed returning a
        transient 5xx in live testing; that is the concrete case this fixes.

        Retries are bounded and backed off, and the sleep happens outside the
        host gate -- a gate held across a backoff would block every other
        caller of the same host.

        The final attempt returns the response *even if it is still a retryable
        status*: callers keep using raise_for_status(), so a real outage still
        surfaces as an exception with the upstream body attached.
        """
        last_error: Optional[Exception] = None
        for attempt in range(self.MAX_ATTEMPTS):
            try:
                response = self._get(url, params=params, **kwargs)
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.MAX_ATTEMPTS - 1:
                    self.sleep(self._backoff_for(attempt))
                continue

            if response.status_code in self.RETRYABLE_STATUS_CODES:
                # A 429 with quota-reset evidence is not worth a retry inside
                # the window -- fail fast with a message that says when to
                # come back.  A bare 429 stays a transient throttle.
                if response.status_code == 429:
                    quota = classify_rate_limit(response)
                    if quota is not None:
                        raise quota from None
                if attempt < self.MAX_ATTEMPTS - 1:
                    last_error = requests.HTTPError(
                        f"{self.name} returned HTTP {response.status_code}", response=response
                    )
                    self.sleep(
                        self._backoff_for(attempt, self._retry_after(response))
                    )
                    continue
            return response

        if last_error is not None:
            raise last_error
        raise requests.RequestException(f"{self.name} request failed")

    def _backoff_for(self, attempt: int, retry_after: Optional[float] = None) -> float:
        return backoff_delay(
            attempt,
            initial=self.BACKOFF_INITIAL,
            maximum=self.BACKOFF_MAXIMUM,
            retry_after=retry_after,
            jitter=self.BACKOFF_JITTER,
        )

    @staticmethod
    def _retry_after(response: requests.Response) -> Optional[float]:
        """Parse a Retry-After header, if the server sent a sane one."""
        return retry_after(response)

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} name={self.name!r}>"
