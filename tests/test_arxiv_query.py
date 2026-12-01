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


def test_arxiv_multi_word_prose_is_anded_per_term():
    assert (
        ArxivSearcher._build_search_query("segment anything medical")
        == "all:segment AND all:anything AND all:medical"
    )
    assert (
        ArxivSearcher._build_search_query("  graph   neural  nets  ")
        == "all:graph AND all:neural AND all:nets"
    )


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


def test_arxiv_search_with_year_wraps_anded_query():
    session = _FakeSession()
    src = ArxivSearcher(registry=_zero_registry(), session=session)
    src.search("segment anything medical", limit=5, year=2024)
    q = session.calls[0]["params"]["search_query"]
    assert q == "(all:segment AND all:anything AND all:medical) AND submittedDate:[202401010000 TO 202412312359]"
