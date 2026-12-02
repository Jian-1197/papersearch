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

import re
import time
from typing import Any, Optional

_EPOCH_THRESHOLD_SECONDS = 1_000_000_000.0
_HTTP_CODE_RE = re.compile(r"(?:\bHTTP\s*|status[=:\s]+)([45]\d\d)\b", re.IGNORECASE)
_RESET_SECONDS_RE = re.compile(r"resets?\s+in\s+(\d+(?:\.\d+)?)s\b", re.IGNORECASE)
_RESET_HM_RE = re.compile(r"resets?\s+in\s+(?:(\d+)h)?\s*(?:(\d+)m)?", re.IGNORECASE)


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
    ) -> None:
        super().__init__(message)
        self.reset_in = reset_in
        self.skipped = skipped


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
        if exc.retry_after is not None and exc.retry_after > 0:
            entry["retry_after"] = int(round(exc.retry_after))
        if getattr(exc, "skipped", False):
            entry["skipped"] = True
        return entry

    if exc is not None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int):
            if status_code == 429:
                quota = classify_rate_limit(resp)
                if quota is not None:
                    entry = {"kind": "quota", "message": text}
                    if quota.reset_in is not None and quota.reset_in > 0:
                        entry["retry_after"] = int(round(quota.reset_in))
                    return entry
            if 400 <= status_code < 500:
                return {"kind": "http_4xx", "message": text}
            if 500 <= status_code < 600:
                return {"kind": "http_5xx", "message": text}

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
            return {"kind": "http_4xx", "message": text}
        if 500 <= code < 600:
            return {"kind": "http_5xx", "message": text}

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


__all__ = [
    "LONG_RETRY_AFTER",
    "QuotaExhausted",
    "SourceCooldown",
    "classify_rate_limit",
    "classify_source_error",
    "extract_error_detail",
    "quota_reset",
    "retry_after",
    "status_map_from_errors",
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
