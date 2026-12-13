"""Watch, configuration and artifact store commands."""

from __future__ import annotations

from typing import Any

from ..core.io import format_bytes
from ..core.store import Store
from ..sources import SOURCES
from .outcome import Outcome, usage_error
from .policy import exit_code_for
from .search_options import parse_sources_value

# -- watch -----------------------------------------------------------------


def cmd_watch(args: Any) -> Outcome:
    """Topic watches: a stored query plus a last-checked timestamp."""
    from .watch import WatchStore

    watches = WatchStore.from_settings()

    if args.action == "list":
        return Outcome(payload={"watches": watches.list()}, kind="watch-list")

    if args.action == "add":
        if not args.topic:
            raise SystemExit(usage_error("watch add needs a topic"))
        try:
            selected_sources = list(
                parse_sources_value(
                    getattr(args, "sources", None) or None,
                    default_to_all=False,
                    allow_empty=True,
                )
            )
        except ValueError as exc:
            raise SystemExit(usage_error(str(exc)))
        record = watches.add(args.topic, sources=selected_sources or None)
        return Outcome(payload={"watch": record}, kind="watch-add")

    if args.action == "remove":
        if not args.topic:
            raise SystemExit(usage_error("watch remove needs a topic"))
        if watches.remove(args.topic):
            return Outcome(payload={"removed": args.topic}, kind="watch-remove")
        return Outcome(
            payload={"error": f"no watch for {args.topic!r}"},
            kind="watch-remove",
            exit_code=exit_code_for("watch-remove", found=False),
        )

    if args.action == "check":
        try:
            results = watches.check(args.topic, limit=args.limit, timeout=args.timeout)
        except KeyError as exc:
            # A typo'd topic must not look like "no new papers" (exit 0).
            return Outcome(
                payload={"topic": args.topic, "error": str(exc.args[0])},
                kind="watch-check",
                exit_code=exit_code_for("watch-check", found=False, error_kind="not_found"),
            )
        has_source_errors = any(bool(item.get("errors")) for item in results)
        found = any(int(item.get("total") or 0) > 0 for item in results)
        return Outcome(
            payload={"results": results},
            kind="watch-check",
            exit_code=exit_code_for(
                "watch-check",
                found=found,
                has_source_errors=has_source_errors,
                strict=bool(getattr(args, "fail_on_source_error", False)),
            ),
        )

    raise SystemExit(usage_error(f"unknown watch action {args.action!r}"))


# -- config ----------------------------------------------------------------


def cmd_config(args: Any) -> Outcome:
    """Read or write the user config file.

    A command beats a documented environment variable here because the value
    has to survive across shells, IDE terminals and scheduled tasks; 'setx'
    only affects processes started afterwards, which fails silently once and
    then looks like a bug in the tool.
    """
    from ..core.userconfig import (
        KNOWN_KEYS,
        config_path,
        is_secret_key,
        load,
        mask_secret,
        redact_values,
        set_value,
        unset_value,
    )

    if args.action == "path":
        return Outcome(payload={"path": str(config_path())}, kind="config-path")

    if args.action == "list":
        reveal = bool(getattr(args, "reveal", False))
        raw_values = load()
        return Outcome(
            payload={
                "path": str(config_path()),
                "values": raw_values if reveal else redact_values(raw_values),
                "known": KNOWN_KEYS,
            },
            kind="config-list",
        )

    if args.action == "set":
        if not args.key or args.value is None:
            raise SystemExit(usage_error("config set needs a key and a value"))
        try:
            path = set_value(args.key, args.value)
        except KeyError as exc:
            raise SystemExit(usage_error(str(exc.args[0] if exc.args else exc)))
        key = args.key.strip().lower().replace("-", "_")
        _invalidate_quota_for_config_key(key)
        display_value = mask_secret(args.value) if is_secret_key(key) else args.value
        return Outcome(
            payload={"path": str(path), "key": key, "value": display_value},
            kind="config-set",
        )

    if args.action == "unset":
        if not args.key:
            raise SystemExit(usage_error("config unset needs a key"))
        key = args.key.strip().lower().replace("-", "_")
        if key in {"quota", "quota_cache"}:
            from ..core.quota import QuotaCache

            removed = QuotaCache().clear()
            return Outcome(
                payload={"key": key, "removed": removed},
                kind="config-unset",
                exit_code=exit_code_for("config-unset", found=removed),
            )
        if key.endswith("_quota"):
            source_name = key[: -len("_quota")]
            if source_name in SOURCES:
                from ..core.quota import QuotaCache

                removed = QuotaCache().clear(source_name)
                return Outcome(
                    payload={"key": key, "removed": removed},
                    kind="config-unset",
                    exit_code=exit_code_for("config-unset", found=removed),
                )
        removed = unset_value(args.key)
        if removed:
            _invalidate_quota_for_config_key(key)
        return Outcome(
            payload={"key": key, "removed": removed},
            kind="config-unset",
            exit_code=exit_code_for("config-unset", found=removed),
        )

    if args.action == "get":
        if not args.key:
            raise SystemExit(usage_error("config get needs a key"))
        values = load()
        key = args.key.lower().replace("-", "_")
        if key not in values:
            return Outcome(
                payload={"key": key, "value": None},
                kind="config-get",
                exit_code=exit_code_for("config-get", found=False),
            )
        reveal = bool(getattr(args, "reveal", False))
        raw_value = values[key]
        display_value = raw_value if (reveal or not is_secret_key(key)) else mask_secret(raw_value)
        return Outcome(payload={"key": key, "value": display_value}, kind="config-get")

    raise SystemExit(usage_error(f"unknown config action {args.action!r}"))


def _invalidate_quota_for_config_key(key: str) -> None:
    from ..core.userconfig import quota_sources_for_key

    targets = quota_sources_for_key(key)
    if not targets:
        return
    from ..core.quota import QuotaCache

    cache = QuotaCache()
    for name in targets:
        cache.clear(name)


# -- store -----------------------------------------------------------------


def cmd_store(args: Any) -> Outcome:
    """Inspect or clean the artifact store."""
    store = Store.from_settings()

    if args.action == "stats":
        stats = store.stats()
        kinds: dict[str, int] = {}
        for kind, _payload in store.iter_index():
            kinds[kind] = kinds.get(kind, 0) + 1
        return Outcome(
            payload={
                "root": str(store.root),
                "objects": stats["objects"],
                "bytes": stats["bytes"],
                "human": format_bytes(stats["bytes"]),
                "by_kind": kinds,
            },
            kind="store-stats",
        )

    if args.action == "gc":
        return Outcome(
            payload=store.gc(dry_run=not args.yes),
            kind="store-gc",
        )

    raise SystemExit(usage_error(f"unknown store action {args.action!r}"))
