"""The search layer: registered sources, one query, one deduplicated list.

Design rules this module enforces:

* **A failed source is not a failed search.** One provider being down, rate
  limited or returning garbage subtracts a column from the result set; it does
  not raise into the caller. Every failure lands in 'SearchResult.errors'
  keyed by source name, alongside the papers the others returned.
* **Priority order is the source order.** 'dedupe' keeps the first record it
  sees, and arXiv/CORE records carry better 'pdf_url' values than aggregator
  copies, so ordering follows core.config.REGISTERED_SOURCES, while default
  multi-source search uses core.config.DEFAULT_SOURCES (excluding noisy or
  rate-constrained opt-in sources such as 'core' and 'zenodo').
* **One host gate, shared.** Search and fetch share the same RateLimiterRegistry
  -- see 'default_registry'.
* **Concurrency is threads, not asyncio, inside the connectors.** The
  connectors are synchronous 'requests' code; 'search_all' fans out with
  'asyncio.to_thread' and lets core's threading.Lock-based limiters serialise
  same-host calls correctly.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence, Union

from ..core.config import DEFAULT_SOURCES
from ..core.health import SourceHealth
from ..core.ids import (
    parse_arxiv,
    parse_doi,
    parse_openalex,
    parse_openreview,
    parse_pmcid,
)
from ..core.model import Paper, dedupe, normalize_title_key, postprocess_papers
from ..core.ratelimit import RateLimiterRegistry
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
from .openalex_relations import (
    OpenAlexRelationError,
    normalize_graph_identifier,
    normalize_identifier,
    related_works,
)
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

#: Registry of all seven connectors, in priority order.
#:
#: Ordered to match core.config.REGISTERED_SOURCES (default search sources first,
#: followed by opt-in sources).
SOURCES: dict[str, type[BaseSource]] = {
    "arxiv": ArxivSearcher,
    "openreview": OpenReviewSearcher,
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
            is what makes search and fetch share host gates.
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

    ``health`` is the single source of truth; ``per_source``, ``errors``, and
    ``source_status`` are derived directly from it.
    """

    papers: list[Paper] = field(default_factory=list)
    query: str = ""
    health: dict[str, SourceHealth] = field(default_factory=dict)
    deduped_count: Optional[int] = None
    filtered_out: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def per_source(self) -> dict[str, int]:
        return {name: item.count for name, item in self.health.items()}

    @property
    def errors(self) -> dict[str, str]:
        return {name: item.message for name, item in self.health.items() if not item.is_ok}

    @property
    def source_status(self) -> dict[str, dict[str, Any]]:
        return {
            name: item.to_status_dict()
            for name, item in self.health.items()
            if not item.is_ok
        }

    @property
    def ok(self) -> bool:
        """True when no source failed. An empty result set is still 'ok'."""
        return all(item.is_ok for item in self.health.values())

    @property
    def failed_sources(self) -> tuple[str, ...]:
        return tuple(name for name, item in self.health.items() if not item.is_ok)

    def __len__(self) -> int:
        return len(self.papers)

    def __iter__(self):
        return iter(self.papers)

    def to_dict(self) -> dict[str, Any]:
        """Lossless mapping for the CLI's JSON output."""
        payload: dict[str, Any] = {
            "query": self.query,
            "count": len(self.papers),
            "papers": [paper.to_dict() for paper in self.papers],
            "per_source": self.per_source,
            "errors": self.errors,
            "source_status": self.source_status,
        }
        if self.deduped_count is not None:
            payload["deduped_count"] = self.deduped_count
        if self.filtered_out:
            payload["filtered_out"] = self.filtered_out
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        return payload


_RELEVANCE_STOP_WORDS = frozenset(
    {
        "a",
        "all",
        "an",
        "and",
        "are",
        "as",
        "at",
        "based",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "not",
        "of",
        "on",
        "or",
        "over",
        "the",
        "to",
        "using",
        "via",
        "with",
    }
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]{2,}")
_QUERY_PREFIX_RE = re.compile(r"\b[a-z_]{1,12}:", re.IGNORECASE)


def _query_relevance_warnings(query: str, papers: Sequence[Paper]) -> list[str]:
    """Return deterministic low-overlap warnings without dropping or re-ranking results."""
    raw = (query or "").strip()
    if not papers or len(raw) <= 1:
        return []
    for id_parser in (parse_doi, parse_arxiv, parse_openreview, parse_pmcid, parse_openalex):
        if id_parser(raw) is not None:
            return []

    cjk_grams: list[str] = []
    for run in _CJK_RUN_RE.findall(raw):
        if len(run) == 2:
            cjk_grams.append(run)
        else:
            cjk_grams.extend(run[i : i + 2] for i in range(len(run) - 1))

    stripped_prefixes = _QUERY_PREFIX_RE.sub(" ", raw)
    latin_terms = [
        tok
        for tok in normalize_title_key(stripped_prefixes).split()
        if len(tok) >= 2 and tok not in _RELEVANCE_STOP_WORDS
    ]
    # Deduplicate preserving order
    latin_terms = list(dict.fromkeys(latin_terms))

    if not cjk_grams and len(latin_terms) < 2:
        return []

    warnings: list[str] = []
    blobs = [" ".join([p.title, p.abstract, *p.keywords]) for p in papers]

    if cjk_grams:
        cjk_hits = sum(1 for blob in blobs if any(gram in blob for gram in cjk_grams))
        if cjk_hits == 0:
            warnings.append(
                "query contains non-English/CJK terms with 0 overlap in returned "
                "titles/abstracts/keywords; upstream search likely returned broad or "
                "cross-lingual fallback results (consider English keywords or verify relevance)"
            )

    if len(latin_terms) >= 2:
        unmatched = 0
        for blob in blobs:
            tokens = set(normalize_title_key(blob).split())
            matched = any(
                term in tokens
                or (
                    len(term) >= 4
                    and any(
                        tok.startswith(term) or term.startswith(tok)
                        for tok in tokens
                        if len(tok) >= 4
                    )
                )
                for term in latin_terms
            )
            if not matched:
                unmatched += 1
        if unmatched == len(papers):
            warnings.append(
                f"none of the {len(papers)} returned paper(s) match query terms "
                f"{latin_terms[:5]}; upstream sources may have used broad fallback matching"
            )
        elif len(papers) >= 3 and (unmatched / len(papers)) >= 0.7:
            warnings.append(
                f"{unmatched} of {len(papers)} returned paper(s) share no terms with "
                f"query {latin_terms[:5]}; verify result relevance"
            )
    return warnings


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
        return SearchResult(papers=[], query=query, health={})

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
            # One dead source must not cost the caller the other sources.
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

    deduped = dedupe(collected, merge_fuzzy=merge_fuzzy)
    filtered = postprocess_papers(
        deduped,
        sort=sort,
        min_citations=min_citations,
    )
    return SearchResult(
        papers=filtered,
        query=query,
        health=health,
        deduped_count=len(deduped),
        filtered_out=max(0, len(deduped) - len(filtered)),
        warnings=_query_relevance_warnings(query, filtered),
    )


def search_all_sync(query: str, sources: Optional[Iterable[SourceSpec]] = None, **kwargs: Any) -> SearchResult:
    """Blocking wrapper around 'search_all', for the CLI and for scripts.

    Raises:
        RuntimeError: when called from inside a running event loop, where
            'asyncio.run' cannot nest. Await 'search_all' directly there.
    """
    return asyncio.run(search_all(query, sources, **kwargs))


__all__ = [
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
    "normalize_graph_identifier",
    "normalize_identifier",
    "parse_year_range",
    "related_works",
    "search_all",
    "search_all_sync",
    "validate_source_filter",
]
