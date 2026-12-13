"""Shared post-merge filtering and stable ordering."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Optional

from .dates import date_sort_key

if TYPE_CHECKING:
    from .model import Paper


SORT_CHOICES: tuple[str, ...] = ("relevance", "citations", "date")


def postprocess_papers(
    papers: Iterable[Paper],
    *,
    sort: str = "relevance",
    min_citations: Optional[int] = None,
) -> list[Paper]:
    """Filter and sort already-deduplicated papers without altering record identity."""
    if sort not in SORT_CHOICES:
        raise ValueError(f"unknown sort {sort!r}; expected one of: {', '.join(SORT_CHOICES)}")
    if min_citations is not None and (
        isinstance(min_citations, bool) or not isinstance(min_citations, int) or min_citations < 0
    ):
        raise ValueError("min_citations must be a non-negative integer")

    result = list(papers)
    if min_citations is not None:
        result = [paper for paper in result if paper.citations >= min_citations]
    if sort == "citations":
        result.sort(key=lambda paper: paper.citations, reverse=True)
    elif sort == "date":
        result.sort(key=lambda paper: date_sort_key(paper.published_date), reverse=True)
    return result
