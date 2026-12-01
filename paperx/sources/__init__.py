"""The search layer: eight sources, one query, one deduplicated list.

Design rules this module enforces:

* **A failed source is not a failed search.** One provider being down, rate
  limited or returning garbage subtracts a column from the result set; it does
  not raise into the caller. Every failure lands in 'SearchResult.errors'
  keyed by source name, alongside the papers the other eight returned.
* **Priority order is the source order.** 'dedupe' keeps the first record it
  sees, and arXiv/CORE records carry better 'pdf_url' values than aggregator
  copies, so the default ordering is core.config.DEFAULT_SOURCES.
* **One host gate, shared.** 'acm' and 'crossref' both call api.crossref.org and
  therefore share a limiter. That only works because every connector is built
  with the same RateLimiterRegistry -- see 'default_registry'.
* **Concurrency is threads, not asyncio, inside the connectors.** The nine
  connectors are synchronous 'requests' code; 'search_all' fans out with
  'asyncio.to_thread' and lets core's threading.Lock-based limiters serialise
  same-host calls correctly.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence, Union

from ..core.config import DEFAULT_SOURCES
from ..core.health import SourceHealth, build_health
from ..core.http import status_map_from_errors
from ..core.model import Paper, dedupe, postprocess_papers
from ..core.ratelimit import RateLimiterRegistry
from .acm import ACMSearcher
from .arxiv import ArxivSearcher
from .base import (
    FILTER_SUPPORTED_SOURCES,
    BaseSource,
    Source,
    YearRange,
    default_registry,
    parse_year_range,
    request_budget,
    validate_source_filter,
)
from .core import CORESearcher
from .crossref import CrossRefSearcher
from .europepmc import EuropePMCSearcher
from .openalex import OpenAlexSearcher
from .openalex_relations import OpenAlexRelationError, normalize_identifier, related_works
from .openreview import OpenReviewError, OpenReviewSearcher
from .zenodo import ZenodoSearcher

logger = logging.getLogger(__name__)

#: Worker threads for connector searches. 'asyncio.to_thread' uses the loop's
#: default executor, and 'asyncio.run' *joins* the default executor's threads
#: on shutdown -- so a source that blew its wall-clock budget kept the whole
#: CLI alive for as long as it felt like running. This executor overrides
#: thread creation to make daemon threads and is never joined; a timed-out
#: connector dies with the process instead of holding it hostage.
class _DaemonExecutor(ThreadPoolExecutor):
    """A ThreadPoolExecutor whose worker threads are daemon threads.

    'concurrent.futures' registers an atexit hook that joins its non-daemon
    workers, which reintroduces exactly the shutdown hang this exists to fix.
    The override mirrors CPython 3.11's '_adjust_thread_count' line for line
    except that the worker thread is created with daemon=True and is never
    registered in '_threads_queues' (the atexit join table).
    """

    def _adjust_thread_count(self) -> None:  # noqa: N802 - stdlib naming
        import concurrent.futures.thread as _cf_thread
        import threading

        # if idle threads are available, don't spin new threads
        if self._idle_semaphore.acquire(timeout=0):
            return

        # When the executor gets lost, the weakref callback will wake up
        # the worker threads.
        def weakref_cb(_, q=self._work_queue):
            q.put(None)

        num_threads = len(self._threads)
        if num_threads < self._max_workers:
            thread_name = f"{self._thread_name_prefix}_{num_threads}"
            thread = threading.Thread(
                name=thread_name,
                target=_cf_thread._worker,
                args=(
                    weakref.ref(self, weakref_cb),
                    self._work_queue,
                    self._initializer,
                    self._initargs,
                ),
                daemon=True,
            )
            thread.start()
            self._threads.add(thread)
            # Deliberately NOT added to _threads_queues: that table is what
            # the module's atexit hook joins, and joining is the hang.


_EXECUTOR = _DaemonExecutor(
    max_workers=max(8, len(DEFAULT_SOURCES)), thread_name_prefix="paperx-src"
)

#: Registry of the eight connectors, in default priority order.
#:
#: Ordered to match core.config.DEFAULT_SOURCES: the tuple is the policy, this
#: mapping is the implementation, and 'verify_sources' asserts they agree.
SOURCES: dict[str, type[BaseSource]] = {
    "arxiv": ArxivSearcher,
    "openreview": OpenReviewSearcher,
    "acm": ACMSearcher,
    "europepmc": EuropePMCSearcher,
    "openalex": OpenAlexSearcher,
    "crossref": CrossRefSearcher,
    "core": CORESearcher,
    "zenodo": ZenodoSearcher,
}

SourceSpec = Union[str, Source]


def available() -> tuple[str, ...]:
    """Names of every registered source, in priority order."""
    return tuple(SOURCES)


def build(
    name: str,
    *,
    registry: Optional[RateLimiterRegistry] = None,
    session: Any = None,
    **kwargs: Any,
) -> Source:
    """Instantiate one connector by name.

    Args:
        name: A key of 'SOURCES'.
        registry: Rate limiter registry; defaults to the process-wide one, which
            is what makes ACM and Crossref share a gate.
        session: An injected requests.Session, used by tests to avoid network.
        **kwargs: Forwarded to the connector constructor (e.g. 'api_key').

    Raises:
        KeyError: for an unknown source name.
    """
    try:
        factory = SOURCES[name]
    except KeyError:
        raise KeyError(
            f"unknown source {name!r}; available: {', '.join(available())}"
        ) from None
    return factory(registry=registry, session=session, **kwargs)


@dataclass(slots=True)
class SearchResult:
    """The outcome of one multi-source search.

    Attributes:
        papers: Deduplicated papers, in source-priority order.
        per_source: Raw record count per source, before deduplication. A source
            that failed reports 0 here and has an entry in 'errors'.
        errors: Source name -> "ExceptionType: message". Empty on a clean run.
        query: The query as submitted, kept for output/telemetry.
    """

    papers: list[Paper] = field(default_factory=list)
    per_source: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    query: str = ""
    source_status: dict[str, dict[str, Any]] = field(default_factory=dict)
    health: dict[str, SourceHealth] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.health:
            if not self.per_source:
                self.per_source = {name: item.count for name, item in self.health.items()}
            if not self.errors:
                self.errors = {
                    name: item.message for name, item in self.health.items() if not item.is_ok
                }
            if not self.source_status:
                self.source_status = {
                    name: item.to_status_dict()
                    for name, item in self.health.items()
                    if not item.is_ok
                }
            return
        if self.per_source or self.errors or self.source_status:
            self.health = build_health(self.per_source, self.errors, self.source_status)
            if not self.source_status and self.errors:
                self.source_status = {
                    name: item.to_status_dict()
                    for name, item in self.health.items()
                    if not item.is_ok
                }

    @property
    def ok(self) -> bool:
        """True when no source failed. An empty result set is still 'ok'."""
        return not self.errors

    @property
    def failed_sources(self) -> tuple[str, ...]:
        return tuple(self.errors)

    def __len__(self) -> int:
        return len(self.papers)

    def __iter__(self):
        return iter(self.papers)

    def to_dict(self) -> dict[str, Any]:
        """Lossless mapping for the CLI's JSON output."""
        status = (
            dict(self.source_status)
            if self.source_status
            else status_map_from_errors(self.errors)
        )
        return {
            "query": self.query,
            "count": len(self.papers),
            "papers": [paper.to_dict() for paper in self.papers],
            "per_source": dict(self.per_source),
            "errors": dict(self.errors),
            "source_status": status,
        }


def _resolve(sources: Optional[Iterable[SourceSpec]], **kwargs: Any) -> list[Source]:
    """Turn names and/or instances into connectors, preserving order."""
    selected: Sequence[SourceSpec] = tuple(sources) if sources is not None else DEFAULT_SOURCES
    built: list[Source] = []
    for spec in selected:
        built.append(build(spec, **kwargs) if isinstance(spec, str) else spec)
    return built


async def _search_one(
    source: Source, query: str, limit: int, kwargs: dict[str, Any], timeout: Optional[float]
) -> list[Paper]:
    """Run one connector in a worker thread so it cannot block the others.

    The threads come from a module-level daemon ThreadPoolExecutor rather than
    'asyncio.to_thread': to_thread uses the loop's default executor, and
    'asyncio.run' joins the default executor's threads on shutdown -- so a
    source that blew its wall-clock budget kept the whole CLI alive for as
    long as it felt like running. Daemon threads in a private executor are
    never joined, so a timeout actually ends the command.

    Returns (result, timed_out). A synchronous connector cannot be
    interrupted mid-request; a timed-out one reports its timeout and its
    partial results are lost to the caller, which is the honest outcome of
    running synchronous code under a deadline.
    """
    loop = asyncio.get_running_loop()
    cancel_event = threading.Event()
    # Keyword arguments cannot go through run_in_executor, so bind them here.
    call = functools.partial(source.search, query, limit=limit, **kwargs)

    def _run() -> list[Paper]:
        with request_budget(timeout, cancel_event):
            return call()

    future = loop.run_in_executor(_EXECUTOR, _run)
    if timeout is None:
        return await future, False
    try:
        return await asyncio.wait_for(asyncio.shield(future), timeout=timeout), False
    except asyncio.TimeoutError:
        cancel_event.set()
        return [], True


async def search_all(
    query: str,
    sources: Optional[Iterable[SourceSpec]] = None,
    *,
    limit: int = 10,
    timeout: Optional[float] = None,
    sort: str = "relevance",
    min_citations: Optional[int] = None,
    merge_fuzzy: bool = False,
    registry: Optional[RateLimiterRegistry] = None,
    session: Any = None,
    **kwargs: Any,
) -> SearchResult:
    """Search every source concurrently and merge the results.

    Args:
        query: Search string, passed to each connector unchanged.
        sources: Source names and/or pre-built connectors. Defaults to
            core.config.DEFAULT_SOURCES, in that priority order.
        limit: Maximum records **per source**, not in total.
        timeout: Per-source wall-clock limit in seconds. A source that exceeds
            it is reported in 'errors' and its partial results are dropped.
        registry: Shared rate limiter registry; defaults to the process-wide one.
        session: Injected requests.Session, for tests.
        **kwargs: Forwarded to each connector's 'search' as source-specific
            options (e.g. 'year'); connectors ignore what they do not use.

    Returns:
        SearchResult with deduplicated papers and per-source diagnostics.

    Raises:
        KeyError: if a requested source name is unknown -- a typo is a
            programmer error, not a runtime condition to swallow.
    """
    postprocess_papers([], sort=sort, min_citations=min_citations)
    connectors = _resolve(
        sources,
        registry=registry if registry is not None else default_registry(),
        session=session,
    )
    if not connectors:
        return SearchResult(papers=[], per_source={}, errors={}, query=query)

    outcomes = await asyncio.gather(
        *(
            _search_one(connector, query, limit, kwargs, timeout)
            for connector in connectors
        ),
        return_exceptions=True,
    )

    health: dict[str, SourceHealth] = {}
    collected: list[Paper] = []
    for connector, outcome in zip(connectors, outcomes):
        name = getattr(connector, "name", type(connector).__name__)
        if isinstance(outcome, BaseException):
            # One dead source must not cost the caller the other eight.
            item = SourceHealth.from_error(name, outcome)
            health[name] = item
            logger.warning("source %r failed: %s", name, outcome)
            continue
        papers, timed_out = outcome
        papers = list(papers or [])
        if timed_out:
            health[name] = SourceHealth.from_timeout(name, timeout)
            logger.warning("source %r timed out after %ss", name, timeout)
            continue
        health[name] = SourceHealth.ok(name, count=len(papers))
        collected.extend(papers)

    return SearchResult(
        papers=postprocess_papers(
            dedupe(collected, merge_fuzzy=merge_fuzzy),
            sort=sort,
            min_citations=min_citations,
        ),
        query=query,
        health=health,
    )


def search_all_sync(query: str, sources: Optional[Iterable[SourceSpec]] = None, **kwargs: Any) -> SearchResult:
    """Blocking wrapper around 'search_all', for the CLI and for scripts.

    Raises:
        RuntimeError: when called from inside a running event loop, where
            'asyncio.run' cannot nest. Await 'search_all' directly there.
    """
    return asyncio.run(search_all(query, sources, **kwargs))


__all__ = [
    "ACMSearcher",
    "ArxivSearcher",
    "BaseSource",
    "CORESearcher",
    "CrossRefSearcher",
    "EuropePMCSearcher",
    "FILTER_SUPPORTED_SOURCES",
    "OpenAlexRelationError",
    "OpenAlexSearcher",
    "OpenReviewError",
    "OpenReviewSearcher",
    "SOURCES",
    "SearchResult",
    "Source",
    "SourceHealth",
    "YearRange",
    "ZenodoSearcher",
    "available",
    "build",
    "default_registry",
    "normalize_identifier",
    "parse_year_range",
    "related_works",
    "search_all",
    "search_all_sync",
    "validate_source_filter",
]
