"""Topic watches: a saved query plus the timestamp of the last check.

Deliberately not a daemon and not a cron. The file on disk is the whole state,
so 'watch check' works from a scheduled task, a shell loop, or by hand, and no
background process has to be alive for a watch to mean anything.

Storage: '<PAPERX_HOME>/watch.json', written atomically via temp + replace --
the same reason every other write in this project does it: a crash mid-write
must not leave a file that fails to parse on the next run.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..core.config import Settings

MAX_SEEN_KEYS = 2000


def _trim_seen(seen: dict[str, str], max_entries: int = MAX_SEEN_KEYS) -> dict[str, str]:
    """Keep the most recently seen keys, breaking timestamp ties by insertion order."""
    if max_entries <= 0:
        return {}
    if len(seen) <= max_entries:
        return seen
    ordered = sorted(enumerate(seen.items()), key=lambda item: (item[1][1], item[0]))
    return dict(entry for _, entry in ordered[-max_entries:])


@dataclass(slots=True)
class Watch:
    """One saved topic."""

    topic: str
    sources: list[str] = field(default_factory=list)
    last_checked: str = ""
    created: str = ""
    seen: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "topic": self.topic,
            "sources": list(self.sources),
            "last_checked": self.last_checked,
            "created": self.created,
            "seen": len(self.seen),
        }


class WatchStore:
    """The JSON file that holds every watch."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @classmethod
    def from_settings(cls, settings: Optional[Settings] = None) -> "WatchStore":
        resolved = (settings or Settings.resolve()).ensure()
        return cls(resolved.home / "watch.json")

    # -- persistence ------------------------------------------------------

    def _load(self) -> dict[str, Watch]:
        if not self.path.is_file():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # A corrupt file must not be fatal: it is a cache of what the user
            # asked to follow, not the data itself.
            return {}

        watches: dict[str, Watch] = {}
        for item in payload.get("watches", []):
            if not isinstance(item, dict) or not item.get("topic"):
                continue
            raw_seen = item.get("seen")
            seen: dict[str, str] = {}
            if isinstance(raw_seen, dict):
                for k, ts in raw_seen.items():
                    if isinstance(k, str) and k:
                        seen[k] = str(ts or "")
            elif isinstance(raw_seen, list):
                fallback_ts = str(item.get("last_checked") or item.get("created") or "")
                for k in raw_seen:
                    if isinstance(k, str) and k:
                        seen[k] = fallback_ts
            watch = Watch(
                topic=item["topic"],
                sources=list(item.get("sources") or []),
                last_checked=item.get("last_checked", ""),
                created=item.get("created", ""),
                seen=seen,
            )
            watches[watch.topic.casefold()] = watch
        return watches

    def _save(self, watches: dict[str, Watch]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 2,
            "watches": [
                {
                    "topic": watch.topic,
                    "sources": list(watch.sources),
                    "last_checked": watch.last_checked,
                    "created": watch.created,
                    "seen": dict(watch.seen),
                }
                for watch in watches.values()
            ],
        }
        descriptor, staging = tempfile.mkstemp(
            dir=self.path.parent, prefix=".watch.", suffix=".part"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(staging, self.path)
        except BaseException:
            try:
                os.unlink(staging)
            except OSError:
                pass
            raise

    # -- operations -------------------------------------------------------

    def list(self) -> list[dict]:
        return [watch.to_dict() for watch in self._load().values()]

    def add(self, topic: str, *, sources: Optional[list[str]] = None) -> dict:
        watches = self._load()
        key = topic.casefold()
        watch = watches.get(key)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if watch is None:
            watch = Watch(topic=topic, sources=list(sources or []), created=now)
            watches[key] = watch
        elif sources:
            # Re-adding an existing watch updates its source list rather than
            # creating a duplicate, which matches how people actually retry.
            watch.sources = list(sources)
        self._save(watches)
        return watch.to_dict()

    def remove(self, topic: str) -> bool:
        watches = self._load()
        if topic.casefold() not in watches:
            return False
        del watches[topic.casefold()]
        self._save(watches)
        return True

    def check(
        self, topic: Optional[str], *, limit: int = 5, timeout: float = 60.0
    ) -> list[dict]:
        """Search every watch (or one) and report papers not seen before.

        A paper is "new" when its dedupe key is absent from the watch's 'seen'
        list. The list is capped so the file does not grow without bound.

        Raises:
            KeyError: when 'topic' is given but no such watch exists. A typo'd
                topic and an empty watch list are different situations; the
                previous version silently returned [] for both, which made
                'watch check <typo>' look like "nothing new" instead of
                "nothing to check".
        """
        from ..sources import search_all_sync

        watches = self._load()
        if topic is not None and topic.casefold() not in watches:
            raise KeyError(f"no watch for {topic!r}; use 'paperx watch list' to see them")
        selected = (
            [watches[topic.casefold()]] if topic
            else list(watches.values())
        )

        results: list[dict] = []
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for watch in selected:
            outcome = search_all_sync(
                watch.topic,
                watch.sources or None,
                limit=limit,
                timeout=timeout,
            )
            fresh = []
            for paper in outcome.papers:
                id_keys = paper.identity_keys()
                is_seen = any(k in watch.seen for k in id_keys) or (paper.key() in watch.seen)
                if not is_seen:
                    fresh.append(paper)
                for k in id_keys:
                    watch.seen.pop(k, None)
                    watch.seen[k] = now
            watch.seen = _trim_seen(watch.seen, MAX_SEEN_KEYS)
            watch.last_checked = now
            results.append(
                {
                    "topic": watch.topic,
                    "new": len(fresh),
                    "total": len(outcome.papers),
                    "errors": outcome.errors,
                    "papers": [paper.to_dict() for paper in fresh],
                }
            )

        if selected:
            self._save(watches)
        return results
