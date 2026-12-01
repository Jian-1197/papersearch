"""Opt-in live network smoke tests for real API recall."""

from __future__ import annotations

import os

import pytest

from paperx.sources.arxiv import ArxivSearcher
from paperx.sources.europepmc import EuropePMCSearcher

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("PAPERX_LIVE_TESTS") != "1",
        reason="set PAPERX_LIVE_TESTS=1 to run live network smoke tests",
    ),
]


def test_live_arxiv_exact_title_in_top3():
    hits = ArxivSearcher().search("attention is all you need", limit=3)
    ids = [(paper.paper_id or "") for paper in hits]
    assert any(pid.startswith("1706.03762") for pid in ids), (
        f"expected 1706.03762 within top-3, got {ids}"
    )


def test_live_arxiv_benchmark_queries_return_something():
    """Natural-language benchmark queries should return at least one relevant hit."""
    searcher = ArxivSearcher()
    topics = (
        "attention is all you need",
        "a survey of graph neural networks",
        "the impact of climate change on agriculture",
        "contrastive learning for self-supervised representation",
        "large language models for code generation",
        "image segmentation with deep learning",
        "graph neural networks",
        "segment anything medical",
    )
    for topic in topics:
        hits = searcher.search(topic, limit=5)
        assert len(hits) >= 1, f"no live arXiv hits for {topic!r}"


def test_live_arxiv_nonsense_query_returns_no_noise():
    """Nonexistent queries must return empty rather than OR-padded noise."""
    searcher = ArxivSearcher()
    for nonsense in (
        "zzzqqq nonexistent phrase test",
        "blockchain quantum teleportation for coffee brewing",
    ):
        hits = searcher.search(nonsense, limit=5)
        assert len(hits) == 0, (
            f"nonsense query {nonsense!r} returned {len(hits)} papers: "
            f"{[h.title for h in hits]}"
        )


def test_live_europepmc_single_source_search():
    searcher = EuropePMCSearcher()
    hits = searcher.search("graph neural networks", limit=5)
    assert len(hits) > 0
    assert all(paper.title for paper in hits)
