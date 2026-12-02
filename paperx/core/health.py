"""Unified per-source health representation across search, batch, and CLI rendering.

Stdlib-only module inside 'paperx.core' so every layer can consume the same
typed status without duplicating error maps, status dicts, or tag tables.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from .http import QuotaExhausted, SourceCooldown, classify_source_error

FAILURE_KINDS = frozenset({"quota", "timeout", "network", "http_4xx", "http_5xx", "unknown"})
RECOVERABLE_KINDS = frozenset({"quota", "timeout", "network", "http_5xx"})

STATUS_TAGS: dict[str, str] = {
    "quota": "QUOTA",
    "timeout": "TIMEOUT",
    "network": "NET",
    "http_4xx": "HTTP4XX",
    "http_5xx": "HTTP5XX",
    "unknown": "ERR",
}


def _valid_retry_after(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return max(1, int(round(value)))


def _valid_status_code(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 100 <= value <= 599 else None


@dataclass(frozen=True, slots=True)
class SourceHealth:
    """Immutable outcome for one source in a search operation."""

    name: str
    kind: str = "ok"
    message: str = ""
    status_code: Optional[int] = None
    retry_after: Optional[int] = None
    skipped: bool = False
    count: int = 0

    @property
    def is_ok(self) -> bool:
        return self.kind == "ok"

    @property
    def is_recoverable(self) -> bool:
        return self.kind in RECOVERABLE_KINDS

    @property
    def tag(self) -> str:
        return str(self.count) if self.is_ok else STATUS_TAGS.get(self.kind, "ERR")

    def to_status_dict(self) -> dict[str, Any]:
        if self.is_ok:
            return {"kind": "ok", "count": self.count}
        entry: dict[str, Any] = {"kind": self.kind, "message": self.message}
        if self.status_code is not None:
            entry["status_code"] = int(self.status_code)
        if self.retry_after is not None and self.retry_after > 0:
            entry["retry_after"] = int(self.retry_after)
        if self.skipped:
            entry["skipped"] = True
        return entry

    @classmethod
    def ok(cls, name: str, count: int = 0) -> "SourceHealth":
        return cls(name=name, kind="ok", count=max(0, int(count)))

    @classmethod
    def from_error(
        cls,
        name: str,
        exc: Optional[BaseException] = None,
        *,
        message: str = "",
        count: int = 0,
    ) -> "SourceHealth":
        text = message
        if not text and exc is not None:
            if isinstance(exc, (QuotaExhausted, SourceCooldown)) and getattr(exc, "skipped", False):
                text = str(exc)
            else:
                text = f"{type(exc).__name__}: {exc}"
        info = classify_source_error(exc, message=text)
        return cls(
            name=name,
            kind=str(info.get("kind") or "unknown"),
            message=str(info.get("message") or text),
            status_code=_valid_status_code(info.get("status_code")),
            retry_after=_valid_retry_after(info.get("retry_after")),
            skipped=bool(info.get("skipped", False)),
            count=max(0, int(count)),
        )

    @classmethod
    def from_timeout(cls, name: str, timeout: float) -> "SourceHealth":
        msg = f"timeout: exceeded the {timeout}s per-source budget"
        return cls(name=name, kind="timeout", message=msg, count=0)

    @classmethod
    def from_status_dict(
        cls,
        name: str,
        status: Mapping[str, Any],
        *,
        message: str = "",
        count: int = 0,
    ) -> "SourceHealth":
        kind = str(status.get("kind") or "unknown")
        if kind == "ok":
            raw_count = status.get("count", count)
            resolved_count = (
                int(raw_count)
                if not isinstance(raw_count, bool) and isinstance(raw_count, int)
                else int(count)
            )
            return cls.ok(name, count=resolved_count)
        msg = str(status.get("message") or message)
        return cls(
            name=name,
            kind=kind,
            message=msg,
            status_code=_valid_status_code(status.get("status_code")),
            retry_after=_valid_retry_after(status.get("retry_after")),
            skipped=bool(status.get("skipped", False)),
            count=max(0, int(count)),
        )


def build_health(
    per_source: Optional[Mapping[str, int]] = None,
    errors: Optional[Mapping[str, str]] = None,
    source_status: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> dict[str, SourceHealth]:
    """Build a unified ``SourceHealth`` mapping from legacy count/error maps."""
    counts = per_source or {}
    errs = errors or {}
    statuses = source_status or {}
    names: list[str] = []
    for mapping in (counts, errs, statuses):
        for name in mapping:
            if name not in names:
                names.append(name)

    health: dict[str, SourceHealth] = {}
    for name in names:
        raw_count = counts.get(name, 0)
        count = int(raw_count) if not isinstance(raw_count, bool) and isinstance(raw_count, int) else 0
        if name in statuses and isinstance(statuses[name], Mapping):
            health[name] = SourceHealth.from_status_dict(
                name,
                statuses[name],
                message=str(errs.get(name) or ""),
                count=count,
            )
        elif name in errs:
            health[name] = SourceHealth.from_error(name, message=str(errs[name]), count=count)
        else:
            health[name] = SourceHealth.ok(name, count=count)
    return health


def batch_retry_after(health: Mapping[str, SourceHealth]) -> Optional[int]:
    """Return shared cooldown seconds only if every failed source has a retry window."""
    failed = [item for item in health.values() if not item.is_ok]
    if not failed:
        return None
    windows: list[int] = []
    for item in failed:
        if item.retry_after is None or item.retry_after <= 0:
            return None
        windows.append(int(item.retry_after))
    return min(windows)


__all__ = [
    "FAILURE_KINDS",
    "RECOVERABLE_KINDS",
    "STATUS_TAGS",
    "SourceHealth",
    "batch_retry_after",
    "build_health",
]
