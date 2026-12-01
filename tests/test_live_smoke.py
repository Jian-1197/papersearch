"""Opt-in live network smoke tests for real API recall."""

from __future__ import annotations

import os

import pytest

from paperx.sources.arxiv import ArxivSearcher

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("PAPERX_LIVE_TESTS") != "1",
        reason="set PAPERX_LIVE_TESTS=1 to run live network smoke tests",
    ),
]


def test_live_arxiv_natural_language_queries_return_results():
    searcher = ArxivSearcher()

    attention = searcher.search("attention is all you need", limit=5)
    assert len(attention) > 0
    assert any((paper.paper_id or "").startswith("1706.03762") for paper in attention)

    for topic in (
        "a survey of graph neural networks",
        "the impact of climate change on agriculture",
        "contrastive learning for self-supervised representation",
        "large language models for code generation",
    ):
        hits = searcher.search(topic, limit=3)
        assert len(hits) > 0, f"expected live arXiv hits for {topic!r}"
