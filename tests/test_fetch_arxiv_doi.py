"""Offline tests for arXiv DataCite DOI (10.48550/arXiv.*) handling in fetch/tex/html."""

from __future__ import annotations

import io
import tarfile
from types import SimpleNamespace
from typing import Any

from paperx.cli.commands import cmd_fetch, cmd_html, cmd_tex
from paperx.cli.output import EXIT_OK
from paperx.core.ids import ARXIV, parse_id
from paperx.core.model import Paper
from paperx.core.store import HTML, LATEX, PDF, Store
from paperx.fetch import ensure, ensure_all, fetch_html, fetch_latex, fetch_pdf, fetch_report


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes = b"", json_data: Any = None) -> None:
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

    def raise_for_status(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class _ArxivOnlySession:
    def __init__(self, routes: dict[str, bytes]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(url)
        if any(host in url for host in ("openaire", "unpaywall", "core.ac.uk", "ebi.ac.uk")):
            raise AssertionError(f"arXiv DataCite DOI must not hit OA resolver: {url}")
        for pattern, body in self.routes.items():
            if pattern in url:
                resp = _FakeResponse(200, body)
                resp.url = url
                return resp
        return _FakeResponse(404, b"not found")


def _tar_gz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_MINIMAL_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
_MINIMAL_TEX = _tar_gz_bytes({"main.tex": b"\\documentclass{article}\\begin{document}Hello\\end{document}"})
_MINIMAL_HTML = b'<html><body><div class="ltx_page_content"><p>Hello world</p></div></body></html>'


def test_fetch_pdf_latex_html_canonicalize_arxiv_datacite_doi_and_share_cache(tmp_path):
    store = Store(tmp_path / "store")
    session = _ArxivOnlySession(
        {
            "arxiv.org/pdf/1706.03762.pdf": _MINIMAL_PDF,
            "arxiv.org/e-print/1706.03762": _MINIMAL_TEX,
            "arxiv.org/html/1706.03762": _MINIMAL_HTML,
        }
    )

    doi_id = parse_id("10.48550/arXiv.1706.03762")
    arxiv_id = parse_id("1706.03762")

    pdf_rep = fetch_pdf(doi_id, store=store, session=session, allow_title_check=False)
    assert pdf_rep.ok
    assert any("arxiv.org/pdf/1706.03762.pdf" in u for u in session.calls)

    tex_rep = fetch_latex(doi_id, store=store, session=session)
    assert tex_rep.ok
    assert any("arxiv.org/e-print/1706.03762" in u for u in session.calls)

    html_rep = fetch_html(doi_id, store=store, session=session)
    assert html_rep.ok
    assert any("arxiv.org/html/1706.03762" in u for u in session.calls)

    # Bare arXiv id hits the exact same cache entries without network calls.
    calls_before = len(session.calls)
    assert fetch_pdf(arxiv_id, store=store, session=session, allow_title_check=False).cached
    assert fetch_latex(arxiv_id, store=store, session=session).ok
    assert fetch_html(arxiv_id, store=store, session=session).ok
    assert len(session.calls) == calls_before

    # Reverse direction: populating cache via bare arXiv id serves lowercase DataCite DOI from cache.
    store2 = Store(tmp_path / "store2")
    session2 = _ArxivOnlySession(
        {
            "arxiv.org/pdf/2303.17580.pdf": _MINIMAL_PDF,
            "arxiv.org/e-print/2303.17580": _MINIMAL_TEX,
            "arxiv.org/html/2303.17580": _MINIMAL_HTML,
        }
    )
    res_arxiv = ensure_all("2303.17580", store=store2, session=session2, allow_title_check=False)
    assert set(res_arxiv.artifacts) == {LATEX, HTML, PDF}
    calls_after_populate = len(session2.calls)

    res_doi = ensure_all(
        "doi:10.48550/arxiv.2303.17580",
        store=store2,
        session=session2,
        allow_title_check=False,
    )
    assert res_doi.identifier.kind == ARXIV
    assert res_doi.identifier.value == "2303.17580"
    assert set(res_doi.artifacts) == {LATEX, HTML, PDF}
    assert len(session2.calls) == calls_after_populate


def test_cli_fetch_tex_html_accept_arxiv_datacite_doi_from_store(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    store = Store.from_settings()
    arxiv_id = parse_id("1706.03762")

    store.bind(arxiv_id, PDF, store.put_bytes(_MINIMAL_PDF, kind=PDF), source="arxiv")
    store.bind(arxiv_id, LATEX, store.put_bytes(_MINIMAL_TEX, kind=LATEX), source="arxiv", files=["main.tex"])
    store.bind(arxiv_id, HTML, store.put_bytes(_MINIMAL_HTML, kind=HTML), source="arxiv")

    fetch_out = cmd_fetch(
        SimpleNamespace(identifier="10.48550/arxiv.1706.03762", tex=False, html=False, pdf=True, force=False)
    )
    assert fetch_out.exit_code == EXIT_OK
    assert fetch_out.payload["identifier"] == "arxiv:1706.03762"
    assert "pdf" in fetch_out.payload["artifacts"]

    tex_out = cmd_tex(SimpleNamespace(identifier="https://doi.org/10.48550/arXiv.1706.03762", files=True))
    assert tex_out.exit_code == EXIT_OK
    assert tex_out.payload["identifier"] == "arxiv:1706.03762"
    assert "main.tex" in tex_out.payload["files"]

    html_out = cmd_html(SimpleNamespace(identifier="doi:10.48550/arXiv.1706.03762", raw=True, offset=0, max_chars=5000))
    assert html_out.exit_code == EXIT_OK
    assert html_out.payload["identifier"] == "arxiv:1706.03762"
    assert "Hello world" in html_out.payload["text"]


class _FallbackSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.calls.append(url)
        if "arxiv.org/pdf/" in url:
            return _FakeResponse(503, b"service unavailable")
        if "unpaywall.org/v2/10.48550" in url:
            return _FakeResponse(
                200,
                json_data={"best_oa_location": {"url_for_pdf": "https://mirror.example.org/arxiv-copy.pdf"}},
            )
        if url == "https://mirror.example.org/arxiv-copy.pdf":
            resp = _FakeResponse(200, _MINIMAL_PDF)
            resp.url = url
            return resp
        return _FakeResponse(404, b"not found")


def test_arxiv_datacite_doi_falls_back_to_oa_resolvers_when_direct_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")

    from paperx.core.config import Settings
    from paperx.core.ratelimit import RateLimiterRegistry

    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    zero_registry = RateLimiterRegistry(settings)

    store = Store(tmp_path / "store")
    session = _FallbackSession()
    doi_id = parse_id("10.48550/arXiv.1706.03762")

    report = fetch_pdf(
        doi_id,
        store=store,
        session=session,
        allow_title_check=False,
        registry=zero_registry,
    )
    assert report.ok
    assert [a.origin for a in report.attempts] == ["arxiv", "unpaywall"]
    assert any("unpaywall.org/v2/10.48550" in u for u in session.calls)

    # Bound under canonical arxiv:<id>, so bare arXiv lookup hits the store cache.
    calls_before = len(session.calls)
    cached = fetch_pdf(parse_id("1706.03762"), store=store, session=session, allow_title_check=False)
    assert cached.cached
    assert len(session.calls) == calls_before

    # Also verify ensure_all (where _resolve_fetch_id already canonicalizes before fetch_pdf).
    store2 = Store(tmp_path / "store2")
    session2 = _FallbackSession()
    res = ensure_all(
        "doi:10.48550/arXiv.2303.17580",
        store=store2,
        session=session2,
        kinds=(PDF,),
        allow_title_check=False,
        registry=zero_registry,
    )
    assert PDF in res
    assert any("unpaywall.org/v2/10.48550" in u for u in session2.calls)
    assert fetch_pdf(parse_id("2303.17580"), store=store2, session=session2, allow_title_check=False).cached


def test_paper_doi_fallback_for_arxiv_identifier(tmp_path, monkeypatch):
    """After arXiv direct PDF fails, a valid paper.doi triggers Unpaywall across all fetch entrypoints."""
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
    monkeypatch.setenv("UNPAYWALL_EMAIL", "tester@example.org")

    from paperx.core.config import Settings
    from paperx.core.ratelimit import RateLimiterRegistry

    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    zero_registry = RateLimiterRegistry(settings)

    class _PaperDoiFallbackSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self.calls: list[str] = []

        def get(self, url: str, **kwargs: Any) -> _FakeResponse:
            self.calls.append(url)
            if "arxiv.org/pdf/" in url:
                return _FakeResponse(404, b"not found")
            if "api.unpaywall.org/v2/10.1234%2Fabc.def" in url:
                return _FakeResponse(
                    200,
                    json_data={"best_oa_location": {"url_for_pdf": "https://repo.example.org/paper.pdf"}},
                )
            if url == "https://repo.example.org/paper.pdf":
                resp = _FakeResponse(200, _MINIMAL_PDF)
                resp.url = url
                return resp
            return _FakeResponse(404, b"not found")

    paper = Paper(title="T", source="openalex", doi="10.1234/abc.def")

    # 1. fetch_report
    rep = fetch_report(
        "2401.00001",
        store=Store(tmp_path / "s_report"),
        session=(s1 := _PaperDoiFallbackSession()),
        paper=paper,
        allow_title_check=False,
        registry=zero_registry,
    )
    assert rep.ok
    assert [a.origin for a in rep.attempts] == ["arxiv", "unpaywall"]
    assert any("api.unpaywall.org/v2/10.1234%2Fabc.def" in u for u in s1.calls)

    # 2. ensure
    art = ensure(
        "2401.00001",
        "pdf",
        store=Store(tmp_path / "s_ensure"),
        session=(s2 := _PaperDoiFallbackSession()),
        paper=paper,
        allow_title_check=False,
        registry=zero_registry,
    )
    assert art is not None and art.read_bytes() == _MINIMAL_PDF
    assert any("api.unpaywall.org/v2/10.1234%2Fabc.def" in u for u in s2.calls)

    # 3. ensure_all
    res = ensure_all(
        "2401.00001",
        store=Store(tmp_path / "s_all"),
        session=(s3 := _PaperDoiFallbackSession()),
        paper=paper,
        kinds=(PDF,),
        allow_title_check=False,
        registry=zero_registry,
    )
    assert PDF in res
    assert any("api.unpaywall.org/v2/10.1234%2Fabc.def" in u for u in s3.calls)


def test_pinned_pdf_excludes_other_revisions_and_unversioned_fallback(tmp_path):
    store = Store(tmp_path)
    v1 = parse_id("1706.03762v1")
    v7 = parse_id("1706.03762v7")
    url = "https://arxiv.org/pdf/1706.03762v7.pdf"
    session = _ArxivOnlySession({url: _MINIMAL_PDF})
    paper = Paper(
        title="", source="openalex", doi="10.1234/abc",
        pdf_url="https://arxiv.org/pdf/1706.03762v1.pdf",
    )
    report = fetch_pdf(v7, store=store, session=session, paper=paper)
    assert report.ok and session.calls == [url]
    alias = parse_id("10.48550/arXiv.1706.03762v7")
    assert fetch_pdf(alias, store=store, session=session).cached
    assert not store.lookup(v1, PDF)
    assert not store.lookup(parse_id("1706.03762"), PDF)
    session = _ArxivOnlySession({})
    unavailable = fetch_pdf(v7, store=store, session=session, paper=paper, use_cache=False, deep=True)
    assert not unavailable.ok and session.calls == [url]
    assert unavailable.queried_resolvers == 0
