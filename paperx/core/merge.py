"""Merge normalized records without mutating source results or changing priority."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Iterable, Optional, Sequence

from .identity import conflicting_ids, matching_keys, publication_ids, title_key
from .ids import is_arxiv_doi, is_preprint_doi
from .publication import is_preprint_venue, is_published_record
from .text import clean_markup_text, normalize_title_key

if TYPE_CHECKING:
    from .model import Paper

logger = logging.getLogger(__name__)


def fill_missing_from(primary: Paper, secondary: Paper, *, clean_abstract: bool = False) -> None:
    """Fill empty fields on ``primary`` from ``secondary`` without overwriting identity."""
    if not primary.authors and secondary.authors:
        primary.authors = list(secondary.authors)
    elif primary.authors_abbreviated and secondary.authors and not secondary.authors_abbreviated:
        primary.authors = list(secondary.authors)
        primary.authors_abbreviated = False
    if not primary.structured_authors and secondary.structured_authors:
        primary.structured_authors = list(secondary.structured_authors)
    if not primary.abstract and secondary.abstract:
        primary.abstract = clean_markup_text(secondary.abstract) if clean_abstract else secondary.abstract
    if not primary.venue and secondary.venue:
        primary.venue = secondary.venue
    if primary.published_date is None and secondary.published_date is not None:
        primary.published_date = secondary.published_date
    if primary.updated_date is None and secondary.updated_date is not None:
        primary.updated_date = secondary.updated_date
    if not primary.pdf_url and secondary.pdf_url:
        primary.pdf_url = secondary.pdf_url
        primary.pdf_is_direct = secondary.pdf_is_direct
    if not primary.url and secondary.url:
        primary.url = secondary.url
    if secondary.citations > primary.citations:
        primary.citations = secondary.citations
    if primary.reference_count is None and secondary.reference_count is not None:
        primary.reference_count = secondary.reference_count
    if not primary.references and secondary.references:
        primary.references = list(secondary.references)
    if not primary.categories and secondary.categories:
        primary.categories = list(secondary.categories)
    if not primary.keywords and secondary.keywords:
        primary.keywords = list(secondary.keywords)
    if primary.is_open_access is None and secondary.is_open_access is not None:
        primary.is_open_access = secondary.is_open_access
    if not primary.open_access_licence and secondary.open_access_licence:
        primary.open_access_licence = secondary.open_access_licence
    if not primary.repository and secondary.repository:
        primary.repository = secondary.repository
    if not primary.resource_type and secondary.resource_type:
        primary.resource_type = secondary.resource_type

    primary.biblio.merge_from(secondary.biblio, upgrade=False)
    primary.external_ids.merge_from(secondary.external_ids)
    primary.preprint.merge_from(secondary.preprint)

    for key, value in (secondary.extra or {}).items():
        if value in (None, "", [], {}):
            continue
        existing = primary.extra.get(key)
        if existing in (None, "", [], {}):
            primary.extra[key] = value


def _merge_into(primary: Paper, incoming: Paper, *, primary_is_pub: bool, incoming_is_pub: bool) -> None:
    """Enrich ``primary`` in place with non-empty or formally published metadata."""

    for candidate in (primary, incoming):
        if is_preprint_doi(candidate.doi) and not primary.preprint.preprint_doi:
            primary.preprint.preprint_doi = candidate.doi
        arx = candidate.arxiv_id()
        if arx is not None and not primary.external_ids.arxiv_id:
            primary.external_ids.arxiv_id = arx.value

    if incoming.doi:
        incoming_is_arxiv = is_arxiv_doi(incoming.doi)
        can_adopt_doi = False
        if not primary.doi:
            if incoming_is_pub or incoming_is_arxiv or (not primary_is_pub and primary.arxiv_id() is None):
                can_adopt_doi = True
        elif is_preprint_doi(primary.doi) and incoming_is_pub:
            can_adopt_doi = True
        if can_adopt_doi:
            primary.doi = incoming.doi

    if incoming.venue:
        if is_preprint_venue(primary.venue) and not is_preprint_venue(incoming.venue):
            primary.venue = incoming.venue

    if not primary_is_pub and incoming_is_pub:
        if incoming.title:
            if (
                primary.title
                and normalize_title_key(primary.title) != normalize_title_key(incoming.title)
                and not primary.preprint.preprint_title
            ):
                primary.preprint.preprint_title = primary.title
            primary.title = incoming.title
        if incoming.authors:
            primary.authors = list(incoming.authors)
            if not incoming.authors_abbreviated:
                primary.authors_abbreviated = False
        if incoming.structured_authors:
            primary.structured_authors = list(incoming.structured_authors)
        if incoming.published_date is not None:
            primary.published_date = incoming.published_date
        primary.biblio.merge_from(incoming.biblio, upgrade=True)

    fill_missing_from(primary, incoming)

    sources = list(primary.sources or ([primary.source] if primary.source else []))
    for src in list(incoming.sources or ([incoming.source] if incoming.source else [])):
        if src and src not in sources:
            sources.append(src)
    if len(sources) > 1:
        primary.sources = sources


def dedupe(papers: Iterable[Paper], *, merge_fuzzy: bool = False) -> list[Paper]:
    """Merge duplicates across sources while keeping priority order."""
    owners: dict[str, int] = {}
    ambiguous: set[str] = set()
    slots: list[Optional[Paper]] = []
    # A merged Paper may retain just one DOI. Keep every piece of linking
    # evidence for the lifetime of this aggregation, independent of display fields.
    evidence: dict[int, dict[str, str]] = {}
    aliases: dict[int, set[str]] = {}
    # First-source identity (often arXiv) stays unchanged after promotion.
    # Track which clusters already used their first published record separately.
    published: set[int] = set()

    for raw in papers:
        is_published = is_published_record(raw)
        keys = matching_keys(raw, fuzzy=merge_fuzzy)
        ids = publication_ids(keys)
        matches: set[int] = set()
        for key in keys:
            owner = owners.get(key)
            if owner is None:
                continue
            if conflicting_ids(evidence[owner], ids):
                logger.debug("dedupe: publisher DOI conflict or other identifier mismatch on %s", key)
                ambiguous.add(key)
                del owners[key]
                continue
            matches.add(owner)

        if matches:
            target_idx = min(matches)
            target = slots[target_idx]
            assert target is not None
            combined = evidence[target_idx] | ids
            for idx in sorted(matches - {target_idx}):
                if conflicting_ids(combined, evidence[idx]):
                    # This bridge is ambiguous. Never steal the other cluster's keys.
                    ambiguous.update(aliases[idx].intersection(keys))
                    continue
                other = slots[idx]
                assert other is not None
                _merge_into(
                    target, other, primary_is_pub=target_idx in published, incoming_is_pub=idx in published
                )
                if idx in published:
                    published.add(target_idx)
                    published.remove(idx)
                combined.update(evidence.pop(idx))
                aliases[target_idx].update(aliases.pop(idx))
                slots[idx] = None
            _merge_into(target, raw, primary_is_pub=target_idx in published, incoming_is_pub=is_published)
            logger.debug(
                "dedupe: merged %s(%s) into %s(%s)", raw.source, raw.paper_id, target.source, target.paper_id
            )
            evidence[target_idx] = combined
        else:
            target_idx = len(slots)
            target = raw.clone()
            slots.append(target)
            evidence[target_idx] = ids
            aliases[target_idx] = set()

        if is_published:
            published.add(target_idx)

        # Index the raw aliases and any newly enriched title. A conflicting key
        # stays ambiguous, so a later record with only that key cannot join either.
        aliases[target_idx].update(keys)
        aliases[target_idx].update(matching_keys(target, fuzzy=merge_fuzzy))
        for key in aliases[target_idx]:
            if key in ambiguous:
                owners.pop(key, None)
                continue
            owner = owners.get(key)
            if owner is not None and owner != target_idx and slots[owner] is not None:
                if conflicting_ids(evidence[owner], evidence[target_idx]):
                    ambiguous.add(key)
                    del owners[key]
                continue
            owners[key] = target_idx

    return [paper for paper in slots if paper is not None]


def count_fuzzy_mergeable_duplicates(papers: Sequence[Paper]) -> int:
    """Return how many extra rows ``dedupe(..., merge_fuzzy=True)`` would collapse."""
    if len(papers) <= 1:
        return 0
    seen_title_keys: set[str] = set()
    has_candidate = False
    for paper in papers:
        key = title_key(paper, require_author=True)
        if not key:
            continue
        if key in seen_title_keys:
            has_candidate = True
            break
        seen_title_keys.add(key)
    if not has_candidate:
        return 0
    return max(0, len(papers) - len(dedupe(papers, merge_fuzzy=True)))
