"""Regression tests for Zenodo query construction and default sort (D11)."""

from __future__ import annotations

from typing import Any

from paperx.core.config import Settings
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.sources.zenodo import ZenodoSearcher


class _FakeResponse:
    def __init__(self, json_data: Any = None) -> None:
        self.status_code = 200
        self._json_data = json_data or {"hits": {"hits": []}}
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._json_data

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


def test_zenodo_multi_word_prose_uses_and_and_bestmatch_default():
    session = _FakeSession()
    src = ZenodoSearcher(registry=_zero_registry(), session=session)
    src.search("attention is all you need", limit=4)
    params = session.calls[0]["params"]
    assert params["q"] == "attention AND is AND all AND you AND need"
    assert params["sort"] == "bestmatch"


def test_zenodo_single_word_and_empty_queries():
    assert ZenodoSearcher._build_search_query("transformer") == "transformer"
    assert ZenodoSearcher._build_search_query("") == ""
    assert ZenodoSearcher._build_search_query("   ") == ""


def test_zenodo_structured_elasticsearch_syntax_passes_through():
    assert ZenodoSearcher._build_search_query('title:"attention"') == 'title:"attention"'
    assert ZenodoSearcher._build_search_query("creators.name:Vaswani") == "creators.name:Vaswani"
    assert ZenodoSearcher._build_search_query("transformer OR diffusion") == "transformer OR diffusion"
    assert ZenodoSearcher._build_search_query('"exact phrase"') == '"exact phrase"'
    assert ZenodoSearcher._build_search_query("+transformer -vision") == "+transformer -vision"


def test_zenodo_year_filter_and_explicit_sort_override():
    session = _FakeSession()
    src = ZenodoSearcher(registry=_zero_registry(), session=session)
    src.search("attention is all you need", limit=4, year=2024, sort="mostrecent")
    params = session.calls[0]["params"]
    assert (
        params["q"]
        == "(attention AND is AND all AND you AND need) AND publication_date:[2024-01-01 TO 2024-12-31]"
    )
    assert params["sort"] == "mostrecent"


def test_zenodo_clamps_limit_by_token_tier():
    anon_session = _FakeSession()
    anon = ZenodoSearcher(registry=_zero_registry(), session=anon_session)
    anon.search("graphene", limit=26)
    assert anon_session.calls[0]["params"]["size"] == 25

    anon_large_session = _FakeSession()
    anon_large = ZenodoSearcher(registry=_zero_registry(), session=anon_large_session)
    anon_large.search("graphene", limit=200)
    assert anon_large_session.calls[0]["params"]["size"] == 25

    auth_session = _FakeSession()
    auth = ZenodoSearcher(access_token="tok", registry=_zero_registry(), session=auth_session)
    auth.search("graphene", limit=150)
    assert auth_session.calls[0]["params"]["size"] == 100
