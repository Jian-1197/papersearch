"""Authoritative identifier resolution, Zotero metadata mapping, and verification."""

from __future__ import annotations

from ..core.ids import is_preprint_doi, is_repository_doi
from .cache import META_SCHEMA_VERSION
from .engine import resolve_many
from .models import ResolveResult
from .rules import infer_entry_type

__all__ = [
    "META_SCHEMA_VERSION",
    "ResolveResult",
    "infer_entry_type",
    "is_preprint_doi",
    "is_repository_doi",
    "resolve_many",
]
