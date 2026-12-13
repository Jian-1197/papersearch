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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..core.config import Settings
from ..core.identity import conflicting_ids, matching_keys, publication_ids
from ..core.io import atomic_write_json
from ..core.model import Paper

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

    # Persist the identifying evidence behind each alias. A None owner means
    # two incompatible works shared this alias, so it cannot decide a match.
    key_ids: dict[str, dict[str, str] | None] = field(default_factory=dict)

    def observe(self, paper: Paper, timestamp: str) -> bool:
        keys = matching_keys(paper, fuzzy=True)
        known = False
        ids = publication_ids(keys)
        for key in keys:
            owner = self.key_ids.get(key, {})
            if owner is None or conflicting_ids(owner, ids):
                self.key_ids[key] = None
            else:
                known |= key in self.seen
                self.key_ids[key] = owner | ids
            self.seen.pop(key, None)
            self.seen[key] = timestamp
        return not known

    def trim(self) -> None:
        self.seen = _trim_seen(self.seen, MAX_SEEN_KEYS)
        self.key_ids = {k: v for k, v in self.key_ids.items() if k in self.seen}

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
        except (OSError, ValueError) as exc:
            raise ValueError(f"cannot read watch history at {self.path}: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("watches"), list):
            raise ValueError(f"invalid watch history at {self.path}")
        watches: dict[str, Watch] = {}
        for item in payload.get("watches", []):
            if not isinstance(item, dict) or not isinstance(item.get("topic"), str) or not item["topic"].strip():
                raise ValueError(f"invalid watch entry at {self.path}")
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
            owners = item.get("key_ids", item.get("title_ids"))
            key_ids = {}
            if isinstance(owners, dict):
                for key, ids in owners.items():
                    if key in seen and (ids is None or isinstance(ids, dict)):
                        key_ids[key] = ids
            else:
                # Legacy files stored unassociated keys. Keep title-only history,
                # but never guess that a title belongs to a newly encountered DOI.
                if any(k.startswith("doi:") for k in seen):
                    key_ids = {k: None for k in seen if k.startswith("ntitle:")}
            watch = Watch(
                key_ids=key_ids,
                topic=item["topic"],
                sources=list(item.get("sources") or []),
                last_checked=item.get("last_checked", ""),
                created=item.get("created", ""),
                seen=seen,
            )
            watches[watch.topic.casefold()] = watch
        return watches

    def _save(self, watches: dict[str, Watch]) -> None:
        payload = {
            "version": 2,
            "watches": [
                {
                    "topic": watch.topic,
                    "sources": list(watch.sources),
                    "last_checked": watch.last_checked,
                    "created": watch.created,
                    "seen": dict(watch.seen),
                    "key_ids": watch.key_ids,
                }
                for watch in watches.values()
            ],
        }
        atomic_write_json(self.path, payload, prefix=".watch.", suffix=".part")

    # -- operations -------------------------------------------------------

    def list(self) -> list[dict]:
        return [watch.to_dict() for watch in self._load().values()]

    def add(self, topic: str, *, sources: Optional[list[str]] = None) -> dict:
        if not topic.strip():
            raise ValueError("watch topic must not be blank")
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
        self, topic: Optional[str], *, limit: int = 5, timeout: float = 35.0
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
            fresh = [paper for paper in outcome.papers if watch.observe(paper, now)]
            watch.trim()
            watch.last_checked = now
            results.append(
                {
                    "topic": watch.topic,
                    "new": len(fresh),
                    "total": len(outcome.papers),
                    "errors": outcome.errors,
                    "source_status": dict(outcome.source_status),
                    "papers": [paper.to_dict() for paper in fresh],
                }
            )

        if selected:
            self._save(watches)
        return results
