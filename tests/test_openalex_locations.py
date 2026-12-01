"""Regression tests for OpenAlex location DOI publication-status filtering (D9 / T2)."""

from __future__ import annotations

from typing import Any

import pytest

from paperx.core.config import Settings
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.sources.openalex import OpenAlexSearcher


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


def _searcher() -> OpenAlexSearcher:
    return OpenAlexSearcher(registry=_zero_registry())


def _attention_payload_with_posted_content() -> dict[str, Any]:
    return {
        "id": "https://openalex.org/W2626778328",
        "title": "Attention Is All You Need",
        "doi": "https://doi.org/10.48550/arxiv.1706.03762",
        "publication_date": "2017-06-12",
        "type": "conference-paper",
        "type_crossref": None,
        "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
        "biblio": {"volume": "30", "first_page": "5998", "last_page": "6008"},
        "primary_location": {
            "source": {
                "display_name": "neural information processing systems",
                "type": "conference",
                "host_organization_name": "Neural Information Processing Systems Foundation",
            },
            "landing_page_url": "https://proceedings.neurips.cc/paper_files/paper/2017/hash/3f5ee243547dee91fbd053c1c4a845aa-Abstract.html",
            "pdf_url": None,
            "doi": None,
            "is_published": True,
            "version": "publishedVersion",
            "raw_type": "info:eu-repo/semantics/conferenceObject",
        },
        "locations": [
            {
                "source": {
                    "display_name": "neural information processing systems",
                    "type": "conference",
                    "host_organization_name": "Neural Information Processing Systems Foundation",
                },
                "landing_page_url": "https://proceedings.neurips.cc/paper_files/paper/2017/hash/3f5ee243547dee91fbd053c1c4a845aa-Abstract.html",
                "doi": None,
                "is_published": True,
                "version": "publishedVersion",
                "raw_type": "info:eu-repo/semantics/conferenceObject",
            },
            {
                "source": {"display_name": "arXiv", "type": "repository"},
                "landing_page_url": "http://arxiv.org/abs/1706.03762",
                "doi": "https://doi.org/10.48550/arxiv.1706.03762",
                "is_published": False,
                "version": "submittedVersion",
                "raw_type": "text",
            },
            {
                "source": None,
                "landing_page_url": "https://doi.org/10.65215/r5bs2d54",
                "doi": "https://doi.org/10.65215/r5bs2d54",
                "is_published": False,
                "version": "submittedVersion",
                "raw_type": "posted-content",
            },
        ],
        "open_access": {"is_oa": True},
    }


def test_posted_content_location_doi_is_rejected_and_arxiv_doi_preserved():
    paper = _searcher()._parse_work(_attention_payload_with_posted_content())
    assert paper is not None
    assert "published_doi" not in paper.extra
    assert paper.doi == "10.48550/arxiv.1706.03762"
    assert paper.venue == "neural information processing systems"
    assert paper.extra["pub_type"] == "inproceedings"
    assert paper.extra["arxiv_id"] == "1706.03762"


@pytest.mark.parametrize(
    "bad_location",
    [
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": False,
            "version": "publishedVersion",
            "raw_type": "proceedings-article",
        },
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": True,
            "version": "submittedVersion",
            "raw_type": "proceedings-article",
        },
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": True,
            "version": "acceptedVersion",
            "raw_type": "proceedings-article",
        },
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": True,
            "version": None,
            "raw_type": "proceedings-article",
        },
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": True,
            "version": "publishedVersion",
            "raw_type": "posted-content",
        },
        {
            "doi": "https://doi.org/10.65215/r5bs2d54",
            "is_published": True,
            "version": "publishedVersion",
            "raw_type": "preprint",
        },
    ],
)
def test_non_published_location_doi_variants_are_rejected(bad_location: dict[str, Any]):
    payload = _attention_payload_with_posted_content()
    payload["locations"] = [
        payload["locations"][0],
        payload["locations"][1],
        {"source": None, **bad_location},
    ]
    paper = _searcher()._parse_work(payload)
    assert paper is not None
    assert "published_doi" not in paper.extra
    assert paper.doi == "10.48550/arxiv.1706.03762"


def test_legitimate_published_version_location_doi_is_adopted():
    payload = {
        "id": "https://openalex.org/W7133202489",
        "title": "Legitimate Proceedings Paper",
        "doi": "https://doi.org/10.48550/arxiv.2303.17580",
        "publication_date": "2023-06-01",
        "type": "conference-paper",
        "type_crossref": None,
        "authorships": [{"author": {"display_name": "Jane Doe"}}],
        "primary_location": {
            "source": {"display_name": "arXiv", "type": "repository"},
            "landing_page_url": "https://arxiv.org/abs/2303.17580",
            "doi": "https://doi.org/10.48550/arxiv.2303.17580",
            "is_published": False,
            "version": "submittedVersion",
            "raw_type": "text",
        },
        "locations": [
            {
                "source": None,
                "doi": "https://doi.org/10.65215/bad",
                "is_published": False,
                "version": "submittedVersion",
                "raw_type": "posted-content",
            },
            {
                "source": {"display_name": "Proceedings of TestConf", "type": "conference"},
                "doi": "https://doi.org/10.52202/075280-1657",
                "is_published": True,
                "version": "publishedVersion",
                "raw_type": "proceedings-article",
            },
        ],
        "open_access": {"is_oa": True},
    }
    paper = _searcher()._parse_work(payload)
    assert paper is not None
    assert paper.doi == "10.52202/075280-1657"
    assert paper.extra["published_doi"] == "10.52202/075280-1657"
    assert paper.extra["arxiv_id"] == "2303.17580"


def test_omitted_is_published_with_published_version_still_accepted():
    payload = _attention_payload_with_posted_content()
    payload["locations"] = [
        {
            "source": {"display_name": "CVPR 2016", "type": "conference"},
            "doi": "HTTP://DOI.ORG/10.1109/CVPR.2016.90",
            "version": "publishedVersion",
        }
    ]
    paper = _searcher()._parse_work(payload)
    assert paper is not None
    assert paper.doi == "10.1109/CVPR.2016.90"
    assert paper.extra["published_doi"] == "10.1109/CVPR.2016.90"


@pytest.mark.parametrize(
    ("work_type", "type_crossref"),
    [
        ("preprint", None),
        ("article", "posted-content"),
    ],
)
def test_top_level_preprint_or_posted_content_doi_not_marked_as_published_doi(
    work_type: str, type_crossref: str | None
):
    payload = {
        "id": "https://openalex.org/W9999999999",
        "title": "A Posted Content Preprint",
        "doi": "https://doi.org/10.65215/r5bs2d54",
        "publication_date": "2025-11-13",
        "type": work_type,
        "type_crossref": type_crossref,
        "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
        "primary_location": {
            "source": {"display_name": "arXiv", "type": "repository"},
            "is_published": False,
            "version": "submittedVersion",
            "raw_type": "posted-content",
        },
        "locations": [],
        "open_access": {"is_oa": True},
    }
    paper = _searcher()._parse_work(payload)
    assert paper is not None
    assert paper.doi == "10.65215/r5bs2d54"
    assert "published_doi" not in paper.extra
