"""Connector factories and deterministic source priority."""

from __future__ import annotations

from typing import Any, Iterable, Optional, Sequence, Union

from ..core.config import DEFAULT_SOURCES
from ..core.ratelimit import RateLimiterRegistry
from .arxiv import ArxivSearcher
from .base import BaseSource, Source
from .core import CORESearcher
from .crossref import CrossRefSearcher
from .europepmc import EuropePMCSearcher
from .openalex import OpenAlexSearcher
from .openreview import OpenReviewSearcher
from .zenodo import ZenodoSearcher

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
        raise KeyError(f"unknown source {name!r}; available: {', '.join(available())}") from None
    return factory(registry=registry, session=session, **kwargs)


def resolve_sources(sources: Optional[Iterable[SourceSpec]], **kwargs: Any) -> list[Source]:
    """Turn names and/or instances into connectors, preserving order."""
    selected: Sequence[SourceSpec] = tuple(sources) if sources is not None else DEFAULT_SOURCES
    built: list[Source] = []
    for spec in selected:
        built.append(build(spec, **kwargs) if isinstance(spec, str) else spec)
    return built
