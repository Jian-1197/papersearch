"""Shared plumbing for the seven registered search connectors."""

from __future__ import annotations

import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional, Protocol, Sequence, runtime_checkable
from urllib.parse import urlsplit

import requests

from .. import __version__
from ..core.http import (
    DEFAULT_COOLDOWN_4XX_STATUSES,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRYABLE_STATUS_CODES,
    QuotaExhausted,
    RetryPolicy,
    SourceCooldown,
    configure_session,
    extract_error_detail,
    retry_after,
    run_retrying_request,
)
from ..core.model import Paper
from ..core.quota import QuotaCache, format_quota_wait, scope_fingerprint
from ..core.ratelimit import (
    GateTimeout,
    RateLimiter,
    RateLimiterRegistry,
    default_registry,
)

_BUDGET_LOCAL = threading.local()


@dataclass(slots=True)
class _RequestBudget:
    """Thread-local per-source wall-clock budget and cancellation signal."""

    deadline: Optional[float]
    cancel_event: threading.Event


@contextmanager
def request_budget(
    timeout: Optional[float],
    cancel_event: Optional[threading.Event] = None,
) -> Iterator[None]:
    """Bind a per-source wall-clock budget and cancel event to the current thread."""
    previous = getattr(_BUDGET_LOCAL, "current", None)
    deadline = time.monotonic() + max(0.0, float(timeout)) if timeout is not None else None
    _BUDGET_LOCAL.current = _RequestBudget(
        deadline=deadline,
        cancel_event=cancel_event if cancel_event is not None else threading.Event(),
    )
    try:
        yield
    finally:
        _BUDGET_LOCAL.current = previous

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
    KEY_OPTIONAL: bool = False

    #: Retry policy shared by every connector; subclasses override hooks rather
    #: than reimplementing the retry loop.
    MAX_ATTEMPTS: int = DEFAULT_MAX_ATTEMPTS
    RETRYABLE_STATUS_CODES: frozenset[int] = DEFAULT_RETRYABLE_STATUS_CODES
    COOLDOWN_4XX_STATUSES: frozenset[int] = DEFAULT_COOLDOWN_4XX_STATUSES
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
        # Only consult/persist the file-backed quota cache on real sessions so
        # injected test sessions stay isolated from ~/.paperx/quota.json.
        self._quota_cache: Optional[QuotaCache] = QuotaCache() if session is None else None
        self.session = session if session is not None else self._new_session()

    # -- construction -----------------------------------------------------

    def _new_session(self) -> requests.Session:
        return configure_session(
            requests.Session(),
            user_agent=self.USER_AGENT,
            accept=self.ACCEPT,
        )

    @property
    def retry_policy(self) -> RetryPolicy:
        return RetryPolicy(
            max_attempts=self.MAX_ATTEMPTS,
            retryable_statuses=self.RETRYABLE_STATUS_CODES,
            cooldown_statuses=self.COOLDOWN_4XX_STATUSES,
            backoff_initial=self.BACKOFF_INITIAL,
            backoff_maximum=self.BACKOFF_MAXIMUM,
            backoff_jitter=self.BACKOFF_JITTER,
        )

    # -- budget & cancellation --------------------------------------------

    @staticmethod
    def _current_budget() -> Optional[_RequestBudget]:
        return getattr(_BUDGET_LOCAL, "current", None)

    def _remaining_budget(self) -> Optional[float]:
        budget = self._current_budget()
        if budget is None or budget.deadline is None:
            return None
        return max(0.0, budget.deadline - time.monotonic())

    def _is_cancelled(self) -> bool:
        budget = self._current_budget()
        if budget is None:
            return False
        if budget.cancel_event.is_set():
            return True
        if budget.deadline is not None and (budget.deadline - time.monotonic()) <= 0.05:
            return True
        return False

    def _effective_timeout(self, timeout: Optional[float] = None) -> float:
        base = self.DEFAULT_TIMEOUT if timeout is None else float(timeout)
        budget = self._current_budget()
        if budget is None:
            return base
        if self._is_cancelled():
            raise requests.Timeout(f"{self.name} exceeded search timeout budget")
        remaining = self._remaining_budget()
        if remaining is None:
            return base
        return min(base, max(0.5, remaining))

    def _sleep_with_budget(self, seconds: float) -> bool:
        """Sleep up to 'seconds', aborting early if cancelled or budget runs out."""
        delay = max(0.0, float(seconds))
        budget = self._current_budget()
        if budget is None:
            self.sleep(delay)
            return True
        if self._is_cancelled():
            return False
        remaining = self._remaining_budget()
        if remaining is not None and remaining <= delay + 0.5:
            return False
        if self.sleep is time.sleep:
            interrupted = budget.cancel_event.wait(timeout=delay)
            return not interrupted and not self._is_cancelled()
        self.sleep(delay)
        return not self._is_cancelled()

    # -- quota cooldown ---------------------------------------------------

    def _bearer_token(self) -> str:
        return ""

    def _authorize(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        """Apply credentials to one request without mutating a shared transport."""
        request.headers.pop("Authorization", None)
        token = self._bearer_token()
        if token:
            target = urlsplit(request.url or "")
            origin = urlsplit(self.BASE_URL)
            if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
                request.headers["Authorization"] = f"Bearer {token}"
        return request

    def _quota_scope(self) -> str:
        token = self._bearer_token()
        auth = f"Bearer {token}" if token else ""
        return scope_fingerprint(
            auth,
            str(getattr(self, "api_key", "") or ""),
            str(getattr(self, "access_token", "") or ""),
            str(getattr(self, "email", "") or ""),
        )

    def _raise_if_quota_cached(self) -> None:
        if self._quota_cache is None or not self.name:
            return
        active = self._quota_cache.active_cooldown(self.name, scope=self._quota_scope())
        if active is None:
            return
        remaining = float(active["remaining"])
        if active.get("kind") == "http_4xx":
            status_code = active.get("status_code")
            failures = int(active.get("failures") or 0)
            status_label = f"HTTP {status_code}" if status_code else "HTTP 4xx"
            raise SourceCooldown(
                f"skipped: {status_label} repeated {failures} times; "
                f"cooling down for {format_quota_wait(remaining)}",
                status_code=status_code,
                retry_after=remaining,
                failures=failures,
                skipped=True,
            )
        raise QuotaExhausted(
            f"skipped: quota resets in {format_quota_wait(remaining)}",
            reset_in=remaining,
            skipped=True,
        )

    def record_quota(self, quota: QuotaExhausted) -> None:
        self._record_quota(quota)

    def record_response_health(self, response: Any) -> None:
        """Update local cooldown/success state from a final HTTP response."""
        status_code = getattr(response, "status_code", None)
        if not isinstance(status_code, int) or isinstance(status_code, bool):
            return
        if 200 <= status_code < 400:
            self._record_http_success()
        elif status_code in self.COOLDOWN_4XX_STATUSES:
            self._record_http_failure(status_code)

    def _record_quota(self, quota: QuotaExhausted) -> None:
        if self._quota_cache is None or not self.name or getattr(quota, "skipped", False):
            return
        self._quota_cache.record(
            self.name,
            quota.reset_in,
            reason=str(quota),
            scope=self._quota_scope(),
        )

    def _record_http_failure(self, status_code: int, *, reason: str = "") -> None:
        if self._quota_cache is None or not self.name:
            return
        if status_code not in self.COOLDOWN_4XX_STATUSES:
            return
        self._quota_cache.record_http_failure(
            self.name,
            status_code,
            reason=reason,
            scope=self._quota_scope(),
        )

    def _record_http_success(self) -> None:
        if self._quota_cache is None or not self.name:
            return
        self._quota_cache.record_http_success(self.name, scope=self._quota_scope())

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
        self._raise_if_quota_cached()
        self._effective_timeout(timeout)
        remaining = self._remaining_budget()
        slot_timeout = max(0.1, remaining) if remaining is not None else None
        try:
            with self._limiter.slot(timeout=slot_timeout):
                effective_timeout = self._effective_timeout(timeout)
                return self.session.get(
                    self._resolve_url(url),
                    params=params,
                    headers=headers,
                    auth=self._authorize,
                    timeout=effective_timeout,
                    **kwargs,
                )
        except GateTimeout as exc:
            raise requests.Timeout(str(exc)) from exc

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

    def _classify_response(
        self,
        response: requests.Response,
        attempt: int,
    ) -> tuple[str, Optional[float], Optional[Exception]]:
        """Hook deciding how '_get_retrying' treats a response.

        Returns ``(action, delay_override, error)`` where ``action`` is
        ``"ok"``, ``"retry"``, or ``"done"``.
        """
        code = response.status_code
        if 200 <= code < 400:
            return ("ok", None, None)
        if code in self.RETRYABLE_STATUS_CODES:
            return ("retry", self._retry_after(response), None)
        return ("done", None, None)

    def _build_http_error(self, response: requests.Response) -> requests.HTTPError:
        """Build an HTTPError for a failed response; subclasses may add guidance."""
        if response.status_code == 400:
            detail = extract_error_detail(response)
            if detail:
                return requests.HTTPError(
                    f"{self.name} rejected request (HTTP 400): {detail}",
                    response=response,
                )
        return requests.HTTPError(
            f"{self.name} returned HTTP {response.status_code}",
            response=response,
        )

    def _get_retrying(
        self,
        url: Optional[str] = None,
        *,
        params: Optional[dict[str, Any]] = None,
        check_status: bool = False,
        **kwargs: Any,
    ) -> requests.Response:
        """GET with bounded, jittered backoff and unified health tracking."""
        classified_ok = False

        def _send(_attempt: int) -> requests.Response:
            return self._get(url, params=params, **kwargs)

        def _classify(
            response: requests.Response, attempt: int
        ) -> tuple[str, Optional[float], Optional[Exception]]:
            nonlocal classified_ok
            action, delay_override, err = self._classify_response(response, attempt)
            if action == "ok":
                classified_ok = True
            elif action == "retry" and err is None and attempt < self.MAX_ATTEMPTS - 1:
                err = self._build_http_error(response)
            return action, delay_override, err

        def _backoff(
            attempt: int, response: Optional[requests.Response], delay_override: Optional[float]
        ) -> float:
            if delay_override is not None and response is not None and response.status_code == 200:
                return float(delay_override)
            ra = delay_override if delay_override is not None else (
                self._retry_after(response) if response is not None else None
            )
            return self._backoff_for(attempt, ra)

        def _on_cancelled(_last_error: Optional[Exception]) -> BaseException:
            return requests.Timeout(f"{self.name} exceeded search timeout budget")

        def _on_exhausted(
            last_error: Optional[Exception], _last_response: Optional[requests.Response]
        ) -> BaseException:
            if last_error is not None:
                return last_error
            return requests.RequestException(f"{self.name} request failed")

        try:
            response = run_retrying_request(
                _send,
                max_attempts=self.MAX_ATTEMPTS,
                retryable_exceptions=(requests.RequestException,),
                classify_response=_classify,
                backoff_for=_backoff,
                sleep=self._sleep_with_budget,
                is_cancelled=self._is_cancelled,
                on_quota=self._record_quota,
                on_success=lambda _resp: self._record_http_success(),
                on_cancelled=_on_cancelled,
                on_exhausted=_on_exhausted,
            )
        except requests.HTTPError as exc:
            resp = getattr(exc, "response", None)
            if resp is not None:
                self.record_response_health(resp)
            raise
        if check_status and not classified_ok:
            self._raise_for_status(response)
        return response

    def _backoff_for(self, attempt: int, retry_after: Optional[float] = None) -> float:
        return self.retry_policy.backoff_for(attempt, retry_after)

    @staticmethod
    def _retry_after(response: requests.Response) -> Optional[float]:
        """Parse a Retry-After header, if the server sent a sane one."""
        return retry_after(response)

    @staticmethod
    def _clamp_limit(limit: Any, max_limit: int) -> int:
        """Validate a positive per-source limit and clamp it to [1, max_limit]."""
        if isinstance(limit, bool):
            raise ValueError("limit must be a positive integer")
        try:
            value = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be a positive integer") from exc
        if value <= 0:
            raise ValueError("limit must be a positive integer")
        return min(value, max_limit)

    def _raise_for_status(self, response: requests.Response) -> None:
        """Raise HTTPError, recording health and surfacing readable details."""
        if response.status_code < 400:
            return
        self._record_http_failure(response.status_code)
        if response.status_code == 400:
            detail = extract_error_detail(response)
            if detail:
                raise requests.HTTPError(
                    f"{self.name} rejected request (HTTP 400): {detail}",
                    response=response,
                )
        err = self._build_http_error(response)
        if str(err) != f"{self.name} returned HTTP {response.status_code}":
            raise err
        response.raise_for_status()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<{type(self).__name__} name={self.name!r}>"


FILTER_SUPPORTED_SOURCES: tuple[str, ...] = ("openalex", "crossref")

_YEAR_SINGLE_RE = re.compile(r"^(\d{4})$")
_YEAR_CLOSED_RE = re.compile(r"^(\d{4})-(\d{4})$")
_YEAR_OPEN_HIGH_RE = re.compile(r"^(\d{4})-$")
_YEAR_OPEN_LOW_RE = re.compile(r"^-(\d{4})$")


@dataclass(frozen=True, slots=True)
class YearRange:
    """Inclusive publication year or open/closed year interval."""

    start: Optional[int] = None
    end: Optional[int] = None

    def __post_init__(self) -> None:
        if self.start is None and self.end is None:
            raise ValueError("year range must specify at least one bound")
        for bound_name, val in (("start", self.start), ("end", self.end)):
            if val is not None and (
                isinstance(val, bool)
                or not isinstance(val, int)
                or not 1000 <= val <= 9999
            ):
                raise ValueError(f"year {bound_name} must be an integer between 1000 and 9999")
        if self.start is not None and self.end is not None and self.start > self.end:
            raise ValueError(
                f"invalid year range {self.start}-{self.end}: start year must not exceed end year"
            )

    @property
    def is_single(self) -> bool:
        return self.start is not None and self.start == self.end

    @property
    def canonical(self) -> int | str:
        """Canonical representation: int for single year, normalized string for ranges."""
        if self.is_single:
            assert self.start is not None
            return int(self.start)
        if self.start is not None and self.end is not None:
            return f"{self.start}-{self.end}"
        if self.start is not None:
            return f"{self.start}-"
        return f"-{self.end}"

    def __str__(self) -> str:
        return str(self.canonical)

    def contains(self, year: Optional[int]) -> bool:
        if year is None or isinstance(year, bool) or not isinstance(year, int):
            return False
        if self.start is not None and year < self.start:
            return False
        if self.end is not None and year > self.end:
            return False
        return True


def parse_year_range(value: Any) -> Optional[YearRange]:
    """Parse a single year or interval ('2024', '2020-2025', '2022-', '-2024')."""
    if value is None:
        return None
    if isinstance(value, YearRange):
        return value
    if isinstance(value, bool):
        raise ValueError(
            "invalid year; expected YYYY, YYYY-YYYY, YYYY-, or -YYYY (1000-9999)"
        )
    if isinstance(value, int):
        return YearRange(value, value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(
                "invalid year ''; expected YYYY, YYYY-YYYY, YYYY-, or -YYYY (1000-9999)"
            )
        if match := _YEAR_SINGLE_RE.fullmatch(text):
            year = int(match.group(1))
            return YearRange(year, year)
        if match := _YEAR_CLOSED_RE.fullmatch(text):
            return YearRange(int(match.group(1)), int(match.group(2)))
        if match := _YEAR_OPEN_HIGH_RE.fullmatch(text):
            return YearRange(int(match.group(1)), None)
        if match := _YEAR_OPEN_LOW_RE.fullmatch(text):
            return YearRange(None, int(match.group(1)))
        raise ValueError(
            f"invalid year {value!r}; expected YYYY, YYYY-YYYY, YYYY-, or -YYYY (1000-9999)"
        )
    raise ValueError(
        f"invalid year {value!r}; expected YYYY, YYYY-YYYY, YYYY-, or -YYYY (1000-9999)"
    )


def validate_source_filter(sources: Sequence[str], filter_expr: Optional[str]) -> str:
    """Validate that --filter is used with exactly one supported source."""
    if filter_expr is None:
        return ""
    if not isinstance(filter_expr, str):
        raise ValueError("filter must be a string")
    cleaned = filter_expr.strip().strip(",").strip()
    if not cleaned:
        raise ValueError("filter must not be empty")
    supported = ", ".join(FILTER_SUPPORTED_SOURCES)
    if len(sources) != 1:
        got = ", ".join(sources) if sources else "none"
        raise ValueError(
            f"--filter can only be used with a single source (supported: {supported}); got {got}"
        )
    if sources[0] not in FILTER_SUPPORTED_SOURCES:
        raise ValueError(
            f"--filter is not supported for source {sources[0]!r}; supported sources: {supported}"
        )
    return cleaned
