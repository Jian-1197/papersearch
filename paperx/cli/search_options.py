"""Shared search-option parsing, validation, and CLI flag registration.

Single source of truth for 'paperx search' and 'paperx search-batch' so new
search options and validation rules never drift between single and batch modes.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from ..core.config import DEFAULT_SOURCES
from ..core.model import SORT_CHOICES
from ..sources import SOURCES, SearchResult, parse_year_range, validate_source_filter

DEFAULT_LIMIT = 10
DEFAULT_TIMEOUT = 35.0


def parse_sources_value(
    sources: Any,
    *,
    default_to_all: bool = True,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    """Parse and validate a comma/whitespace-separated source string or iterable."""
    if sources is None:
        return tuple(DEFAULT_SOURCES) if default_to_all else ()

    if isinstance(sources, str):
        raw = sources.strip()
        if not raw:
            if allow_empty:
                return ()
            raise ValueError("sources must contain at least one non-empty source name")
        if "," in raw:
            names = tuple(part.strip() for part in raw.split(","))
        else:
            names = tuple(part.strip() for part in re.split(r"\s+", raw) if part.strip())
    else:
        try:
            raw_names = tuple(sources)
        except TypeError as exc:
            raise ValueError("sources must be a comma-separated string or an array") from exc
        if any(not isinstance(name, str) for name in raw_names):
            raise ValueError("every source must be a string")
        names = tuple(name.strip() for name in raw_names)

    if not names or any(not name for name in names):
        if allow_empty and not names:
            return ()
        raise ValueError("sources must contain at least one non-empty source name")
    if len(set(names)) != len(names):
        raise ValueError("sources must not contain duplicates")
    unknown = [name for name in names if name not in SOURCES]
    if unknown:
        available = ", ".join(SOURCES)
        raise ValueError(f"unknown source(s): {', '.join(unknown)}; available: {available}")
    return names


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Validated search options shared across CLI search and search-batch."""

    sources: tuple[str, ...] = DEFAULT_SOURCES
    limit: int = DEFAULT_LIMIT
    year: Optional[int | str] = None
    timeout: float = DEFAULT_TIMEOUT
    sort: str = "relevance"
    min_citations: Optional[int] = None
    filter: str = ""
    merge_fuzzy: bool = False

    def to_options_dict(self) -> dict[str, Any]:
        """Serialize canonical options for batch checkpoints and fingerprints."""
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
        if self.merge_fuzzy:
            opts["merge_fuzzy"] = True
        return opts

    def to_search_kwargs(self) -> dict[str, Any]:
        """Build keyword arguments accepted by 'search_all_sync'."""
        opts = self.to_options_dict()
        del opts["sources"]
        if opts["year"] is None:
            del opts["year"]
        return opts

    def execute(self, query: str, searcher: Callable[..., SearchResult]) -> SearchResult:
        """Use the same search and ranking path for individual and batch commands."""
        result = searcher(query, list(self.sources), **self.to_search_kwargs())
        if not isinstance(result, SearchResult):
            raise TypeError("search_fn must return paperx.sources.SearchResult")
        return result.ranked(sort=self.sort, min_citations=self.min_citations)


def validate_search_options(
    *,
    sources: Optional[str | Iterable[str]] = None,
    limit: Any = DEFAULT_LIMIT,
    year: Any = None,
    timeout: Any = DEFAULT_TIMEOUT,
    sort: Any = "relevance",
    min_citations: Any = None,
    filter_expr: Any = None,
    merge_fuzzy: Any = False,
) -> SearchOptions:
    """Validate and normalize search options into a canonical ``SearchOptions``."""
    names = parse_sources_value(sources, default_to_all=True)

    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be a positive integer")

    parsed_year = parse_year_range(year)
    normalized_year: Optional[int | str] = (
        parsed_year.canonical if parsed_year is not None else None
    )

    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be a positive finite number")
    normalized_timeout = float(timeout)
    if not math.isfinite(normalized_timeout) or normalized_timeout <= 0:
        raise ValueError("timeout must be a positive finite number")

    if not isinstance(sort, str) or sort not in SORT_CHOICES:
        raise ValueError(
            f"unknown sort {sort!r}; expected one of: {', '.join(SORT_CHOICES)}"
        )

    if min_citations is not None and (
        isinstance(min_citations, bool)
        or not isinstance(min_citations, int)
        or min_citations < 0
    ):
        raise ValueError("min_citations must be a non-negative integer")

    cleaned_filter = ""
    if filter_expr is not None:
        cleaned_filter = validate_source_filter(names, filter_expr)

    if not isinstance(merge_fuzzy, bool):
        raise ValueError("merge_fuzzy must be a boolean")

    return SearchOptions(
        sources=names,
        limit=limit,
        year=normalized_year,
        timeout=normalized_timeout,
        sort=sort,
        min_citations=min_citations,
        filter=cleaned_filter,
        merge_fuzzy=merge_fuzzy,
    )


def add_shared_search_arguments(
    parser: Any,
    *,
    positive_int: Any,
    non_negative_int: Any,
    positive_float: Any,
    is_batch: bool = False,
) -> None:
    """Register search options shared between 'search' and 'search-batch'."""
    prefix = "default " if is_batch else ""
    parser.add_argument(
        "-s",
        "--sources",
        default=None if is_batch else ",".join(DEFAULT_SOURCES),
        help=(
            f"{prefix}comma-separated source names"
            + ("" if is_batch else f" (default: {','.join(DEFAULT_SOURCES)})")
        ),
    )
    parser.add_argument(
        "-n",
        "--limit",
        type=positive_int,
        default=DEFAULT_LIMIT,
        help=f"{prefix}results per source",
    )
    parser.add_argument(
        "--sort",
        choices=SORT_CHOICES,
        default="relevance",
        help=(
            f"{prefix}post-dedupe sort order (default: relevance"
            + (")" if is_batch else "; arxiv/openreview/zenodo lack native citations)")
        ),
    )
    parser.add_argument(
        "--min-citations",
        type=non_negative_int,
        default=None,
        metavar="N",
        help=(
            f"{prefix}minimum post-dedupe citations"
            if is_batch
            else "keep papers with at least N post-dedupe citations (enriched across sources)"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=positive_float,
        default=DEFAULT_TIMEOUT,
        help="per-source timeout" + ("" if is_batch else " in seconds"),
    )
    parser.add_argument(
        "--merge-fuzzy",
        action="store_true",
        help="also merge records sharing normalized title and first-author surname",
    )
    parser.add_argument(
        "--fail-on-source-error",
        action="store_true",
        help=(
            "exit 3 if any query has a source error (useful in scripts)"
            if is_batch
            else "exit 3 if any requested source failed (useful in scripts)"
        ),
    )


__all__ = [
    "DEFAULT_LIMIT",
    "DEFAULT_TIMEOUT",
    "SearchOptions",
    "add_shared_search_arguments",
    "parse_sources_value",
    "validate_search_options",
]
