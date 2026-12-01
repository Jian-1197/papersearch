"""Persistent per-source quota cooldown cache under PAPERX_HOME.

Only server-evidenced quota exhaustions (X-RateLimit-Reset or a long
Retry-After, surfaced as QuotaExhausted) are recorded here -- transient 429s,
timeouts and network errors are never cached.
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

    def active(self, source: str, *, scope: str = "") -> Optional[tuple[float, str]]:
        """Return ``(remaining_seconds, reason)`` if ``source`` is in cooldown."""
        with _CACHE_LOCK:
            data = self._read()
        entry = data.get(source)
        if not isinstance(entry, dict):
            return None
        if scope and str(entry.get("scope") or "") != scope:
            return None
        until = entry.get("until")
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            return None
        remaining = float(until) - self._clock()
        if not math.isfinite(remaining) or remaining <= 0:
            return None
        return remaining, str(entry.get("reason") or "quota exhausted")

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
            cleaned = {
                k: v
                for k, v in data.items()
                if isinstance(v.get("until"), (int, float))
                and not isinstance(v.get("until"), bool)
                and float(v["until"]) > now
            }
            cleaned[source] = {
                "until": round(now + ttl, 3),
                "reason": reason,
                "scope": scope,
            }
            self._write(cleaned)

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
    "MAX_QUOTA_TTL_SECONDS",
    "QUOTA_FILENAME",
    "QuotaCache",
    "format_quota_wait",
    "scope_fingerprint",
]
