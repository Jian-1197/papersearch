"""Shared publication status rules for enrichment and resolution."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from .ids import is_arxiv_doi, is_preprint_doi, is_repository_doi

if TYPE_CHECKING:
    from .model import Paper

PREPRINT_VENUE_RE = re.compile(
    r"^(?:arxiv(?:\s*\([^)]*\))?|corr|biorxiv|medrxiv|chemrxiv|ssrn|research square|preprint|submitted\s+to\b.*)$",
    re.IGNORECASE,
)
REJECTED_VENUE_STATUSES = frozenset({"rejected", "withdrawn", "desk_rejected"})
UNPUBLISHED_VENUE_STATUSES = REJECTED_VENUE_STATUSES | frozenset({"submitted"})


def is_preprint_venue(venue: str) -> bool:
    """True when ``venue`` is empty or names a preprint repository."""
    text = (venue or "").strip()
    return not text or bool(PREPRINT_VENUE_RE.match(text))


def is_published_record(paper: Paper) -> bool:
    """True when ``paper`` represents a formal published journal/conference/book work."""
    pub_type = paper.biblio.pub_type.lower()
    crossref_type = paper.biblio.crossref_type.lower()
    venue_status = paper.biblio.venue_status.lower()
    if (
        venue_status in UNPUBLISHED_VENUE_STATUSES
        or pub_type in {"preprint", "dataset"}
        or crossref_type == "posted-content"
        or paper.source == "arxiv"
    ):
        return False
    if paper.doi and (is_arxiv_doi(paper.doi) or is_preprint_doi(paper.doi)):
        return False
    if paper.source == "zenodo":
        if paper.resource_type.lower() in {
            "dataset",
            "software",
            "poster",
            "presentation",
            "image",
            "video",
            "other",
        }:
            return False
        return bool(
            pub_type in {"inproceedings", "article", "incollection", "book"}
            and paper.doi
            and not is_repository_doi(paper.doi)
        )
    if venue_status == "accepted":
        return True
    venue = (
        paper.venue
        or paper.biblio.published_venue
        or paper.biblio.container_title
        or paper.biblio.booktitle
        or paper.biblio.journal
    ).strip()
    if venue and not is_preprint_venue(venue):
        return True
    if (
        paper.doi
        and not is_repository_doi(paper.doi)
        and (
            not pub_type
            or pub_type in {"inproceedings", "article", "incollection", "book", "techreport", "phdthesis"}
        )
    ):
        return True
    return False
