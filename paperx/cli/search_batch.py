"""Resumable, serial batch searches with an on-disk JSON journal.

This is an application service, not a connector: all network work is delegated
to ``search_all_sync``.  The output file is both the result and the resume
state.  Only successful entries whose effective options still match are reused.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from ..core.config import DEFAULT_SOURCES
from ..core.health import batch_retry_after, build_health
from ..core.model import SORT_CHOICES, postprocess_papers
from ..sources import (
    SOURCES,
    SearchResult,
    parse_year_range,
    search_all_sync,
    validate_source_filter,
)

SCHEMA_VERSION = 1
DEFAULT_LIMIT = 10
DEFAULT_TIMEOUT = 35.0

SearchFunction = Callable[..., SearchResult]


class BatchInputError(ValueError):
    """The query file or one of its entries is invalid."""


def _strip_timeout(options: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of option mapping without the runtime tuning 'timeout'."""
    return {k: v for k, v in options.items() if k != "timeout"}


@dataclass(frozen=True, slots=True)
class _QuerySpec:
    identifier: str
    query: str
    sources: tuple[str, ...]
    limit: int
    year: Optional[int | str]
    timeout: float
    sort: str = "relevance"
    min_citations: Optional[int] = None
    filter: str = ""

    @property
    def options(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "sources": list(self.sources),
            "limit": self.limit,
            "year": self.year,
            "timeout": self.timeout,
        }
        if self.sort != "relevance":
            opts["sort"] = self.sort
        if self.min_citations is not None:
            opts["min_citations"] = self.min_citations
        if self.filter:
            opts["filter"] = self.filter
        return opts

    @property
    def cache_key(self) -> str:
        return _fingerprint({"query": self.query, "options": _strip_timeout(self.options)})


def load_queries(
    input_path: str | os.PathLike[str],
    *,
    sources: Optional[str | Iterable[str]] = None,
    limit: int = DEFAULT_LIMIT,
    timeout: float = DEFAULT_TIMEOUT,
    sort: str = "relevance",
    min_citations: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Read a JSON array or JSONL file and return validated query options.

    Object entries accept only ``id``, ``query``, ``sources``, ``limit``,
    ``year``, ``timeout``, ``sort``, ``min_citations`` and ``filter``.
    String entries use the supplied defaults.
    """
    defaults = _validate_options(
        sources=sources,
        limit=limit,
        year=None,
        timeout=timeout,
        sort=sort,
        min_citations=min_citations,
    )
    path = Path(input_path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise BatchInputError(f"cannot read query file {path}: {exc}") from exc

    stripped = text.lstrip()
    if stripped.startswith("["):
        try:
            raw_items = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise BatchInputError(f"invalid JSON in {path}: {exc}") from exc
        if not isinstance(raw_items, list):
            raise BatchInputError(f"query file {path} must contain a JSON array")
        located = list(enumerate(raw_items, start=1))
    else:
        located = []
        for line_number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except (TypeError, ValueError) as exc:
                raise BatchInputError(
                    f"invalid JSONL in {path} at line {line_number}: {exc}"
                ) from exc
            located.append((line_number, item))

    specs: list[_QuerySpec] = []
    seen: set[str] = set()
    for position, raw in located:
        spec = _parse_query(raw, position, defaults)
        if spec.identifier in seen:
            raise BatchInputError(f"duplicate query id {spec.identifier!r}")
        seen.add(spec.identifier)
        specs.append(spec)
    return [
        {
            "id": spec.identifier,
            "query": spec.query,
            **spec.options,
            "cache_key": spec.cache_key,
        }
        for spec in specs
    ]


def run_batch(
    input_path: str | os.PathLike[str],
    output_path: str | os.PathLike[str],
    *,
    sources: Optional[str | Iterable[str]] = None,
    limit: int = DEFAULT_LIMIT,
    timeout: float = DEFAULT_TIMEOUT,
    sort: str = "relevance",
    min_citations: Optional[int] = None,
    resume: bool = True,
    search_fn: Optional[SearchFunction] = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Run queries serially, atomically saving after every completed item.

    ``KeyboardInterrupt`` is re-raised after recording the current item as
    pending; earlier items have already been persisted.  Ordinary exceptions
    affect only their query and never become resumeable successes.
    """
    defaults = _validate_options(
        sources=sources,
        limit=limit,
        year=None,
        timeout=timeout,
        sort=sort,
        min_citations=min_citations,
    )
    raw_specs = load_queries(
        input_path,
        sources=defaults["sources"],
        limit=limit,
        timeout=timeout,
        sort=sort,
        min_citations=min_citations,
    )
    specs = [
        _QuerySpec(
            identifier=item["id"],
            query=item["query"],
            sources=tuple(item["sources"]),
            limit=item["limit"],
            year=item["year"],
            timeout=item["timeout"],
            sort=item.get("sort", "relevance"),
            min_citations=item.get("min_citations"),
            filter=item.get("filter", ""),
        )
        for item in raw_specs
    ]
    destination = Path(output_path)
    if Path(input_path).resolve() == destination.resolve():
        raise BatchInputError("output must differ from the query input file")
    config = dict(defaults)
    fingerprint = _fingerprint(_strip_timeout(config))
    previous = _read_previous(destination) if resume else None
    can_resume = (
        isinstance(previous, dict)
        and previous.get("schema_version") == SCHEMA_VERSION
        and previous.get("config_fingerprint") == fingerprint
    )
    cached_by_id = _previous_by_id(previous) if can_resume else {}

    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "config": config,
        "config_fingerprint": fingerprint,
        "output": str(destination),
        "queries": [_pending(spec) for spec in specs],
    }
    searcher = search_fn if search_fn is not None else search_all_sync

    for spec, entry in zip(specs, document["queries"]):
        cached = _matching_success(cached_by_id.get(spec.identifier), spec, now=clock())
        if cached is not None:
            document["queries"][entry_index(document, spec.identifier)] = cached
            _refresh_summary(document)
            _atomic_save(destination, document)
            continue

        try:
            extra_kwargs: dict[str, Any] = {}
            if spec.year is not None:
                extra_kwargs["year"] = spec.year
            if spec.filter:
                extra_kwargs["filter"] = spec.filter
            result = searcher(
                spec.query,
                list(spec.sources),
                limit=spec.limit,
                timeout=spec.timeout,
                **extra_kwargs,
            )
            if not isinstance(result, SearchResult):
                raise TypeError("search_fn must return paperx.sources.SearchResult")
            papers = postprocess_papers(
                result.papers,
                sort=spec.sort,
                min_citations=spec.min_citations,
            )
            health = result.health or build_health(
                result.per_source, result.errors, result.source_status
            )
            if result.errors and papers:
                status = "partial"
            elif result.errors:
                status = "error"
            else:
                status = "ok"
            entry.update(
                status=status,
                papers=[paper.to_dict() for paper in papers],
                per_source=dict(result.per_source),
                errors=dict(result.errors),
                source_status=dict(result.source_status),
                error="one or more sources failed" if status == "error" else None,
                completed_at=round(float(clock()), 3),
                retry_after=batch_retry_after(health) if status == "partial" else None,
            )
        except KeyboardInterrupt:
            _refresh_summary(document)
            _atomic_save(destination, document)
            raise
        except Exception as exc:
            entry.update(
                status="error",
                papers=[],
                per_source={},
                errors={},
                source_status={},
                error=f"{type(exc).__name__}: {exc}",
                completed_at=round(float(clock()), 3),
                retry_after=None,
            )
        _refresh_summary(document)
        _atomic_save(destination, document)

    _refresh_summary(document)
    if not specs:
        _atomic_save(destination, document)
    document["output"] = str(destination)
    return document


def _validate_options(
    *,
    sources: Optional[str | Iterable[str]],
    limit: Any,
    year: Any,
    timeout: Any,
    sort: Any = "relevance",
    min_citations: Any = None,
    filter_expr: Any = None,
) -> dict[str, Any]:
    if sources is None:
        names = tuple(DEFAULT_SOURCES)
    elif isinstance(sources, str):
        names = tuple(part.strip() for part in sources.split(","))
    else:
        try:
            raw_names = tuple(sources)
        except TypeError as exc:
            raise BatchInputError("sources must be a comma-separated string or an array") from exc
        if any(not isinstance(name, str) for name in raw_names):
            raise BatchInputError("every source must be a string")
        names = tuple(name.strip() for name in raw_names)
    if not names or any(not name for name in names):
        raise BatchInputError("sources must contain at least one non-empty source name")
    if len(set(names)) != len(names):
        raise BatchInputError("sources must not contain duplicates")
    unknown = [name for name in names if name not in SOURCES]
    if unknown:
        raise BatchInputError(f"unknown source(s): {', '.join(unknown)}")

    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise BatchInputError("limit must be a positive integer")
    try:
        parsed_year = parse_year_range(year)
    except ValueError as exc:
        raise BatchInputError(str(exc)) from exc
    normalized_year: Optional[int | str] = (
        parsed_year.canonical if parsed_year is not None else None
    )
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise BatchInputError("timeout must be a positive finite number")
    normalized_timeout = float(timeout)
    if not math.isfinite(normalized_timeout) or normalized_timeout <= 0:
        raise BatchInputError("timeout must be a positive finite number")

    if not isinstance(sort, str) or sort not in SORT_CHOICES:
        raise BatchInputError(
            f"sort must be one of: {', '.join(SORT_CHOICES)}"
        )
    if min_citations is not None and (
        isinstance(min_citations, bool)
        or not isinstance(min_citations, int)
        or min_citations < 0
    ):
        raise BatchInputError("min_citations must be a non-negative integer")

    cleaned_filter = ""
    if filter_expr is not None:
        try:
            cleaned_filter = validate_source_filter(names, filter_expr)
        except ValueError as exc:
            raise BatchInputError(str(exc)) from exc

    opts: dict[str, Any] = {
        "sources": list(names),
        "limit": limit,
        "year": normalized_year,
        "timeout": normalized_timeout,
    }
    if sort != "relevance":
        opts["sort"] = sort
    if min_citations is not None:
        opts["min_citations"] = min_citations
    if cleaned_filter:
        opts["filter"] = cleaned_filter
    return opts


def _parse_query(raw: Any, position: int, defaults: dict[str, Any]) -> _QuerySpec:
    if isinstance(raw, str):
        item: dict[str, Any] = {"query": raw}
    elif isinstance(raw, dict):
        item = raw
        allowed = {
            "id",
            "query",
            "sources",
            "limit",
            "year",
            "timeout",
            "sort",
            "min_citations",
            "filter",
        }
        unknown = sorted(set(item) - allowed)
        if unknown:
            raise BatchInputError(
                f"query {position} has unknown field(s): {', '.join(unknown)}"
            )
    else:
        raise BatchInputError(f"query {position} must be a string or an object")

    query = item.get("query")
    if not isinstance(query, str) or not query.strip():
        raise BatchInputError(f"query {position} must have a non-empty string query")
    identifier = item.get("id", f"q{position:03d}")
    if not isinstance(identifier, str) or not identifier.strip():
        raise BatchInputError(f"query {position} must have a non-empty string id")
    options = _validate_options(
        sources=item.get("sources", defaults["sources"]),
        limit=item.get("limit", defaults["limit"]),
        year=item.get("year"),
        timeout=item.get("timeout", defaults["timeout"]),
        sort=item.get("sort", defaults.get("sort", "relevance")),
        min_citations=item.get("min_citations", defaults.get("min_citations")),
        filter_expr=item.get("filter"),
    )
    return _QuerySpec(
        identifier=identifier.strip(),
        query=query.strip(),
        sources=tuple(options["sources"]),
        limit=options["limit"],
        year=options["year"],
        timeout=options["timeout"],
        sort=options.get("sort", "relevance"),
        min_citations=options.get("min_citations"),
        filter=options.get("filter", ""),
    )


def _fingerprint(value: Any) -> str:
    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _pending(spec: _QuerySpec) -> dict[str, Any]:
    return {
        "id": spec.identifier,
        "query": spec.query,
        "options": spec.options,
        "cache_key": spec.cache_key,
        "status": "pending",
        "papers": [],
        "per_source": {},
        "errors": {},
        "source_status": {},
        "error": None,
        "completed_at": None,
        "retry_after": None,
    }


def _read_previous(path: Path) -> Optional[dict[str, Any]]:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BatchInputError(f"cannot resume from invalid output file {path}: {exc}") from exc
    return payload if isinstance(payload, dict) else None


def _previous_by_id(payload: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("queries"), list):
        return {}
    return {
        item["id"]: item
        for item in payload["queries"]
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _matching_success(
    item: Any,
    spec: _QuerySpec,
    *,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    status = item.get("status")
    item_options = item.get("options")
    papers = item.get("papers")
    errors = item.get("errors")
    if (
        status not in {"ok", "partial", "cached"}
        or item.get("query") != spec.query
        or not isinstance(item_options, dict)
        or _strip_timeout(item_options) != _strip_timeout(spec.options)
        or item.get("cache_key") != spec.cache_key
        or not isinstance(papers, list)
        or not isinstance(item.get("per_source"), dict)
        or not isinstance(errors, dict)
        or item.get("error") is not None
    ):
        return None
    if status == "ok" and errors:
        return None
    if status == "partial" and not papers:
        return None
    if status == "cached" and errors and not papers:
        return None
    # A partial result (including one already promoted to 'cached' on an earlier
    # resume) only stays valid inside its retry_after window; transient partial
    # failures without a server retry window are always retried.
    if status == "partial" or (status == "cached" and errors):
        completed_at = item.get("completed_at")
        retry_after = item.get("retry_after")
        if (
            isinstance(completed_at, bool)
            or not isinstance(completed_at, (int, float))
            or not math.isfinite(completed_at)
            or isinstance(retry_after, bool)
            or not isinstance(retry_after, (int, float))
            or not math.isfinite(retry_after)
            or retry_after <= 0
        ):
            return None
        current_time = time.time() if now is None else float(now)
        if current_time >= float(completed_at) + float(retry_after):
            return None
    cached = copy.deepcopy(item)
    cached.setdefault("source_status", {})
    cached["status"] = "cached"
    return cached


def entry_index(document: dict[str, Any], identifier: str) -> int:
    for index, entry in enumerate(document["queries"]):
        if entry["id"] == identifier:
            return index
    raise KeyError(identifier)  # pragma: no cover - internal invariant


def _refresh_summary(document: dict[str, Any]) -> None:
    queries = document["queries"]
    counts = {status: 0 for status in ("pending", "ok", "partial", "error", "cached")}
    for entry in queries:
        counts[entry["status"]] += 1
    failed = counts["error"]
    document["failed"] = failed
    document["source_errors"] = {
        entry["id"]: dict(entry["errors"]) for entry in queries if entry["errors"]
    }
    document["stats"] = {
        "total": len(queries),
        **counts,
        "failed": failed,
        "completed": counts["ok"] + counts["partial"] + counts["error"] + counts["cached"],
        "papers": sum(len(entry["papers"]) for entry in queries),
        "source_errors": sum(len(entry["errors"]) for entry in queries),
    }


def _atomic_save(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staging = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(document, handle, indent=2, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, path)
    except BaseException:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise


__all__ = [
    "BatchInputError",
    "DEFAULT_LIMIT",
    "DEFAULT_TIMEOUT",
    "SCHEMA_VERSION",
    "load_queries",
    "run_batch",
]
