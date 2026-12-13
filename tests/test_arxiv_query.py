"""Regression tests for deterministic arXiv query construction."""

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
    def __init__(self, *responses: _FakeResponse) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.auth: Any = None

    def get(self, url: str, params: Any = None, headers: Any = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, "params": params, "headers": headers})
        return self._responses.pop(0) if self._responses else _FakeResponse()


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


_ONE_ENTRY_FEED = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v7</id>
    <title>Attention Is All You Need</title>
    <summary>Abstract</summary>
    <published>2017-06-12T00:00:00Z</published>
    <updated>2017-06-12T00:00:00Z</updated>
    <author><name>Ashish Vaswani</name></author>
    <category term="cs.CL"/>
  </entry>
</feed>"""


def test_arxiv_multi_word_prose_builds_two_step_ladder():
    assert ArxivSearcher._build_search_queries("segment anything medical") == (
        'all:"segment anything medical"',
        "all:segment AND all:anything AND all:medical",
    )
    assert ArxivSearcher._build_search_queries("  graph   neural  nets  ") == (
        'all:"graph neural nets"',
        "all:graph AND all:neural AND all:nets",
    )
    assert ArxivSearcher._build_search_queries("GPT-4 - Technical Report") == (
        'all:"GPT-4 - Technical Report"',
        "all:GPT-4 AND all:Technical AND all:Report",
    )
    assert ArxivSearcher._build_search_queries("the impact of climate change on agriculture") == (
        'all:"the impact of climate change on agriculture"',
        "all:impact AND all:climate AND all:change AND all:agriculture",
    )
    assert ArxivSearcher._build_search_queries("the transformer") == (
        'all:"the transformer"',
        "all:transformer",
    )
    assert ArxivSearcher._build_search_queries("to be or not to be") == (
        'all:"to be or not to be"',
    )
    assert ArxivSearcher._build_search_queries("BERT versus GPT comparison") == (
        'all:"BERT versus GPT comparison"',
        "all:BERT AND all:GPT AND all:comparison",
    )
    assert ArxivSearcher._build_search_queries("transformer vs RNN for forecasting") == (
        'all:"transformer vs RNN for forecasting"',
        "all:transformer AND all:RNN AND all:forecasting",
    )
    assert ArxivSearcher._build_search_queries("model comparison") == (
        'all:"model comparison"',
        "all:model AND all:comparison",
    )
    assert ArxivSearcher._build_search_query("attention is all you need") == 'all:"attention is all you need"'


def test_arxiv_single_word_and_empty_queries():
    assert ArxivSearcher._build_search_queries("transformer") == ("all:transformer",)
    assert ArxivSearcher._build_search_queries("C++") == ("all:C++",)
    assert ArxivSearcher._build_search_queries("") == ("",)
    assert ArxivSearcher._build_search_queries("   ") == ("",)


def test_arxiv_structured_and_explicit_quoted_queries_pass_through():
    for raw in (
        '"segment anything medical"',
        'all:"attention is all you need"',
        "all:x AND y",
        "ti:foo",
        "foo OR bar",
        "foo ANDNOT bar",
    ):
        assert ArxivSearcher._build_search_queries(raw) == (raw,)


def test_arxiv_search_with_year_uses_exact_limit_and_stops_when_filled():
    session = _FakeSession(_FakeResponse(_ONE_ENTRY_FEED))
    src = ArxivSearcher(registry=_zero_registry(), session=session)
    papers = src.search("segment anything medical", limit=1, year=2024)
    assert len(papers) == 1
    assert len(session.calls) == 1
    assert session.calls[0]["params"]["search_query"] == (
        '(all:"segment anything medical") AND submittedDate:[202401010000 TO 202412312359]'
    )
    assert session.calls[0]["params"]["max_results"] == 1


def test_arxiv_search_backfills_and_deduplicates_across_steps():
    second_entry_feed = b"""<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>http://arxiv.org/abs/1706.03762v8</id>
    <title>Attention Is All You Need</title>
    <summary>Duplicate with different version</summary>
    <published>2017-06-12T00:00:00Z</published>
    <updated>2017-06-12T00:00:00Z</updated>
    <author><name>Ashish Vaswani</name></author>
    <category term="cs.CL"/>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2304.00001v1</id>
    <title>Segment Anything Model for Medical Image Analysis</title>
    <summary>Abstract</summary>
    <published>2023-04-01T00:00:00Z</published>
    <updated>2023-04-01T00:00:00Z</updated>
    <author><name>Jane Doe</name></author>
    <category term="cs.CV"/>
  </entry>
</feed>"""
    # Step 1 returns 1 hit (< limit=2) -> Step 2 backfills & dedupes versioned ID, stopping before OR.
    session_backfill = _FakeSession(_FakeResponse(_ONE_ENTRY_FEED), _FakeResponse(second_entry_feed))
    src_backfill = ArxivSearcher(registry=_zero_registry(), session=session_backfill)
    hits_bf = src_backfill.search("a survey of graph neural networks", limit=2)
    assert [p.paper_id for p in hits_bf] == ["1706.03762v7", "2304.00001v1"]
    assert [c["params"]["search_query"] for c in session_backfill.calls] == [
        'all:"a survey of graph neural networks"',
        "all:survey AND all:graph AND all:neural AND all:networks",
    ]

    empty = _FakeResponse()
    # Zero hits across phrase and AND -> stops honestly with [] (no OR noise fallback).
    session_none = _FakeSession(empty, empty, _FakeResponse(_ONE_ENTRY_FEED))
    src_none = ArxivSearcher(registry=_zero_registry(), session=session_none)
    hits_none = src_none.search("a survey of graph neural networks", limit=3)
    assert hits_none == []
    assert [c["params"]["search_query"] for c in session_none.calls] == [
        'all:"a survey of graph neural networks"',
        "all:survey AND all:graph AND all:neural AND all:networks",
    ]


def test_arxiv_structured_and_single_word_zero_hit_make_single_request():
    empty_session = _FakeSession()
    src_empty = ArxivSearcher(registry=_zero_registry(), session=empty_session)
    assert src_empty.search("transformer", limit=3) == []
    assert src_empty.search("ti:nonexistent", limit=3) == []
    assert src_empty.search('"exact phrase"', limit=3) == []
    assert src_empty.search("foo OR bar", limit=3) == []
    assert len(empty_session.calls) == 4


def test_identifier_lookup_requires_requested_revision():
    import pytest

    src = ArxivSearcher(registry=_zero_registry(), session=_FakeSession(_FakeResponse(_ONE_ENTRY_FEED)))
    with pytest.raises(ValueError, match="different identifier or version"):
        src.get_paper_by_id("1706.03762v1")


def test_bad_feed_is_not_a_clean_miss_for_search_or_lookup():
    import pytest

    for content in (
        b"<feed",
        b"<html><body>temporarily unavailable</body></html>",
        b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/api/errors#bad</id></entry></feed>',
        b'<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
        b"<opensearch:totalResults>2</opensearch:totalResults></feed>",
    ):
        src = ArxivSearcher(
            registry=_zero_registry(),
            session=_FakeSession(_FakeResponse(content), _FakeResponse(content)),
        )
        with pytest.raises(ValueError):
            src.search("sample")
        with pytest.raises(ValueError):
            src.get_paper_by_id("1706.03762")
