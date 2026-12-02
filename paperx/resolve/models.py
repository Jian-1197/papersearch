"""Data structures for authoritative identifier resolution and audit output."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..core.model import Paper

SourceFactory = Callable[[str], Any]


@dataclass(slots=True)
class ResolveResult:
    """Resolved authoritative identifiers, Zotero metadata, and verification audit."""

    identifier: str
    paper: Optional[Paper] = None
    publication_status: str = "unresolved"
    source: str = ""
    venue: str = ""
    pub_type: str = ""
    doi: str = ""
    upgraded: bool = False
    resolution_note: str = ""
    cached: bool = False
    identifiers: dict[str, str] = field(default_factory=dict)
    zotero: dict[str, Any] = field(default_factory=dict)
    verification: dict[str, Any] = field(default_factory=dict)
    pdf_lookup_id: str = ""
    error: str = ""
    error_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        if self.error:
            payload: dict[str, Any] = {"identifier": self.identifier, "error": self.error}
            if self.error_kind:
                payload["error_kind"] = self.error_kind
            if self.verification:
                payload["verification"] = self.verification
            return payload
        payload = {
            "identifier": self.identifier,
            "publication_status": self.publication_status,
            "source": self.source,
            "venue": self.venue,
            "pub_type": self.pub_type,
            "doi": self.doi,
            "upgraded": self.upgraded,
            "cached": self.cached,
            "pdf_lookup_id": self.pdf_lookup_id,
            "identifiers": dict(self.identifiers),
            "zotero": dict(self.zotero),
            "verification": dict(self.verification),
        }
        if self.resolution_note:
            payload["resolution_note"] = self.resolution_note
        return payload


@dataclass(slots=True)
class ResolutionRecord:
    """Internal state produced by identifier lookup before Zotero/audit shaping."""

    paper: Paper
    preprint: Optional[Paper] = None
    upgraded: bool = False
    note: str = ""
    cached: bool = False
    checked_published: bool = True
    upgrade_had_error: bool = False
    upgrade_path: str = ""
    is_title_fallback: bool = False
    title_match_ratio: Optional[float] = None
    alternative_candidates: list[dict[str, str]] = field(default_factory=list)
    cross_check_warnings: list[dict[str, str]] = field(default_factory=list)
    extra_verification_urls: list[str] = field(default_factory=list)
    cross_check_status: str = ""
    cross_check_detail: str = ""
    has_preprint_provenance: bool = False
    secondary_reference_count: Optional[int] = None
    error: str = ""
    error_kind: str = ""


@dataclass(slots=True)
class UpgradeOutcome:
    """Outcome of attempting to promote a preprint to a formally published work."""

    paper: Optional[Paper] = None
    note: str = ""
    had_error: bool = False
    path: str = ""
    is_title_fallback: bool = False
    title_match_ratio: Optional[float] = None
    alternatives: list[dict[str, str]] = field(default_factory=list)
    cross_check_warnings: list[dict[str, str]] = field(default_factory=list)
    cross_check_status: str = ""
    cross_check_detail: str = ""
    has_preprint_provenance: bool = False
    secondary_reference_count: Optional[int] = None
