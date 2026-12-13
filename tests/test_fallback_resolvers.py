"""Unit tests for the 4-stage OA fallback resolvers and lazy staged resolution."""

from __future__ import annotations

from typing import Any

import requests

from paperx.core.ids import parse_id
from paperx.core.model import Paper
from paperx.core.store import Store
from paperx.fetch.fallback import (
    Candidate,
    resolve_core,
    resolve_europepmc,
    resolver_chain,
)
from paperx.fetch.pdf import fetch_pdf

_MINIMAL_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class _FakeResponse:
    def __init__(self, status_code: int = 200, content: bytes = b"", json_data: Any = None) -> None:
        self.status_code = status_code
        self.content = content
        self.headers = {"Content-Length": str(len(content))} if content else {}
        self._json_data = json_data
        self.url = ""

    def iter_content(self, chunk_size: int = 65536):
        yield self.content

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no json")
        return self._json_data

    def __enter__(self):
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class _RouterSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.headers: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, **kwargs})
        resp = self.handler(url, kwargs)
        resp.url = url
        return resp


def test_resolver_chain_order():
    assert resolver_chain() == ("unpaywall",)
    assert resolver_chain(deep=True) == ("unpaywall", "core", "europepmc", "openaire")


def test_resolve_core_key_retry_and_doi_matching():
    doi = parse_id("10.1371/journal.pone.0000308")
    assert resolve_core(_RouterSession(lambda u, k: _FakeResponse()), parse_id("1706.03762")) == []

    def handler(url: str, kwargs: dict[str, Any]) -> _FakeResponse:
        auth = (kwargs.get("headers") or {}).get("Authorization")
        if auth == "Bearer bad-key":
            return _FakeResponse(status_code=401)
        return _FakeResponse(
            status_code=200,
            json_data={
                "results": [
                    {
                        "doi": "10.9999/other-paper",
                        "downloadUrl": "https://core.ac.uk/wrong.pdf",
                    },
                    {
                        "doi": "https://doi.org/10.1371/JOURNAL.PONE.0000308",
                        "downloadUrl": "https://core.ac.uk/download/right.pdf",
                        "sourceFulltextUrls": ["https://plos.org/article/right.pdf"],
                    },
                ]
            },
        )

    session = _RouterSession(handler)
    candidates = resolve_core(session, doi, api_key="bad-key")
    assert len(session.calls) == 2
    assert session.calls[0]["headers"]["Authorization"] == "Bearer bad-key"
    assert "headers" not in session.calls[1]
    assert [c.url for c in candidates] == [
        "https://core.ac.uk/download/right.pdf",
        "https://plos.org/article/right.pdf",
    ]
    assert all(c.origin == "core" for c in candidates)


def test_resolve_europepmc_extracts_pdf_and_pmcid_with_doi_guard():
    doi = parse_id("10.1371/journal.pone.0000308")
    assert resolve_europepmc(_RouterSession(lambda u, k: _FakeResponse()), parse_id("1706.03762")) == []

    session = _RouterSession(
        lambda url, kwargs: _FakeResponse(
            status_code=200,
            json_data={
                "resultList": {
                    "result": [
                        {
                            "doi": "10.9999/mismatch",
                            "pmcid": "PMC999999",
                        },
                        {
                            "doi": "10.1371/journal.pone.0000308",
                            "pmcid": "PMC1817752",
                            "fullTextUrlList": {
                                "fullTextUrl": [
                                    {"documentStyle": "html", "url": "https://europepmc.org/article/html"},
                                    {"documentStyle": "pdf", "url": "https://europepmc.org/article/pdf"},
                                ]
                            },
                        },
                    ]
                }
            },
        )
    )
    candidates = resolve_europepmc(session, doi)
    assert [c.url for c in candidates] == [
        "https://europepmc.org/article/pdf",
        "https://europepmc.org/articles/PMC1817752?pdf=render",
    ]
    assert all(c.origin == "europepmc" for c in candidates)


def test_fetch_pdf_lazy_staged_resolution_stops_on_first_working_stage(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")
    monkeypatch.setenv("CORE_API_KEY", "core-secret")

    doi = parse_id("10.1371/journal.pone.0000308")

    # Stage 1 (Unpaywall) succeeds -> CORE, Europe PMC, OpenAIRE must NOT be called.
    store1 = Store(tmp_path / "s1")
    session1 = _RouterSession(
        lambda url, kwargs: (
            _FakeResponse(
                200,
                json_data={"best_oa_location": {"url_for_pdf": "https://repo.example.org/oa.pdf"}},
            )
            if "unpaywall" in url
            else _FakeResponse(200, content=_MINIMAL_PDF)
            if url == "https://repo.example.org/oa.pdf"
            else (_ for _ in ()).throw(AssertionError(f"unexpected later resolver call: {url}"))
        )
    )
    rep1 = fetch_pdf(doi, store=store1, session=session1, allow_title_check=False, deep=True)
    assert rep1.ok
    assert [a.origin for a in rep1.attempts] == ["unpaywall"]
    assert len(session1.calls) == 2

    # Stage 1 returns 403 candidate; Stage 2 (CORE) succeeds -> Europe PMC & OpenAIRE skipped.
    store2 = Store(tmp_path / "s2")
    session2 = _RouterSession(
        lambda url, kwargs: (
            _FakeResponse(
                200,
                json_data={"best_oa_location": {"url_for_pdf": "https://repo.example.org/blocked.pdf"}},
            )
            if "unpaywall" in url
            else _FakeResponse(403)
            if url == "https://repo.example.org/blocked.pdf"
            else _FakeResponse(
                200,
                json_data={"results": [{"doi": doi.value, "downloadUrl": "https://core.ac.uk/good.pdf"}]},
            )
            if "core.ac.uk/v3" in url
            else _FakeResponse(200, content=_MINIMAL_PDF)
            if url == "https://core.ac.uk/good.pdf"
            else (_ for _ in ()).throw(AssertionError(f"unexpected later resolver call: {url}"))
        )
    )
    rep2 = fetch_pdf(doi, store=store2, session=session2, allow_title_check=False, deep=True)
    assert rep2.ok
    assert [a.origin for a in rep2.attempts] == ["unpaywall", "core"]
    assert not any("ebi.ac.uk" in c["url"] or "openaire" in c["url"] for c in session2.calls)


def test_fetch_pdf_default_skips_deep_resolvers_and_surfaces_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")

    doi = parse_id("10.1371/journal.pone.0000308")
    store = Store(tmp_path / "default_only")
    session = _RouterSession(
        lambda url, kwargs: (
            _FakeResponse(403)
            if "unpaywall" in url
            else (_ for _ in ()).throw(AssertionError(f"unexpected deep resolver call: {url}"))
        )
    )
    rep = fetch_pdf(doi, store=store, session=session, allow_title_check=False)
    assert not rep.ok
    assert len(session.calls) == 1
    assert any("unpaywall: HTTP 403" in note for note in rep.notes)
    assert not any("no open copy" in note for note in rep.notes)


def test_fetch_pdf_all_resolvers_empty_reports_accurate_notes(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
    monkeypatch.delenv("PAPERX_UNPAYWALL_EMAIL", raising=False)
    monkeypatch.delenv("EMAIL", raising=False)
    monkeypatch.delenv("PAPERX_EMAIL", raising=False)

    doi = parse_id("10.1093/bib/bbad467")
    store_no_email_default = Store(tmp_path / "s_no_email_default")
    session_default = _RouterSession(
        lambda url, kwargs: (_ for _ in ()).throw(AssertionError(f"unexpected call: {url}"))
    )
    rep_no_email_default = fetch_pdf(
        doi, store=store_no_email_default, session=session_default, allow_title_check=False
    )
    assert not rep_no_email_default.ok
    assert "Unpaywall was not queried" in rep_no_email_default.notes[0]
    assert "paperx config set email" in rep_no_email_default.notes[0]

    store_no_email = Store(tmp_path / "s_no_email")
    session = _RouterSession(lambda url, kwargs: _FakeResponse(200, json_data={}))
    rep_no_email = fetch_pdf(doi, store=store_no_email, session=session, allow_title_check=False, deep=True)
    assert not rep_no_email.ok
    assert "CORE, Europe PMC and OpenAIRE" in rep_no_email.notes[0]
    assert "paperx config set email" in rep_no_email.notes[0]

    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")
    store_with_email = Store(tmp_path / "s_with_email")
    session2 = _RouterSession(lambda url, kwargs: _FakeResponse(200, json_data={}))
    rep_with_email = fetch_pdf(doi, store=store_with_email, session=session2, allow_title_check=False)
    assert not rep_with_email.ok
    assert "Unpaywall was queried and returned no open copy" in rep_with_email.notes[0]
    assert "--deep" in rep_with_email.notes[0]

    store_deep = Store(tmp_path / "s_deep")
    session3 = _RouterSession(lambda url, kwargs: _FakeResponse(200, json_data={}))
    rep_deep = fetch_pdf(doi, store=store_deep, session=session3, allow_title_check=False, deep=True)
    assert not rep_deep.ok
    assert "Unpaywall, CORE, Europe PMC and OpenAIRE were queried" in rep_deep.notes[0]


def test_resolve_core_with_real_session_case_insensitive_headers(monkeypatch):
    doi = parse_id("10.1371/journal.pone.0000308")
    session = requests.Session()
    session.headers["Authorization"] = "Bearer preexisting"
    seen_auth: list[Any] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResponse:
        seen_auth.append((kwargs.get("headers") or {}).get("Authorization"))
        if len(seen_auth) == 1:
            return _FakeResponse(401)
        return _FakeResponse(
            200,
            json_data={"results": [{"doi": doi.value, "downloadUrl": "https://core.ac.uk/download/ok.pdf"}]},
        )

    monkeypatch.setattr(session, "get", fake_get)
    candidates = resolve_core(session, doi, api_key="bad-key")
    assert [c.url for c in candidates] == ["https://core.ac.uk/download/ok.pdf"]
    assert seen_auth == ["Bearer bad-key", None]
    assert session.headers["Authorization"] == "Bearer preexisting"


def test_resolve_core_and_europepmc_guard_malformed_json_and_non_pdf_urls():
    doi = parse_id("10.1371/journal.pone.0000308")

    # Malformed shapes must safely yield [] instead of raising AttributeError/TypeError.
    for payload in (
        {"results": {"unexpected": 1}},
        {"results": ["not-a-dict"]},
        {"results": [{"doi": doi.value, "downloadUrl": 123, "sourceFulltextUrls": [None, 42, "https://x.org/paper.html"]}]},
    ):
        assert resolve_core(_RouterSession(lambda u, k, p=payload: _FakeResponse(200, json_data=p)), doi) == []

    for payload in (
        {"resultList": ["bad"]},
        {"resultList": {"result": "bad"}},
        {"resultList": {"result": [{"doi": doi.value, "fullTextUrlList": "bad"}]}},
        {"resultList": {"result": [{"doi": doi.value, "fullTextUrlList": {"fullTextUrl": "bad"}}]}},
    ):
        assert resolve_europepmc(_RouterSession(lambda u, k, p=payload: _FakeResponse(200, json_data=p)), doi) == []

    # Subscription ('S') links are placed after OA links, and non-PDF HTML links are filtered out.
    epmc_session = _RouterSession(
        lambda u, k: _FakeResponse(
            200,
            json_data={
                "resultList": {
                    "result": [
                        {
                            "doi": doi.value,
                            "fullTextUrlList": {
                                "fullTextUrl": [
                                    {"documentStyle": "html", "availabilityCode": "OA", "url": "https://epmc.org/fulltext.html"},
                                    {"documentStyle": "pdf", "availabilityCode": "S", "url": "https://publisher.org/sub-only.pdf"},
                                    {"documentStyle": "pdf", "availabilityCode": "OA", "url": "https://repo.org/open.pdf"},
                                ]
                            },
                        }
                    ]
                }
            },
        )
    )
    candidates = resolve_europepmc(epmc_session, doi)
    assert [c.url for c in candidates] == ["https://repo.org/open.pdf", "https://publisher.org/sub-only.pdf"]


def test_fetch_pdf_doi_failing_direct_candidates_fall_back_to_oa_resolvers(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")

    doi = parse_id("10.1371/journal.pone.0000308")
    paper = Paper(
        title="",
        doi="10.1371/journal.pone.0000308",
        source="crossref",
        pdf_url="https://publisher.example.org/broken.pdf",
    )
    extra = [Candidate(url="https://mirror.example.org/blocked.pdf", origin="extra", identifier=doi)]
    store = Store(tmp_path / "store")
    session = _RouterSession(
        lambda url, kwargs: (
            _FakeResponse(404)
            if url == "https://publisher.example.org/broken.pdf"
            else _FakeResponse(403)
            if url == "https://mirror.example.org/blocked.pdf"
            else _FakeResponse(
                200,
                json_data={"best_oa_location": {"url_for_pdf": "https://repo.example.org/oa.pdf"}},
            )
            if "unpaywall" in url
            else _FakeResponse(200, content=_MINIMAL_PDF)
            if url == "https://repo.example.org/oa.pdf"
            else (_ for _ in ()).throw(AssertionError(f"unexpected url: {url}"))
        )
    )
    rep = fetch_pdf(
        doi,
        store=store,
        session=session,
        paper=paper,
        extra_urls=extra,
        allow_title_check=False,
    )
    assert rep.ok
    assert [a.origin for a in rep.attempts] == ["crossref", "extra", "unpaywall"]
    assert rep.attempts[2].ok


def test_blocked_oa_copy_is_not_a_confirmed_paywall(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_UNPAYWALL_EMAIL", "test@example.org")
    report = fetch_pdf(
        parse_id("10.1234/oa"),
        store=Store(tmp_path),
        session=_RouterSession(
            lambda url, kwargs: _FakeResponse(200, json_data={"best_oa_location": {"url_for_pdf": "https://example.org/a.pdf"}})
            if "unpaywall" in url
            else _FakeResponse(403)
        ),
        allow_title_check=False,
    )
    assert report.error_kind == "http_4xx"
    assert report.error_status == 403
    assert "403" in report.reason
