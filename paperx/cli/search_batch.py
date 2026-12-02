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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from ..core.io import atomic_write_json

from ..core.health import batch_retry_after, build_health
from ..core.model import postprocess_papers
from ..sources import SearchResult, search_all_sync
from .search_options import (
    DEFAULT_LIMIT,
    DEFAULT_TIMEOUT,
    SearchOptions,
    validate_search_options,
)

SCHEMA_VERSION = 1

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
    opts: SearchOptions

    @property
    def sources(self) -> tuple[str, ...]:
        return self.opts.sources

    @property
    def limit(self) -> int:
        return self.opts.limit

    @property
    def year(self) -> Optional[int | str]:
        return self.opts.year

    @property
    def timeout(self) -> float:
        return self.opts.timeout

    @property
    def sort(self) -> str:
        return self.opts.sort

    @property
    def min_citations(self) -> Optional[int]:
        return self.opts.min_citations

    @property
    def filter(self) -> str:
        return self.opts.filter

    @property
    def merge_fuzzy(self) -> bool:
        return self.opts.merge_fuzzy

    @property
    def options(self) -> dict[str, Any]:
        return self.opts.to_options_dict()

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
    merge_fuzzy: bool = False,
) -> list[dict[str, Any]]:
    """Read a JSON array or JSONL file and return validated query options.

    Object entries accept only ``id``, ``query``, ``sources``, ``limit``,
    ``year``, ``timeout``, ``sort``, ``min_citations``, ``filter`` and
    ``merge_fuzzy``. String entries use the supplied defaults.
    """
    defaults = _validate_options(
        sources=sources,
        limit=limit,
        year=None,
        timeout=timeout,
        sort=sort,
        min_citations=min_citations,
        merge_fuzzy=merge_fuzzy,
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
    merge_fuzzy: bool = False,
    resume: bool = True,
    trust_empty: bool = False,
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
        merge_fuzzy=merge_fuzzy,
    )
    raw_specs = load_queries(
        input_path,
        sources=defaults.sources,
        limit=limit,
        timeout=timeout,
        sort=sort,
        min_citations=min_citations,
        merge_fuzzy=merge_fuzzy,
    )
    specs = [
        _QuerySpec(
            identifier=item["id"],
            query=item["query"],
            opts=_validate_options(
                sources=item["sources"],
                limit=item["limit"],
                year=item["year"],
                timeout=item["timeout"],
                sort=item.get("sort", "relevance"),
                min_citations=item.get("min_citations"),
                filter_expr=item.get("filter"),
                merge_fuzzy=item.get("merge_fuzzy", False),
            ),
        )
        for item in raw_specs
    ]
    destination = Path(output_path)
    if Path(input_path).resolve() == destination.resolve():
        raise BatchInputError("output must differ from the query input file")
    config = defaults.to_options_dict()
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
        cached = _matching_success(
            cached_by_id.get(spec.identifier),
            spec,
            now=clock(),
            trust_empty=trust_empty,
        )
        if cached is not None:
            document["queries"][entry_index(document, spec.identifier)] = cached
            _refresh_summary(document)
            _atomic_save(destination, document)
            continue

        try:
            extra_kwargs = spec.opts.to_search_kwargs()
            extra_kwargs.pop("limit", None)
            extra_kwargs.pop("timeout", None)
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
            elif not papers:
                status = "empty"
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
    merge_fuzzy: Any = False,
) -> SearchOptions:
    try:
        return validate_search_options(
            sources=sources,
            limit=limit,
            year=year,
            timeout=timeout,
            sort=sort,
            min_citations=min_citations,
            filter_expr=filter_expr,
            merge_fuzzy=merge_fuzzy,
        )
    except ValueError as exc:
        raise BatchInputError(str(exc)) from exc


def _parse_query(raw: Any, position: int, defaults: SearchOptions) -> _QuerySpec:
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
            "merge_fuzzy",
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
        sources=item.get("sources", defaults.sources),
        limit=item.get("limit", defaults.limit),
        year=item.get("year"),
        timeout=item.get("timeout", defaults.timeout),
        sort=item.get("sort", defaults.sort),
        min_citations=item.get("min_citations", defaults.min_citations),
        filter_expr=item.get("filter"),
        merge_fuzzy=item.get("merge_fuzzy", defaults.merge_fuzzy),
    )
    return _QuerySpec(
        identifier=identifier.strip(),
        query=query.strip(),
        opts=options,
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
    trust_empty: bool = False,
) -> Optional[dict[str, Any]]:
    if not isinstance(item, dict):
        return None
    status = item.get("status")
    item_options = item.get("options")
    papers = item.get("papers")
    errors = item.get("errors")
    if (
        status not in {"ok", "empty", "partial", "cached"}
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
    if status in {"ok", "empty"} and errors:
        return None
    if status == "empty" and not trust_empty:
        return None
    if status == "partial" and not papers:
        return None
    if status == "cached" and errors and not papers:
        return None
    if status == "cached" and not papers and not trust_empty:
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
    counts = {status: 0 for status in ("pending", "ok", "empty", "partial", "error", "cached")}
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
        "completed": (
            counts["ok"]
            + counts["empty"]
            + counts["partial"]
            + counts["error"]
            + counts["cached"]
        ),
        "papers": sum(len(entry["papers"]) for entry in queries),
        "source_errors": sum(len(entry["errors"]) for entry in queries),
    }


def _atomic_save(path: Path, document: dict[str, Any]) -> None:
    atomic_write_json(
        path,
        document,
        allow_nan=False,
        trailing_newline=True,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )


__all__ = [
    "BatchInputError",
    "DEFAULT_LIMIT",
    "DEFAULT_TIMEOUT",
    "SCHEMA_VERSION",
    "load_queries",
    "run_batch",
]
