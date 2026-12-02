"""HTTP failure classification shared by every connector.

The search layer used to treat every 429 alike: sleep 1-2 seconds and retry.
That conflates two different answers:

* **transient throttling** -- "slow down a little" -- where a backed-off
  retry is exactly the right response; and
* **quota exhaustion** -- "you are done for this window" -- where any retry
  inside the window is a wasted request that also deepens the throttle.

Quota exhaustion is only diagnosed from *evidence the server itself
provided* (X-RateLimit-Reset, or a Retry-After long enough to imply one):
a bare 429 or a zeroed X-RateLimit-Remaining does **not** prove it.  That
conservative rule is deliberate -- misclassifying a transient throttle as
quota exhaustion drops a source's whole result column for no reason.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
import re
import time
from typing import Any, Callable, Iterator, Mapping, Optional

from .ratelimit import backoff_delay

_EPOCH_THRESHOLD_SECONDS = 1_000_000_000.0
_HTTP_CODE_RE = re.compile(r"(?:\bHTTP\s*|status[=:\s]+)([45]\d\d)\b", re.IGNORECASE)
_RESET_SECONDS_RE = re.compile(r"resets?\s+in\s+(\d+(?:\.\d+)?)s\b", re.IGNORECASE)
_RESET_HM_RE = re.compile(r"resets?\s+in\s+(?:(\d+)h)?\s*(?:(\d+)m)?", re.IGNORECASE)

DEFAULT_MAX_ATTEMPTS: int = 3
DEFAULT_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset((429, 500, 502, 503, 504))
DEFAULT_COOLDOWN_4XX_STATUSES: frozenset[int] = frozenset((401, 403, 406))


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Shared retry/cooldown policy constants and backoff calculation."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    retryable_statuses: frozenset[int] = DEFAULT_RETRYABLE_STATUS_CODES
    cooldown_statuses: frozenset[int] = DEFAULT_COOLDOWN_4XX_STATUSES
    backoff_initial: float = 1.0
    backoff_maximum: float = 8.0
    backoff_jitter: float = 0.2

    def backoff_for(
        self, attempt: int, retry_after_seconds: Optional[float] = None
    ) -> float:
        """Compute bounded, jittered backoff delay for zero-based ``attempt``."""
        return backoff_delay(
            attempt,
            initial=self.backoff_initial,
            maximum=self.backoff_maximum,
            retry_after=retry_after_seconds,
            jitter=self.backoff_jitter,
        )


def default_user_agent(*, email: str = "") -> str:
    """Return the standard paperx HTTP User-Agent, optionally including mailto."""
    from .. import __version__

    base = f"paperx/{__version__}"
    cleaned = (email or "").strip()
    return f"{base} (mailto:{cleaned})" if cleaned else base


def configure_session(
    session: Any,
    *,
    user_agent: str = "",
    accept: str = "",
    email: str = "",
    headers: Optional[Mapping[str, str]] = None,
) -> Any:
    """Apply standard paperx headers to an existing HTTP session."""
    merged: dict[str, str] = {
        "User-Agent": user_agent or default_user_agent(email=email),
    }
    if accept:
        merged["Accept"] = accept
    if headers:
        merged.update(headers)
    session.headers.update(merged)
    return session


@contextmanager
def without_session_auth(session: Any) -> Iterator[None]:
    """Temporarily strip ``Authorization`` from ``session.headers``."""
    session_headers = getattr(session, "headers", None)
    removed = (
        session_headers.pop("Authorization", None)
        if isinstance(session_headers, MutableMapping)
        else None
    )
    try:
        yield
    finally:
        if removed is not None and isinstance(session_headers, MutableMapping):
            session_headers["Authorization"] = removed


def http_status_kind(status_code: int) -> str:
    """Map an HTTP status code into a canonical failure kind."""
    if 400 <= status_code < 500:
        return "http_4xx"
    if 500 <= status_code < 600:
        return "http_5xx"
    return "unknown"


class QuotaExhausted(Exception):
    """The server produced quota-reset evidence; retrying now is pointless.

    Carrying 'reset_in' (seconds until the documented reset) lets callers
    report *when* to come back instead of a bare refusal.
    """

    def __init__(
        self,
        message: str,
        reset_in: Optional[float] = None,
        *,
        skipped: bool = False,
        status_code: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.reset_in = reset_in
        self.skipped = skipped
        self.status_code = status_code


class SourceCooldown(Exception):
    """Repeated access rejections triggered a short local cooldown."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        retry_after: Optional[float] = None,
        failures: int = 0,
        skipped: bool = True,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.failures = failures
        self.skipped = skipped


def retry_after(response: Any) -> Optional[float]:
    """Parse a Retry-After header, if the server sent a sane one.

    Only the numeric (seconds) form is honoured: the HTTP-date form cannot be
    translated without a wall-clock assumption, and this function is used in
    paths that must stay deterministic.  Values <= 0 are ignored.
    """
    raw = (getattr(response, "headers", None) or {}).get("Retry-After")
    if not raw:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def quota_reset(response: Any) -> Optional[float]:
    """Seconds until the documented quota reset, if the evidence exists.

    OpenAlex signals a spent daily quota with X-RateLimit-Reset; other
    providers send a Retry-After in the same spirit.  Only a positive,
    parseable value counts as evidence -- anything else returns None and the
    caller treats the 429 as a transient throttle.  Values >= 1e9 are
    interpreted as Unix epoch timestamps and converted to remaining seconds.
    """
    headers = getattr(response, "headers", None) or {}
    for name in ("X-RateLimit-Reset", "X-RateLimit-Reset-Time"):
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= 0:
            continue
        if value >= _EPOCH_THRESHOLD_SECONDS:
            remaining = value - time.time()
            return remaining if remaining > 0 else None
        return value
    return None


#: A Retry-After at least this long is treated as quota evidence too: a
#: provider that asks for a 10-minute pause is describing a window, not a
#: momentary congestion.
LONG_RETRY_AFTER = 300.0


def classify_rate_limit(response: Any) -> Optional[QuotaExhausted]:
    """Turn a 429 response into QuotaExhausted, or None if only transient.

    Evidence required (any one):
    * a positive X-RateLimit-Reset;
    * a Retry-After of LONG_RETRY_AFTER seconds or more.
    """
    reset = quota_reset(response)
    if reset is not None:
        return QuotaExhausted(
            f"quota exhausted; server says it resets in {reset:.0f}s",
            reset_in=reset,
        )
    wait = retry_after(response)
    if wait is not None and wait >= LONG_RETRY_AFTER:
        return QuotaExhausted(
            f"quota exhausted; Retry-After of {wait:.0f}s implies a window reset",
            reset_in=wait,
        )
    return None


def _parse_reset_seconds(message: str) -> Optional[float]:
    match = _RESET_SECONDS_RE.search(message)
    if match:
        return float(match.group(1))
    hm = _RESET_HM_RE.search(message)
    if hm and (hm.group(1) or hm.group(2)):
        hours = int(hm.group(1) or 0)
        minutes = int(hm.group(2) or 0)
        total = hours * 3600 + minutes * 60
        return float(total) if total > 0 else None
    return None


_KNOWN_FAILURE_KINDS = frozenset(
    {"quota", "timeout", "network", "http_4xx", "http_5xx", "unknown"}
)


def _extract_valid_status(exc: Optional[BaseException]) -> Optional[int]:
    if exc is None:
        return None
    for attr in ("status_code", "status"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and not isinstance(val, bool) and 100 <= val <= 599:
            return val
    resp = getattr(exc, "response", None)
    resp_code = getattr(resp, "status_code", None)
    if isinstance(resp_code, int) and not isinstance(resp_code, bool) and 100 <= resp_code <= 599:
        return resp_code
    return None


def classify_source_error(
    exc: Optional[BaseException] = None,
    *,
    message: str = "",
) -> dict[str, Any]:
    """Classify a source failure into a structured status entry.

    Kinds: ``quota``, ``timeout``, ``network``, ``http_4xx``, ``http_5xx``,
    ``unknown``.
    """
    text = message or (f"{type(exc).__name__}: {exc}" if exc is not None else "")

    if isinstance(exc, QuotaExhausted):
        entry: dict[str, Any] = {"kind": "quota", "message": text}
        if exc.reset_in is not None and exc.reset_in > 0:
            entry["retry_after"] = int(round(exc.reset_in))
        if getattr(exc, "skipped", False):
            entry["skipped"] = True
        return entry

    if isinstance(exc, SourceCooldown):
        entry = {"kind": "http_4xx", "message": text}
        if isinstance(exc.status_code, int) and not isinstance(exc.status_code, bool):
            entry["status_code"] = exc.status_code
        if exc.retry_after is not None and exc.retry_after > 0:
            entry["retry_after"] = int(round(exc.retry_after))
        if getattr(exc, "skipped", False):
            entry["skipped"] = True
        return entry

    if exc is not None:
        exc_kind = getattr(exc, "kind", None)
        if (
            isinstance(exc_kind, str)
            and exc_kind in _KNOWN_FAILURE_KINDS
            and exc_kind != "unknown"
        ):
            entry = {"kind": exc_kind, "message": text}
            status_code = _extract_valid_status(exc)
            if status_code is not None and exc_kind in {"http_4xx", "http_5xx"}:
                entry["status_code"] = status_code
            wait = getattr(exc, "retry_after", None)
            if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0:
                entry["retry_after"] = int(round(wait))
            return entry

        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            if status_code == 429:
                quota = classify_rate_limit(resp)
                if quota is not None:
                    entry = {"kind": "quota", "message": text}
                    if quota.reset_in is not None and quota.reset_in > 0:
                        entry["retry_after"] = int(round(quota.reset_in))
                    return entry
            if 400 <= status_code < 500:
                return {"kind": "http_4xx", "status_code": status_code, "message": text}
            if 500 <= status_code < 600:
                return {"kind": "http_5xx", "status_code": status_code, "message": text}

        mro_names = {cls.__name__ for cls in type(exc).__mro__}
        if mro_names & {"Timeout", "TimeoutError", "GateTimeout", "ReadTimeout", "ConnectTimeout"}:
            return {"kind": "timeout", "message": text}
        if mro_names & {"SSLError", "ConnectionError", "ChunkedEncodingError", "TooManyRedirects"}:
            return {"kind": "network", "message": text}

    lowered = text.lower()
    if "quota exhausted" in lowered or "quota resets in" in lowered:
        entry = {"kind": "quota", "message": text}
        parsed_wait = _parse_reset_seconds(text)
        if parsed_wait is not None and parsed_wait > 0:
            entry["retry_after"] = int(round(parsed_wait))
        return entry

    if any(tok in lowered for tok in ("timeout", "timed out", "time budget", "timeout budget")):
        return {"kind": "timeout", "message": text}

    if any(
        tok in lowered
        for tok in (
            "sslerror",
            "connectionerror",
            "unexpected_eof",
            "network",
            "connection refused",
            "connection aborted",
            "reset by peer",
            "name resolution",
            "dns",
            "unreachable",
            "max retries exceeded",
        )
    ):
        return {"kind": "network", "message": text}

    code_match = _HTTP_CODE_RE.search(text)
    if code_match:
        code = int(code_match.group(1))
        if 400 <= code < 500:
            return {"kind": "http_4xx", "status_code": code, "message": text}
        if 500 <= code < 600:
            return {"kind": "http_5xx", "status_code": code, "message": text}

    if any(
        tok in lowered
        for tok in (
            "rate-limited",
            "rate limit hit",
            "denied anonymous access",
            "challenge verification",
        )
    ):
        return {"kind": "http_4xx", "message": text}

    return {"kind": "unknown", "message": text}


def status_map_from_errors(errors: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Derive a structured ``source_status`` map from plain ``errors`` strings."""
    return {name: classify_source_error(message=reason) for name, reason in errors.items()}


def run_retrying_request(
    send: Callable[[int], Any],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    retryable_exceptions: tuple[type[BaseException], ...] = (Exception,),
    classify_response: Callable[[Any, int], tuple[str, Optional[float], Optional[Exception]]],
    backoff_for: Callable[[int, Any, Optional[float]], float],
    sleep: Callable[[float], bool],
    is_cancelled: Callable[[], bool] = lambda: False,
    on_quota: Optional[Callable[[QuotaExhausted], None]] = None,
    on_success: Optional[Callable[[Any], None]] = None,
    on_transport_error: Optional[Callable[[BaseException, int], None]] = None,
    on_cancelled: Optional[Callable[[Optional[Exception]], BaseException]] = None,
    on_exhausted: Optional[Callable[[Optional[Exception], Optional[Any]], BaseException]] = None,
) -> Any:
    """Execute an HTTP request sequence with unified retry, 429-quota, and cancellation handling.

    ``classify_response(response, attempt)`` returns ``(action, delay_override, error)``:
    - ``"ok"``: calls ``on_success(response)`` and returns ``response``.
    - ``"done"``: stops retrying and returns ``response`` without calling ``on_success``
      (unless 2xx/3xx; caller usually passes ``response`` to ``_raise_for_status``).
    - ``"retry"``: records ``error`` (if provided) and sleeps via ``backoff_for`` when
      attempts remain; on the final attempt returns ``response`` when ``error is None``
      or raises ``error`` when provided.
    """
    last_error: Optional[Exception] = None
    last_response: Any = None
    attempts = max(1, int(max_attempts))

    for attempt in range(attempts):
        if is_cancelled():
            break
        try:
            response = send(attempt)
        except retryable_exceptions as exc:
            if not isinstance(exc, Exception):
                raise
            last_error = exc
            if on_transport_error is not None:
                on_transport_error(exc, attempt)
            if is_cancelled():
                break
            if attempt < attempts - 1:
                delay = backoff_for(attempt, None, None)
                if not sleep(delay):
                    break
            continue

        last_response = response
        if getattr(response, "status_code", None) == 429:
            quota = classify_rate_limit(response)
            if quota is not None:
                if on_quota is not None:
                    on_quota(quota)
                raise quota from None

        action, delay_override, resp_error = classify_response(response, attempt)
        if action == "ok":
            if on_success is not None:
                on_success(response)
            return response

        if action == "retry":
            if resp_error is not None:
                last_error = resp_error
            if attempt < attempts - 1:
                delay = backoff_for(attempt, response, delay_override)
                if not sleep(delay):
                    break
                continue
            if resp_error is not None:
                raise resp_error
            return response

        return response

    if last_error is not None:
        if on_exhausted is not None:
            raise on_exhausted(last_error, last_response) from last_error
        raise last_error
    if is_cancelled():
        if on_cancelled is not None:
            raise on_cancelled(last_error)
        raise TimeoutError("request exceeded timeout budget")
    if on_exhausted is not None:
        raise on_exhausted(last_error, last_response)
    raise RuntimeError("request failed after retries")


__all__ = [
    "DEFAULT_COOLDOWN_4XX_STATUSES",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_RETRYABLE_STATUS_CODES",
    "LONG_RETRY_AFTER",
    "QuotaExhausted",
    "RetryPolicy",
    "SourceCooldown",
    "classify_rate_limit",
    "classify_source_error",
    "configure_session",
    "default_user_agent",
    "extract_error_detail",
    "http_status_kind",
    "quota_reset",
    "retry_after",
    "run_retrying_request",
    "status_map_from_errors",
    "without_session_auth",
]


def extract_error_detail(response: Any, *, max_chars: int = 240) -> str:
    """Extract a short, readable error summary from an HTTP error response."""
    detail = ""
    try:
        data = response.json()
    except (ValueError, TypeError, AttributeError):
        data = None

    if isinstance(data, dict):
        msg = data.get("message")
        if isinstance(msg, str) and msg.strip():
            detail = msg
        elif isinstance(msg, list):
            parts = []
            for item in msg:
                if isinstance(item, dict) and item.get("message"):
                    parts.append(str(item["message"]).strip())
                elif item is not None:
                    parts.append(str(item).strip())
            detail = "; ".join(part for part in parts if part)
        if not detail:
            for key in ("error", "detail", "error_description"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    detail = val
                    break

    if not detail:
        raw_text = getattr(response, "text", "")
        if isinstance(raw_text, str):
            stripped = raw_text.strip()
            if stripped and not stripped.lower().startswith(("<!doctype", "<html")):
                detail = stripped

    if not detail:
        return ""
    flat = " ".join(detail.split())
    if max_chars > 3 and len(flat) > max_chars:
        return flat[: max_chars - 3].rstrip() + "..."
    return flat[:max_chars] if max_chars > 0 else ""
