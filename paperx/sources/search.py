"""Concurrent retrieval, per-source health, ranking and query diagnostics."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Optional, Sequence

from ..core.health import SourceHealth
from ..core.ids import (
    parse_arxiv,
    parse_doi,
    parse_openalex,
    parse_openreview,
    parse_pmcid,
)
from ..core.model import Paper, dedupe, normalize_title_key, postprocess_papers
from ..core.ratelimit import RateLimiterRegistry, default_registry
from .registry import SourceSpec, resolve_sources
from .workers import search_one

logger = logging.getLogger(__name__)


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

    def ranked(self, *, sort: str, min_citations: int | None) -> SearchResult:
        """Apply the ranking contract once, including for injected raw searchers."""
        if self.deduped_count is not None:
            return self
        selected = postprocess_papers(self.papers, sort=sort, min_citations=min_citations)
        return replace(
            self,
            papers=selected,
            deduped_count=len(self.papers),
            filtered_out=len(self.papers) - len(selected),
        )

    @property
    def per_source(self) -> dict[str, int]:
        return {name: item.count for name, item in self.health.items()}

    @property
    def errors(self) -> dict[str, str]:
        return {name: item.message for name, item in self.health.items() if not item.is_ok}

    @property
    def source_status(self) -> dict[str, dict[str, Any]]:
        return {name: item.to_status_dict() for name, item in self.health.items() if not item.is_ok}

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
                    and any(tok.startswith(term) or term.startswith(tok) for tok in tokens if len(tok) >= 4)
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
    connectors = resolve_sources(
        sources,
        registry=registry if registry is not None else default_registry(),
        session=session,
    )
    if not connectors:
        return SearchResult(papers=[], query=query, health={})

    outcomes = await asyncio.gather(
        *(search_one(connector, query, limit, kwargs, timeout) for connector in connectors),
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

    result = SearchResult(
        papers=dedupe(collected, merge_fuzzy=merge_fuzzy),
        query=query,
        health=health,
    ).ranked(sort=sort, min_citations=min_citations)
    result.warnings = _query_relevance_warnings(query, result.papers)
    return result


def search_all_sync(
    query: str, sources: Optional[Iterable[SourceSpec]] = None, **kwargs: Any
) -> SearchResult:
    """Blocking wrapper around 'search_all', for the CLI and for scripts.

    Raises:
        RuntimeError: when called from inside a running event loop, where
            'asyncio.run' cannot nest. Await 'search_all' directly there.
    """
    return asyncio.run(search_all(query, sources, **kwargs))
