"""Regression tests for arXiv query construction (D10 / T2)."""

from __future__ import annotations

from typing import Any

from paperx.core.config import Settings
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.sources.arxiv import ArxivSearcher


class _FakeResponse:
    def __init__(self, content: bytes = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>') -> None:
        self.status_code = 200
        self.content = content
        self.text = content.decode("utf-8")
        self.headers: dict[str, str] = {}

    def raise_for_status(self) -> None:
        return None


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.auth: Any = None

    def get(self, url: str, params: Any = None, headers: Any = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, "params": params, "headers": headers})
        return _FakeResponse()


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


def test_arxiv_multi_word_prose_combines_phrase_and_anded_terms():
    assert (
        ArxivSearcher._build_search_query("segment anything medical")
        == 'all:"segment anything medical" OR (all:segment AND all:anything AND all:medical)'
    )
    assert (
        ArxivSearcher._build_search_query("  graph   neural  nets  ")
        == 'all:"graph neural nets" OR (all:graph AND all:neural AND all:nets)'
    )
    assert (
        ArxivSearcher._build_search_query("GPT-4 - Technical Report")
        == 'all:"GPT-4 - Technical Report" OR (all:GPT-4 AND all:Technical AND all:Report)'
    )
    primary, fallback = ArxivSearcher._build_search_query_with_fallback("the transformer")
    assert primary == 'all:"the transformer" OR all:transformer'
    assert fallback is None


def test_arxiv_single_word_and_empty_queries():
    assert ArxivSearcher._build_search_query("transformer") == "all:transformer"
    assert ArxivSearcher._build_search_query("") == ""
    assert ArxivSearcher._build_search_query("   ") == ""


def test_arxiv_structured_and_explicit_quoted_queries_pass_through():
    assert ArxivSearcher._build_search_query('"segment anything medical"') == '"segment anything medical"'
    assert ArxivSearcher._build_search_query('all:"attention is all you need"') == 'all:"attention is all you need"'
    assert ArxivSearcher._build_search_query("all:x AND y") == "all:x AND y"
    assert ArxivSearcher._build_search_query("ti:foo") == "ti:foo"
    assert ArxivSearcher._build_search_query("foo OR bar") == "foo OR bar"
    assert ArxivSearcher._build_search_query("foo ANDNOT bar") == "foo ANDNOT bar"


def test_arxiv_search_with_year_wraps_combined_query():
    session = _FakeSession()
    src = ArxivSearcher(registry=_zero_registry(), session=session)
    src.search("segment anything medical", limit=5, year=2024)
    q = session.calls[0]["params"]["search_query"]
    assert q == (
        '(all:"segment anything medical" OR (all:segment AND all:anything AND all:medical)) '
        "AND submittedDate:[202401010000 TO 202412312359]"
    )
    assert session.calls[0]["params"]["max_results"] == ArxivSearcher.RERANK_POOL_SIZE


def test_arxiv_stopwords_filtered_from_natural_language_queries():
    assert (
        ArxivSearcher._build_search_query("attention is all you need")
        == 'all:"attention is all you need" OR (all:attention AND all:all AND all:need)'
    )
    assert (
        ArxivSearcher._build_search_query("a survey of graph neural networks")
        == 'all:"a survey of graph neural networks" OR (all:survey AND all:graph AND all:neural AND all:networks)'
    )
    assert (
        ArxivSearcher._build_search_query("the impact of climate change on agriculture")
        == 'all:"the impact of climate change on agriculture" OR (all:impact AND all:climate AND all:change AND all:agriculture)'
    )
    assert (
        ArxivSearcher._build_search_query("contrastive learning for self-supervised representation")
        == 'all:"contrastive learning for self-supervised representation" OR (all:contrastive AND all:learning AND all:self-supervised AND all:representation)'
    )
    assert (
        ArxivSearcher._build_search_query("large language models for code generation")
        == 'all:"large language models for code generation" OR (all:large AND all:language AND all:models AND all:code AND all:generation)'
    )


def test_arxiv_all_stopwords_uses_exact_phrase_without_fallback():
    primary, fallback = ArxivSearcher._build_search_query_with_fallback("to be or not to be")
    assert primary == 'all:"to be or not to be"'
    assert fallback is None
    assert ArxivSearcher._build_search_query("is of the") == 'all:"is of the"'


def test_arxiv_single_request_reranks_exact_title_to_top():
    entries = "".join(
        f"""
  <entry>
    <id>http://arxiv.org/abs/2601.0000{i}v1</id>
    <title>{title}</title>
    <summary>Abstract</summary>
    <published>2026-01-0{i}T00:00:00Z</published>
    <updated>2026-01-0{i}T00:00:00Z</updated>
    <author><name>Author {i}</name></author>
    <category term="cs.CL"/>
  </entry>"""
        for i, title in [
            (1, "Gaze Attention Routing"),
            (2, "Tool Attention Is All You Need: Dynamic Gating"),
            (3, "RITA: Group Attention Is All You Need for Time Series"),
            (4, "Attention Is All You Need for Speech"),
            (5, "Not All Attention Is Needed"),
            (6, "Attention Is All You Need: A Survey"),
            (7, "Attention Is All You Need"),
        ]
    )
    feed = f'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>'.encode("utf-8")

    class _HitSession(_FakeSession):
        def get(self, url: str, params: Any = None, headers: Any = None, **kwargs: Any) -> _FakeResponse:
            self.calls.append({"url": url, "params": params, "headers": headers})
            return _FakeResponse(feed)

    session = _HitSession()
    src = ArxivSearcher(registry=_zero_registry(), session=session)
    papers = src.search("attention is all you need", limit=3)
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["max_results"] == ArxivSearcher.RERANK_POOL_SIZE
    assert [p.paper_id for p in papers] == ["2601.00007v1", "2601.00004v1", "2601.00006v1"]

    # Non-relevance sort preserves arXiv order and uses exact limit.
    date_session = _HitSession()
    src_date = ArxivSearcher(registry=_zero_registry(), session=date_session)
    date_papers = src_date.search("attention is all you need", limit=3, sort_by="submittedDate")
    assert date_session.calls[0]["params"]["max_results"] == 3
    assert [p.paper_id for p in date_papers] == ["2601.00001v1", "2601.00002v1", "2601.00003v1"]


def test_arxiv_zero_hit_or_structured_makes_single_request():
    empty_session = _FakeSession()
    src_empty = ArxivSearcher(registry=_zero_registry(), session=empty_session)
    assert src_empty.search("nonexistent paper title xyz", limit=3) == []
    assert src_empty.search("ti:nonexistent", limit=3) == []
    assert src_empty.search('"exact phrase"', limit=3) == []
    assert src_empty.search("foo OR bar", limit=3) == []
    assert len(empty_session.calls) == 4
