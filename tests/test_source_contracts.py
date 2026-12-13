"""Parameterized offline contract tests across all eight registered connectors."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest
import requests

from paperx.cli.renderers import _format_unavailable_reason
from paperx.core.config import DEFAULT_SOURCES, OPT_IN_SOURCES, REGISTERED_SOURCES, Settings
from paperx.core.health import SourceHealth
from paperx.core.model import Paper
from paperx.core.quota import HTTP_4XX_COOLDOWN_SECONDS, QuotaCache
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.core.userconfig import _KEY_TO_ENV, CONFIG_KEYS, KNOWN_KEYS, quota_sources_for_key
from paperx.sources import SOURCES, build, search_all_sync
from paperx.sources.arxiv import ArxivRateLimitError


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        content: bytes | str = b"",
        json_data: Any = None,
        headers: Optional[dict[str, str]] = None,
        text: Optional[str] = None,
    ) -> None:
        self.status_code = status_code
        self.content = content.encode("utf-8") if isinstance(content, str) else content
        self._json_data = json_data
        self.headers = dict(headers or {})
        self.text = text if text is not None else self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no json body")
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class _ScriptedSession:
    def __init__(self, items: list[Any], *, repeat_last: bool = False) -> None:
        self._items = list(items)
        self._repeat_last = repeat_last
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.auth: Any = None

    def get(
        self,
        url: str,
        params: Any = None,
        headers: Any = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        self.calls.append(
            {
                "url": url,
                "params": dict(params) if isinstance(params, dict) else params,
                "headers": dict(headers) if isinstance(headers, dict) else headers,
                "request_headers": requests.Request(
                    "GET", url, auth=kwargs.get("auth"), headers={**self.headers, **(headers or {})}
                ).prepare().headers,
                "timeout": timeout,
            }
        )
        item = self._items.pop(0) if len(self._items) > 1 or not self._repeat_last else self._items[0]
        if isinstance(item, BaseException):
            raise item
        return item


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


def _atom_feed(entries: list[tuple[str, str]], *, total: Optional[int] = None) -> bytes:
    total_val = len(entries) if total is None else total
    entry_xml = "".join(
        f"""
  <entry>
    <id>http://arxiv.org/abs/{aid}</id>
    <title>{title}</title>
    <summary>Summary for {aid}</summary>
    <published>2024-01-01T00:00:00Z</published>
    <updated>2024-01-02T00:00:00Z</updated>
    <author><name>Ada Lovelace</name></author>
    <category term="cs.CL"/>
  </entry>"""
        for aid, title in entries
    )
    return (
        '<?xml version="1.0"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">'
        "<id>http://arxiv.org/api/query</id>"
        f"<opensearch:totalResults>{total_val}</opensearch:totalResults>"
        f"{entry_xml}\n</feed>"
    ).encode("utf-8")


def _empty_response(source_name: str) -> _FakeResponse:
    if source_name == "arxiv":
        return _FakeResponse(200, content=_atom_feed([]))
    if source_name == "openreview":
        return _FakeResponse(200, json_data={"notes": []})
    if source_name == "crossref":
        return _FakeResponse(200, json_data={"message": {"items": []}})
    if source_name == "europepmc":
        return _FakeResponse(200, json_data={"resultList": {"result": []}})
    if source_name == "openalex":
        return _FakeResponse(200, json_data={"results": []})
    if source_name == "core":
        return _FakeResponse(200, json_data={"results": []})
    if source_name == "zenodo":
        return _FakeResponse(200, json_data={"hits": {"hits": []}})
    raise AssertionError(f"unknown source {source_name}")


def _mixed_payload_response(source_name: str, valid_count: int) -> _FakeResponse:
    """Build a valid response with malformed/filtered items ahead of ``valid_count`` good papers."""
    if source_name == "arxiv":
        bad_entry = (
            "<entry><id>http://arxiv.org/abs/0000.00000v1</id>"
            "<title>Broken Dates</title><published>bad-date</published></entry>"
        )
        good = "".join(
            f"""
  <entry>
    <id>http://arxiv.org/abs/2401.{10000 + i}v1</id>
    <title>ArXiv Valid {i}</title>
    <summary>Abstract</summary>
    <published>2024-01-01T00:00:00Z</published>
    <updated>2024-01-01T00:00:00Z</updated>
    <author><name>Ada Lovelace</name></author>
    <category term="cs.LG"/>
  </entry>"""
            for i in range(valid_count)
        )
        xml = (
            '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
            f"{bad_entry}{good}</feed>"
        )
        return _FakeResponse(200, content=xml)

    if source_name == "openreview":
        notes = [
            {"id": "private1", "forum": "private1", "readers": ["~Author1"], "content": {"title": {"value": "Private"}}},
            {"id": "reply1", "forum": "f1", "replyto": "f1", "readers": ["everyone"], "content": {"title": {"value": "Review"}}},
            {"id": "rej1", "forum": "rej1", "readers": ["everyone"], "content": {"title": {"value": "Rejected"}, "authors": {"value": ["A"]}, "venue": {"value": "Rejected from ICLR"}}},
        ] + [
            {
                "id": f"or{i}",
                "forum": f"or{i}",
                "readers": ["everyone"],
                "content": {
                    "title": {"value": f"OpenReview Valid {i}"},
                    "authors": {"value": ["Ada Lovelace"]},
                    "venue": {"value": "ICLR 2024"},
                },
            }
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"notes": notes})

    if source_name == "crossref":
        prefix = "10.1000"
        items = [
            {"DOI": f"{prefix}/comp", "type": "component", "title": ["Figure 1"]},
            {"DOI": f"{prefix}/rev", "type": "peer-review", "title": ["Review"]},
            {"DOI": f"{prefix}/notitle", "type": "journal-article", "title": []},
        ] + [
            {
                "DOI": f"{prefix}/ok.{i}",
                "type": "journal-article",
                "title": [f"Crossref Valid {i}"],
                "author": [{"given": "Ada", "family": "Lovelace"}],
            }
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"message": {"items": items}})

    if source_name == "europepmc":
        items = [
            {"id": "", "source": "MED", "title": "No ID"},
            {"id": "999", "source": "MED", "title": ""},
        ] + [
            {"id": f"1000{i}", "source": "MED", "title": f"EPMC Valid {i}", "pubYear": "2024"}
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"resultList": {"result": items}})

    if source_name == "openalex":
        items = [
            {"id": "https://openalex.org/W0", "title": ""},
            {"id": "https://openalex.org/W1", "title": None},
        ] + [
            {"id": f"https://openalex.org/W100{i}", "title": f"OpenAlex Valid {i}", "publication_year": 2024}
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"results": items})

    if source_name == "core":
        items = [
            {"id": "", "title": "Missing ID"},
            {"id": 99, "title": ""},
        ] + [
            {"id": 200 + i, "title": f"CORE Valid {i}", "yearPublished": 2024}
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"results": items})

    if source_name == "zenodo":
        hits = [
            {"id": 1, "metadata": {"title": ""}},
        ] + [
            {"id": 100 + i, "metadata": {"title": f"Zenodo Valid {i}", "publication_date": "2024-01-01"}}
            for i in range(valid_count)
        ]
        return _FakeResponse(200, json_data={"hits": {"hits": hits}})

    raise AssertionError(f"unknown source {source_name}")


def _build_connector(
    name: str,
    responses: list[Any],
    *,
    repeat_last: bool = False,
    quota_cache: Optional[QuotaCache] = None,
    **kwargs: Any,
):
    session = _ScriptedSession(responses, repeat_last=repeat_last)
    if name == "core" and "api_key" not in kwargs:
        kwargs["api_key"] = ""
    if name == "zenodo" and "access_token" not in kwargs:
        kwargs["access_token"] = ""
    connector = build(name, registry=_zero_registry(), session=session, **kwargs)
    connector.sleep = lambda _s: None
    if quota_cache is not None:
        connector._quota_cache = quota_cache
    return connector, session


_LIMIT_CEILINGS: dict[str, tuple[str, int]] = {
    "arxiv": ("max_results", 2000),
    "openreview": ("limit", 100),
    "crossref": ("rows", 1000),
    "europepmc": ("pageSize", 1000),
    "openalex": ("per_page", 100),
    "core": ("limit", 100),
    "zenodo": ("size", 25),
}


def test_registry_and_config_contracts():
    assert tuple(SOURCES) == REGISTERED_SOURCES
    assert REGISTERED_SOURCES == DEFAULT_SOURCES + OPT_IN_SOURCES
    assert set(KNOWN_KEYS) == set(_KEY_TO_ENV) == set(CONFIG_KEYS)
    for key in CONFIG_KEYS:
        for target in quota_sources_for_key(key):
            assert target in SOURCES or target == "unpaywall"

    optional = {name for name, cls in SOURCES.items() if cls.KEY_OPTIONAL}
    assert optional == {"core", "openalex", "zenodo"}


@pytest.mark.parametrize("source_name", REGISTERED_SOURCES)
def test_limit_validation_clamping_and_truncation(source_name: str):
    connector, session = _build_connector(source_name, [_empty_response(source_name)])
    for bad_limit in (0, -1, -50, True, False, "not-an-int"):
        with pytest.raises(ValueError):
            connector.search("transformer", limit=bad_limit)  # type: ignore[arg-type]
    assert session.calls == []

    connector_big, sess_big = _build_connector(source_name, [_empty_response(source_name)])
    assert connector_big.search("transformer", limit=5000) == []
    param_name, expected_max = _LIMIT_CEILINGS[source_name]
    assert sess_big.calls[0]["params"][param_name] == expected_max

    connector_trim, _ = _build_connector(source_name, [_mixed_payload_response(source_name, 7)])
    papers = connector_trim.search("transformer", limit=3)
    assert len(papers) == 3
    assert all(isinstance(p, Paper) for p in papers)
    assert all(p.source == source_name and p.title for p in papers)


@pytest.mark.parametrize("source_name", REGISTERED_SOURCES)
def test_empty_response_and_retry_recovery(source_name: str):
    connector, sess = _build_connector(source_name, [_empty_response(source_name)])
    assert connector.search("transformer", limit=5) == []
    assert len(sess.calls) >= 1

    # 503 followed by 200 recovers transparently without losing the source.
    connector_503, sess_503 = _build_connector(
        source_name,
        [_FakeResponse(503), _mixed_payload_response(source_name, 2)],
    )
    recovered = connector_503.search("transformer", limit=2)
    assert len(recovered) == 2
    assert len(sess_503.calls) == 2


@pytest.mark.parametrize("source_name", REGISTERED_SOURCES)
def test_quota_cooldown_and_http_error_classification_contracts(source_name: str, tmp_path: Path):
    now = [1000.0]
    cache = QuotaCache(tmp_path / f"{source_name}_quota.json", clock=lambda: now[0])

    # 1. 429 with reset header fails fast in 1 call and caches cooldown.
    c_quota, s_quota = _build_connector(
        source_name,
        [_FakeResponse(429, headers={"X-RateLimit-Reset": "3600"})],
        quota_cache=cache,
    )
    res_q = search_all_sync("transformer", [c_quota])
    assert len(s_quota.calls) == 1
    assert res_q.source_status[source_name]["kind"] == "quota"
    assert res_q.source_status[source_name]["retry_after"] == 3600

    c_quota2, s_quota2 = _build_connector(source_name, [], quota_cache=cache)
    res_q2 = search_all_sync("transformer", [c_quota2])
    assert s_quota2.calls == []
    assert res_q2.source_status[source_name]["skipped"] is True
    cache.clear(source_name)

    # 2. 503 exhaustion surfaces http_5xx with status_code=503 (never []).
    c_503, _ = _build_connector(source_name, [_FakeResponse(503)], repeat_last=True, quota_cache=cache)
    res_503 = search_all_sync("transformer", [c_503])
    assert res_503.source_status[source_name]["kind"] == "http_5xx"
    assert res_503.source_status[source_name]["status_code"] == 503
    assert _format_unavailable_reason(res_503.source_status[source_name]) == "HTTP 503"

    # 3. Timeout and SSLError surface timeout / network (never []).
    c_to, _ = _build_connector(
        source_name, [requests.Timeout("timed out")], repeat_last=True, quota_cache=cache
    )
    assert search_all_sync("transformer", [c_to]).source_status[source_name]["kind"] == "timeout"

    c_net, _ = _build_connector(
        source_name,
        [requests.exceptions.SSLError("UNEXPECTED_EOF")],
        repeat_last=True,
        quota_cache=cache,
    )
    assert search_all_sync("transformer", [c_net]).source_status[source_name]["kind"] == "network"

    # 4. HTTP 400 is never retried and never triggers 4xx cooldown.
    c_400, s_400 = _build_connector(
        source_name,
        [_FakeResponse(400, json_data={"message": "bad filter"})],
        quota_cache=cache,
    )
    res_400 = search_all_sync("transformer", [c_400])
    assert len(s_400.calls) == 1
    assert res_400.source_status[source_name]["kind"] == "http_4xx"
    assert res_400.source_status[source_name]["status_code"] == 400
    assert cache.active_cooldown(source_name, scope=c_400._quota_scope()) is None

    # 5. Two consecutive 403s activate 10m cooldown (without key on CORE).
    c_403_1, s_403_1 = _build_connector(source_name, [_FakeResponse(403)], quota_cache=cache)
    res_403_1 = search_all_sync("transformer", [c_403_1])
    assert len(s_403_1.calls) == 1
    assert res_403_1.source_status[source_name]["kind"] == "http_4xx"
    assert res_403_1.source_status[source_name]["status_code"] == 403
    assert cache.active_cooldown(source_name, scope=c_403_1._quota_scope()) is None

    c_403_2, s_403_2 = _build_connector(source_name, [_FakeResponse(403)], quota_cache=cache)
    search_all_sync("transformer", [c_403_2])
    assert len(s_403_2.calls) == 1
    assert cache.active_cooldown(source_name, scope=c_403_2._quota_scope()) is not None

    c_403_3, s_403_3 = _build_connector(source_name, [], quota_cache=cache)
    res_403_3 = search_all_sync("transformer", [c_403_3])
    assert s_403_3.calls == []
    assert res_403_3.source_status[source_name] == {
        "kind": "http_4xx",
        "status_code": 403,
        "message": "skipped: HTTP 403 repeated 2 times; cooling down for 10m",
        "retry_after": int(HTTP_4XX_COOLDOWN_SECONDS),
        "skipped": True,
    }
    assert (
        _format_unavailable_reason(res_403_3.source_status[source_name])
        == "HTTP 403, cooling down ~10m"
    )

    # Cooldown clears after window expires on next 200.
    now[0] += HTTP_4XX_COOLDOWN_SECONDS + 1.0
    c_ok, _ = _build_connector(source_name, [_empty_response(source_name)], quota_cache=cache)
    assert search_all_sync("transformer", [c_ok]).ok
    assert cache.active_cooldown(source_name, scope=c_ok._quota_scope()) is None


def test_crossref_acm_and_openreview_full_recall_past_client_filters():
    # OpenReview paginates past a page full of rejected/non-public notes.
    rejected_page = [
        {
            "id": f"rej{i}",
            "forum": f"rej{i}",
            "readers": ["everyone"],
            "content": {
                "title": {"value": f"Rejected {i}"},
                "authors": {"value": ["A"]},
                "venue": {"value": "ICLR 2024 Conference Withdrawn Submission"},
            },
        }
        for i in range(50)
    ]
    valid_page = [
        {
            "id": "good1",
            "forum": "good1",
            "readers": ["everyone"],
            "content": {"title": {"value": "Accepted One"}, "authors": {"value": ["A"]}, "venue": {"value": "ICLR 2024"}},
        },
        {
            "id": "good2",
            "forum": "good2",
            "readers": ["everyone"],
            "content": {"title": {"value": "Accepted Two"}, "authors": {"value": ["B"]}, "venue": {"value": "ICLR 2024"}},
        },
    ]
    or_conn, or_sess = _build_connector(
        "openreview",
        [_FakeResponse(200, json_data={"notes": rejected_page}), _FakeResponse(200, json_data={"notes": valid_page})],
    )
    or_papers = or_conn.search("transformer", limit=2)
    assert [p.paper_id for p in or_papers] == ["good1", "good2"]
    assert len(or_sess.calls) == 2

    # Crossref and ACM overfetch when the top 9 rows are NON_PAPER_TYPES.
    cr_conn, cr_sess = _build_connector("crossref", [_mixed_payload_response("crossref", 3)])
    cr_papers = cr_conn.search("attention", limit=3)
    assert len(cr_papers) == 3
    assert cr_sess.calls[0]["params"]["rows"] >= 12


def test_arxiv_406_and_soft_rate_limit_inside_base_retry(tmp_path: Path):
    cache = QuotaCache(tmp_path / "arxiv_quota.json")
    atom = _atom_feed([("1706.03762v7", "Attention Is All You Need")])

    # 1. Soft rate limit ("Rate exceeded.") retries and recovers.
    ax_rec, s_rec = _build_connector(
        "arxiv",
        [_FakeResponse(200, content=b"Rate exceeded."), _FakeResponse(200, content=atom)],
        quota_cache=cache,
    )
    papers = ax_rec.search("all:attention", limit=1)
    assert len(papers) == 1
    assert len(s_rec.calls) == 2

    # 2. Persistent soft rate limit raises ArxivRateLimitError with kind='http_4xx'.
    ax_fail, _ = _build_connector(
        "arxiv",
        [_FakeResponse(200, content=b"Rate exceeded.")],
        repeat_last=True,
        quota_cache=cache,
    )
    with pytest.raises(ArxivRateLimitError) as exc_info:
        ax_fail.search("all:attention", limit=1)
    assert exc_info.value.kind == "http_4xx"
    assert SourceHealth.from_error("arxiv", exc_info.value).kind == "http_4xx"

    # 3. Usable 406 feed succeeds and clears any streak.
    ax_406_ok, _ = _build_connector("arxiv", [_FakeResponse(406, content=atom)], quota_cache=cache)
    assert len(ax_406_ok.search("all:attention", limit=1)) == 1
    assert cache.active_cooldown("arxiv", scope=ax_406_ok._quota_scope()) is None

    # 4. Unusable 406 retries and triggers cooldown after 2 failed searches.
    for _ in range(2):
        ax_bad, _ = _build_connector(
            "arxiv", [_FakeResponse(406, content=b"<html>nope</html>")], repeat_last=True, quota_cache=cache
        )
        with pytest.raises(requests.HTTPError):
            ax_bad.search("all:attention", limit=1)
    assert cache.active_cooldown("arxiv", scope=ax_bad._quota_scope()) is not None


def test_core_anonymous_fallback_retries_5xx_and_isolates_4xx_scope(tmp_path: Path):
    cache = QuotaCache(tmp_path / "core_quota.json")

    # 401 with key -> anonymous replay hits 503 then recovers 200.
    core_ok, sess_ok = _build_connector(
        "core",
        [
            _FakeResponse(401),
            _FakeResponse(503),
            _FakeResponse(200, json_data={"results": [{"id": 1, "title": "Recovered"}]}),
        ],
        api_key="bad-key",
        quota_cache=cache,
    )
    papers = core_ok.search("gnn", limit=1)
    assert [p.title for p in papers] == ["Recovered"]
    assert sess_ok.calls[0]["request_headers"].get("Authorization") == "Bearer bad-key"
    assert "Authorization" not in sess_ok.calls[1]["request_headers"]
    assert "Authorization" not in sess_ok.calls[2]["request_headers"]
    assert "Authorization" not in core_ok.session.headers

    # If anonymous fallback ALSO returns 403 twice, cooldown applies ONLY to anonymous scope.
    for _ in range(2):
        c_fail, _ = _build_connector(
            "core", [_FakeResponse(403), _FakeResponse(403)], api_key="bad-key", quota_cache=cache
        )
        with pytest.raises(requests.HTTPError):
            c_fail.search("gnn", limit=1)
    assert cache.active_cooldown("core", scope=c_fail._quota_scope()) is None

    c_new_key, s_new_key = _build_connector(
        "core",
        [_FakeResponse(200, json_data={"results": [{"id": 2, "title": "With Good Key"}]})],
        api_key="good-key",
        quota_cache=cache,
    )
    assert [p.title for p in c_new_key.search("gnn", limit=1)] == ["With Good Key"]
    assert len(s_new_key.calls) == 1


@pytest.mark.parametrize(
    "source_name, identifier",
    [
        ("arxiv", "1706.03762"),
        ("openreview", "abcDEF123"),
        ("crossref", "10.1000/missing"),
        ("openalex", "W2741809807"),
        ("europepmc", "PMID:12345678"),
    ],
)
def test_single_id_lookup_404_vs_outage_contract(source_name: str, identifier: str):
    # Empty / 404 returns None cleanly.
    resp_404 = _empty_response(source_name) if source_name in {"arxiv", "openreview", "europepmc"} else _FakeResponse(404)
    c_404, _ = _build_connector(source_name, [resp_404])
    lookup = c_404.get_paper_by_doi if source_name == "crossref" else c_404.get_paper_by_id
    assert lookup(identifier) is None

    # 503 and Timeout must raise, never silently return None.
    c_503, _ = _build_connector(source_name, [_FakeResponse(503)], repeat_last=True)
    lookup_503 = c_503.get_paper_by_doi if source_name == "crossref" else c_503.get_paper_by_id
    with pytest.raises(Exception):
        lookup_503(identifier)

    c_to, _ = _build_connector(source_name, [requests.Timeout("timed out")], repeat_last=True)
    lookup_to = c_to.get_paper_by_doi if source_name == "crossref" else c_to.get_paper_by_id
    with pytest.raises(Exception):
        lookup_to(identifier)


def test_shared_transport_keeps_provider_credentials_isolated(monkeypatch):
    """Exercise requests' actual header preparation. No I/O, no live credentials."""
    from urllib.parse import urlsplit

    from paperx.sources import CORESearcher, OpenAlexSearcher, OpenReviewSearcher, ZenodoSearcher

    session = requests.Session()
    session.trust_env = False
    seen = []

    def capture(request, **kwargs):
        seen.append((urlsplit(request.url).hostname, request.headers.get("Authorization")))
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        return response

    monkeypatch.setattr(session, "send", capture)
    oa = OpenAlexSearcher(api_key="oa-example", session=session)
    core = CORESearcher(api_key="core-example", session=session)
    zen = ZenodoSearcher(access_token="zen-example", session=session)
    review = OpenReviewSearcher(session=session)
    for provider in (oa, core, zen, review):
        provider._get()
    assert seen == [
        ("api.openalex.org", "Bearer oa-example"),
        ("api.core.ac.uk", "Bearer core-example"),
        ("zenodo.org", "Bearer zen-example"),
        ("api2.openreview.net", None),
    ]
    assert "Authorization" not in session.headers and session.auth is None
