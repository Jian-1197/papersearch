"""Public connector and multi-source search API."""

from ..core.health import SourceHealth
from ..core.ratelimit import default_registry
from .arxiv import ArxivSearcher
from .base import (
    FILTER_SUPPORTED_SOURCES,
    BaseSource,
    Source,
    YearRange,
    parse_year_range,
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
from .registry import SOURCES, available, build
from .search import SearchResult, search_all, search_all_sync
from .zenodo import ZenodoSearcher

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
