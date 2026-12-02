"""Persistent per-source cooldown cache under PAPERX_HOME.

Tracks both server-evidenced quota exhaustions (X-RateLimit-Reset or a long
Retry-After, surfaced as QuotaExhausted) and repeated local access rejections
(HTTP 401/403/406) so a blocked source enters a short cooldown instead of
hammering the upstream endpoint on every command.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .config import Settings

QUOTA_FILENAME = "quota.json"
#: Safety cap so a malformed or unexpected server reset header can never
#: disable a source for longer than one day.
MAX_QUOTA_TTL_SECONDS = 86400.0
#: Repeated access rejections (401/403/406) enter a short cooldown so callers
#: do not keep hammering a rejecting endpoint.
HTTP_4XX_FAILURE_THRESHOLD = 2
HTTP_4XX_WINDOW_SECONDS = 900.0
HTTP_4XX_COOLDOWN_SECONDS = 600.0

_CACHE_LOCK = threading.Lock()


def format_quota_wait(seconds: float) -> str:
    """Format remaining quota cooldown compactly, e.g. '4h52m', '12m', '45s'."""
    secs = max(1, int(round(seconds)))
    if secs >= 3600:
        hours, rem = divmod(secs, 3600)
        mins = rem // 60
        return f"{hours}h{mins:02d}m" if mins else f"{hours}h"
    if secs >= 60:
        mins, rem = divmod(secs, 60)
        return f"{mins}m{rem:02d}s" if rem else f"{mins}m"
    return f"{secs}s"


def scope_fingerprint(*parts: str) -> str:
    """Hash credential/contact state without storing secrets on disk."""
    joined = "\x00".join((part or "").strip() for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


class QuotaCache:
    """Atomic JSON file tracking active quota cooldown windows per source."""

    def __init__(
        self,
        path: Optional[Path] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._explicit_path = Path(path) if path is not None else None
        self._clock = clock

    @property
    def path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return Settings.resolve().home / QUOTA_FILENAME

    def _read(self) -> dict[str, dict[str, Any]]:
        target = self.path
        if not target.is_file():
            return {}
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(payload, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in payload.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        target = self.path
        if not data:
            if target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, staging = tempfile.mkstemp(
            dir=target.parent, prefix=".quota.", suffix=".part"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(staging, target)
        except BaseException:
            try:
                os.unlink(staging)
            except OSError:
                pass
            raise

    @staticmethod
    def _active_remaining(entry: dict[str, Any], now: float) -> Optional[float]:
        until = entry.get("until")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            return None
        remaining = float(until) - now
        if not math.isfinite(remaining) or remaining <= 0:
            return None
        return remaining

    @classmethod
    def _prune_entries(
        cls,
        data: dict[str, dict[str, Any]],
        now: float,
        *,
        window_seconds: float = HTTP_4XX_WINDOW_SECONDS,
    ) -> dict[str, dict[str, Any]]:
        cleaned: dict[str, dict[str, Any]] = {}
        for key, value in data.items():
            if cls._active_remaining(value, now) is not None:
                cleaned[key] = value
                continue
            if value.get("kind") == "http_4xx" and value.get("until") is None:
                last = value.get("last_failure_at")
                if (
                    not isinstance(last, bool)
                    and isinstance(last, (int, float))
                    and math.isfinite(float(last))
                    and float(last) + window_seconds > now
                ):
                    cleaned[key] = value
        return cleaned

    def active_cooldown(self, source: str, *, scope: str = "") -> Optional[dict[str, Any]]:
        """Return active cooldown metadata for ``source``, or None."""
        with _CACHE_LOCK:
            data = self._read()
        entry = data.get(source)
        if not isinstance(entry, dict):
            return None
        if scope and str(entry.get("scope") or "") != scope:
            return None
        remaining = self._active_remaining(entry, self._clock())
        if remaining is None:
            return None
        raw_status = entry.get("status_code")
        status_code = (
            int(raw_status)
            if not isinstance(raw_status, bool) and isinstance(raw_status, int)
            else None
        )
        raw_failures = entry.get("failures")
        failures = (
            int(raw_failures)
            if not isinstance(raw_failures, bool) and isinstance(raw_failures, int)
            else 0
        )
        return {
            "kind": str(entry.get("kind") or "quota"),
            "remaining": remaining,
            "reason": str(entry.get("reason") or "quota exhausted"),
            "status_code": status_code,
            "failures": failures,
        }

    def active(self, source: str, *, scope: str = "") -> Optional[tuple[float, str]]:
        """Return ``(remaining_seconds, reason)`` if ``source`` is in cooldown."""
        info = self.active_cooldown(source, scope=scope)
        if info is None:
            return None
        return float(info["remaining"]), str(info["reason"])

    def record(
        self,
        source: str,
        reset_in: Optional[float],
        *,
        reason: str = "quota exhausted",
        scope: str = "",
    ) -> None:
        """Persist a quota cooldown window when ``reset_in`` is positive."""
        if reset_in is None or isinstance(reset_in, bool):
            return
        try:
            delta = float(reset_in)
        except (TypeError, ValueError):
            return
        if not math.isfinite(delta) or delta <= 0:
            return
        ttl = min(delta, MAX_QUOTA_TTL_SECONDS)
        now = self._clock()
        with _CACHE_LOCK:
            data = self._read()
            cleaned = self._prune_entries(data, now)
            cleaned[source] = {
                "kind": "quota",
                "until": round(now + ttl, 3),
                "reason": reason,
                "scope": scope,
            }
            self._write(cleaned)

    def record_http_failure(
        self,
        source: str,
        status_code: int,
        *,
        threshold: int = HTTP_4XX_FAILURE_THRESHOLD,
        window_seconds: float = HTTP_4XX_WINDOW_SECONDS,
        cooldown_seconds: float = HTTP_4XX_COOLDOWN_SECONDS,
        reason: str = "",
        scope: str = "",
    ) -> Optional[dict[str, Any]]:
        """Record a 4xx rejection and activate a short cooldown after ``threshold`` hits."""
        now = self._clock()
        with _CACHE_LOCK:
            data = self._read()
            existing = data.get(source)
            if (
                isinstance(existing, dict)
                and existing.get("kind", "quota") == "quota"
                and self._active_remaining(existing, now) is not None
                and (not scope or str(existing.get("scope") or "") == scope)
            ):
                return None

            cleaned = self._prune_entries(data, now, window_seconds=window_seconds)
            failures = 1
            if (
                isinstance(existing, dict)
                and existing.get("kind") == "http_4xx"
                and (not scope or str(existing.get("scope") or "") == scope)
            ):
                if existing.get("until") is None:
                    last = existing.get("last_failure_at")
                    if (
                        not isinstance(last, bool)
                        and isinstance(last, (int, float))
                        and math.isfinite(float(last))
                        and float(last) + window_seconds > now
                    ):
                        prev_failures = existing.get("failures")
                        if not isinstance(prev_failures, bool) and isinstance(prev_failures, int):
                            failures = prev_failures + 1
                elif self._active_remaining(existing, now) is not None:
                    prev_failures = existing.get("failures")
                    if not isinstance(prev_failures, bool) and isinstance(prev_failures, int):
                        failures = prev_failures + 1

            entry: dict[str, Any] = {
                "kind": "http_4xx",
                "status_code": int(status_code),
                "failures": failures,
                "last_failure_at": round(now, 3),
                "scope": scope,
            }
            if failures >= max(1, int(threshold)):
                ttl = min(max(1.0, float(cooldown_seconds)), MAX_QUOTA_TTL_SECONDS)
                entry["until"] = round(now + ttl, 3)
                entry["reason"] = reason or f"HTTP {status_code} repeated {failures} times"
            cleaned[source] = entry
            self._write(cleaned)
            return dict(entry)

    def record_http_success(self, source: str, *, scope: str = "") -> bool:
        """Clear any recorded 4xx rejection streak/cooldown for ``source``."""
        with _CACHE_LOCK:
            if not self.path.is_file():
                return False
            data = self._read()
            entry = data.get(source)
            if not isinstance(entry, dict) or entry.get("kind") != "http_4xx":
                return False
            if scope and str(entry.get("scope") or "") != scope:
                return False
            del data[source]
            self._write(data)
            return True

    def clear(self, source: Optional[str] = None) -> bool:
        """Clear one source's cached quota cooldown, or the entire cache."""
        with _CACHE_LOCK:
            if source is None:
                target = self.path
                if not target.is_file():
                    return False
                try:
                    target.unlink()
                    return True
                except OSError:
                    return False
            data = self._read()
            if source not in data:
                return False
            del data[source]
            self._write(data)
            return True


__all__ = [
    "HTTP_4XX_COOLDOWN_SECONDS",
    "HTTP_4XX_FAILURE_THRESHOLD",
    "HTTP_4XX_WINDOW_SECONDS",
    "MAX_QUOTA_TTL_SECONDS",
    "QUOTA_FILENAME",
    "QuotaCache",
    "format_quota_wait",
    "scope_fingerprint",
]
