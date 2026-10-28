"""Core primitives shared by every layer."""

from .config import DEFAULT_INTERVAL, DEFAULT_SOURCES, Settings
from .ids import (
    ARXIV,
    DOI,
    OPENALEX,
    PMCID,
    PMID,
    UNKNOWN,
    PaperId,
    extract_doi,
    parse_id,
)
from .model import Paper, dedupe, to_doi
from .ratelimit import GateTimeout, RateLimiter, RateLimiterRegistry, backoff_delay
from .store import (
    HTML,
    LATEX,
    MARKDOWN,
    MAX_ARTIFACT_BYTES,
    PDF,
    Artifact,
    Store,
    StoreError,
)

__all__ = [
    "ARXIV",
    "DOI",
    "OPENALEX",
    "PMCID",
    "PMID",
    "UNKNOWN",
    "DEFAULT_INTERVAL",
    "DEFAULT_SOURCES",
    "HTML",
    "LATEX",
    "MARKDOWN",
    "MAX_ARTIFACT_BYTES",
    "PDF",
    "Artifact",
    "GateTimeout",
    "Paper",
    "PaperId",
    "RateLimiter",
    "RateLimiterRegistry",
    "Settings",
    "Store",
    "StoreError",
    "backoff_delay",
    "dedupe",
    "extract_doi",
    "parse_id",
    "to_doi",
]
