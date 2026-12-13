"""Cross-source identity. Only declared metadata supplies hard identifiers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .ids import (
    is_preprint_doi,
    normalise_bare_doi,
    parse_arxiv_doi,
    parse_core,
    parse_openalex,
    parse_pmcid,
    parse_zenodo,
    parse_zenodo_doi,
)
from .text import first_author_surname, normalize_title_key

if TYPE_CHECKING:
    from .model import Paper


def identity_keys(paper: Paper, *, include_title: bool = False) -> tuple[str, ...]:
    keys: list[str] = []
    # A provider-local token can look exactly like another registry's identifier.
    # Only inspect independent IDs on such records via their structured fields.
    native = "" if paper.source in {"openreview", "core", "zenodo"} else paper.paper_id

    def _add(key: str) -> None:
        if key not in keys:
            keys.append(key)

    doi = normalise_bare_doi(paper.doi)
    if doi:
        _add(f"doi:{doi}")
        from_doi = parse_arxiv_doi(doi)
        if from_doi is not None:
            _add(f"arxiv:{from_doi.value.lower()}")

    preprint = normalise_bare_doi(paper.preprint.preprint_doi)
    if preprint and is_preprint_doi(preprint):
        _add(f"doi:{preprint}")

    pub_doi = normalise_bare_doi(paper.biblio.published_doi)
    if pub_doi:
        _add(f"doi:{pub_doi}")

    arxiv = paper.arxiv_id()
    if arxiv is not None:
        _add(f"arxiv:{arxiv.value.lower()}")

    for raw_pmid in (
        native if native.lower().startswith("pmid:") else "",
        paper.external_ids.pmid,
    ):
        cleaned_pmid = raw_pmid.strip().lower().removeprefix("pmid:").strip()
        if cleaned_pmid.isdigit():
            _add(f"pmid:{cleaned_pmid}")

    for raw_pmcid in (native, paper.external_ids.pmcid):
        parsed_pmcid = parse_pmcid(raw_pmcid)
        if parsed_pmcid is not None:
            _add(f"pmcid:{parsed_pmcid.value.lower()}")

    for raw_oa in (native, paper.external_ids.openalex_id):
        parsed_oa = parse_openalex(raw_oa)
        if parsed_oa is not None:
            _add(f"openalex:{parsed_oa.value.lower()}")

    for raw_zen in (paper.paper_id, paper.external_ids.zenodo_id):
        parsed_zen = parse_zenodo(raw_zen)
        if parsed_zen is not None:
            _add(f"zenodo:{parsed_zen.value}")
    if paper.external_ids.zenodo_id.isdigit():
        _add(f"zenodo:{paper.external_ids.zenodo_id}")
    if doi:
        from_zdoi = parse_zenodo_doi(doi)
        if from_zdoi is not None:
            _add(f"zenodo:{from_zdoi.value}")

    for raw_core in (paper.paper_id, paper.external_ids.core_id):
        parsed_core = parse_core(raw_core)
        if parsed_core is not None:
            _add(f"core:{parsed_core.value}")

    if paper.external_ids.core_id.isdigit():
        _add(f"core:{paper.external_ids.core_id}")

    review = paper.external_ids.openreview_id or (paper.paper_id if paper.source == "openreview" else "")
    if review:
        _add(f"openreview:{review.removeprefix('openreview:')}")

    if include_title and (title := title_key(paper, require_author=False)):
        _add(title)

    if not keys and paper.paper_id:
        _add(f"id:{paper.source}:{paper.paper_id.lower()}")
    return tuple(keys)


def title_key(paper: Paper, *, require_author: bool) -> str:
    title = normalize_title_key(paper.title)
    surname = first_author_surname(paper.authors)
    if not title or (require_author and not surname):
        return ""
    return f"ntitle:{title}|surname:{surname}"


def matching_keys(paper: Paper, *, fuzzy: bool) -> tuple[str, ...]:
    """Only a title with a known author can be used for fuzzy matching."""
    keys = identity_keys(paper)
    if fuzzy and (title := title_key(paper, require_author=True)):
        return (*keys, title)
    return keys


def publication_ids(keys: tuple[str, ...]) -> dict[str, str]:
    """Values comparable across providers. Missing namespaces permit enrichment."""
    ids = {}
    for key in keys:
        namespace, _, value = key.partition(":")
        if namespace == "doi" and is_preprint_doi(value):
            # The stem already represents arXiv across revisions. Other preprint
            # DOIs may pair with a publication DOI, but not another preprint DOI.
            if not parse_arxiv_doi(value):
                ids["preprint_doi"] = value
        # A work can be resubmitted under another OpenReview forum ID.
        # Distinct forum IDs alone do not veto an explicit fuzzy match.
        elif namespace in {"arxiv", "pmid", "pmcid", "doi"}:
            ids[namespace] = value
    return ids


def conflicting_ids(left: dict[str, str], right: dict[str, str]) -> bool:
    """Conflicting identifiers veto a merge even when an alias is shared."""
    return any(left[k] != right[k] for k in left.keys() & right.keys())


def conflicting_publications(left: Paper, right: Paper) -> bool:
    return conflicting_ids(publication_ids(identity_keys(left)), publication_ids(identity_keys(right)))
