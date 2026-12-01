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

from typing import Any, Optional


class QuotaExhausted(Exception):
    """The server produced quota-reset evidence; retrying now is pointless.

    Carrying 'reset_in' (seconds until the documented reset) lets callers
    report *when* to come back instead of a bare refusal.
    """

    def __init__(self, message: str, reset_in: Optional[float] = None) -> None:
        super().__init__(message)
        self.reset_in = reset_in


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
    caller treats the 429 as a transient throttle.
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
        if value > 0:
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


__all__ = [
    "LONG_RETRY_AFTER",
    "QuotaExhausted",
    "classify_rate_limit",
    "extract_error_detail",
    "quota_reset",
    "retry_after",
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
