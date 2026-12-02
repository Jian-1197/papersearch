"""Stdlib-only behavioural check for the fetch layer.

Same shape as verify_core.py / verify_sources.py: no pytest, plain assertions,
and **no network** unless '--online' is passed.

The layers being checked here are exactly the ones where a mock is honest:
candidate ordering, validation, and the store handoff are all pure functions or
session-driven. The socket guard still runs, so a regression that adds an
unconditional request fails the suite instead of quietly hitting the internet.

Run it with:

    python scripts/verify_fetch.py
    python scripts/verify_fetch.py --online     # opt-in real downloads
"""

from __future__ import annotations

import gzip
import io
import socket
import sys
import tarfile
import tempfile
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

from paperx.core import PDF, HTML, LATEX, Paper, Store, parse_id  # noqa: E402
from paperx.core.ids import ARXIV, DOI, PMCID  # noqa: E402
from paperx.core.io import safe_extract_archive  # noqa: E402
from paperx.core.model import normalize_title_key  # noqa: E402
from paperx.fetch import (  # noqa: E402
    FetchFailed,
    NotAPdf,
    NotAvailable,
    TitleMismatch,
    candidates_for,
    download_to_tempfile,
    ensure,
    ensure_all,
    fetch_html,
    fetch_latex,
    fetch_pdf,
    looks_like_pdf,
    resolve_core,
    resolve_europepmc,
    resolve_openaire,
    resolve_unpaywall,
    resolver_chain,
    title_similarity,
    titles_match,
    verify_pdf_title,
)

ONLINE = "--online" in sys.argv

PASSED = 0
FAILED: list[str] = []
SOCKET_ATTEMPTS = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
    else:
        FAILED.append(f"{name}{': ' + detail if detail else ''}")


def eq(name: str, actual: Any, expected: Any) -> None:
    check(name, actual == expected, f"expected {expected!r}, got {actual!r}")


# ---------------------------------------------------------------- network guard

_real_connect = socket.socket.connect
_real_create_connection = socket.create_connection
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "", None}


def _is_loopback(address: Any) -> bool:
    if isinstance(address, (str, bytes)):
        return True
    if isinstance(address, tuple) and address:
        return address[0] in _LOOPBACK
    return False


def _blocked_connect(self_or_address, *args: Any, **kwargs: Any):
    global SOCKET_ATTEMPTS
    address = self_or_address if isinstance(self_or_address, tuple) else (args[0] if args else None)
    if _is_loopback(address):
        return _real_connect(self_or_address, *args, **kwargs)
    SOCKET_ATTEMPTS += 1
    raise AssertionError(f"verify_fetch must not touch the network (tried {address!r})")


def install_socket_guard() -> None:
    if ONLINE:
        return
    socket.socket.connect = _blocked_connect  # type: ignore[assignment]
    socket.create_connection = _blocked_connect  # type: ignore[assignment]


def remove_socket_guard() -> None:
    if ONLINE:
        return
    socket.socket.connect = _real_connect  # type: ignore[assignment]
    socket.create_connection = _real_create_connection  # type: ignore[assignment]


# ---------------------------------------------------------------- doubles

MINIMAL_PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj
trailer<</Root 1 0 R>>
%%EOF
"""

HTML_BODY = b'<html><body><div class="ltx_page_content">real article</div></body></html>'
ABSTRACT_PAGE = b"<html><body><blockquote>just the abstract</blockquote></body></html>"


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
        json_data: Any = None,
    ) -> None:
        self.status_code = status_code
        self._chunks = chunks if chunks is not None else [MINIMAL_PDF]
        self.headers = headers or {}
        self._json_data = json_data

    def iter_content(self, chunk_size: int = 1):
        for chunk in self._chunks:
            yield chunk

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no json")
        return self._json_data

    def __enter__(self):
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


class FakeSession:
    def __init__(self, *responses: FakeResponse, repeat_last: bool = False) -> None:
        self.headers: dict[str, str] = {}
        self.calls: list[dict[str, Any]] = []
        self._responses = list(responses)
        self._repeat_last = repeat_last

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        if not self._responses:
            raise requests.ConnectionError("no responses left")
        if len(self._responses) > 1 or not self._repeat_last:
            return self._responses.pop(0)
        return self._responses[0]


class FakeClock:
    """Advances only when something sleeps, so deadline tests are deterministic."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def temp_store() -> tuple[Store, tempfile.TemporaryDirectory]:
    directory = tempfile.TemporaryDirectory()
    return Store(Path(directory.name) / "store"), directory


# ---------------------------------------------------------------- pdf magic


def test_magic_bytes() -> None:
    check("plain pdf header", looks_like_pdf(b"%PDF-1.7\n..."))
    check("leading whitespace", looks_like_pdf(b"\n\n  %PDF-1.4"))
    check("utf-8 bom", looks_like_pdf(b"\xef\xbb\xbf%PDF-1.4"))
    check("html is not a pdf", not looks_like_pdf(b"<!DOCTYPE html><html>"))
    check("empty is not a pdf", not looks_like_pdf(b""))
    check("publisher login page rejected", not looks_like_pdf(b"<html><title>Sign in</title>"))


# ---------------------------------------------------------------- title match


def test_title_similarity() -> None:
    eq("identical titles", title_similarity("Attention Is All You Need", "Attention Is All You Need"), 1.0)
    eq("case and punctuation folded", title_similarity("Attention: Is It All?", "attention is it all"), 1.0)
    eq(
        "accents folded",
        title_similarity("Résumé of Things", "Resume of Things"),
        1.0,
    )
    check(
        "subtitle appended still matches",
        titles_match("Attention is all you need", "Attention is all you need: a reproduction"),
        str(title_similarity("Attention is all you need", "Attention is all you need: a reproduction")),
    )
    check(
        "unrelated titles do not match",
        not titles_match("Attention is all you need", "Protein folding with cryo-EM"),
    )
    eq("empty against anything", title_similarity("", "something"), 0.0)
    eq("normalisation strips punctuation", normalize_title_key("A/B: C-D!"), "a b c d")

    # Containment is deliberate: a repository title with an extra subtitle must
    # pass, which Jaccard would fail.
    check(
        "extra words do not sink the score",
        title_similarity("Deep learning", "Deep learning for genomics") >= 0.6,
        str(title_similarity("Deep learning", "Deep learning for genomics")),
    )

    # The containment divisor is the reference (left) title, and a one-token
    # reference cannot certify a match by containment at all. Both directions
    # used to divide by min(len), so 'Attention' scored a perfect 1.0 against
    # 'Attention Is All You Need' and a tangential short title verified a
    # wrong file.
    check(
        "one-token reference is not a perfect subset",
        title_similarity("Attention", "Attention Is All You Need") < 0.6,
        str(title_similarity("Attention", "Attention Is All You Need")),
    )
    check(
        "fragment of the reference is not a match",
        not titles_match("Attention Is All You Need", "Attention"),
        str(title_similarity("Attention Is All You Need", "Attention")),
    )
    check(
        "full reference inside a longer served title still matches",
        titles_match("Attention Is All You Need", "Attention Is All You Need: A Retrospective"),
        str(title_similarity("Attention Is All You Need", "Attention Is All You Need: A Retrospective")),
    )


# ---------------------------------------------------------------- candidates


def test_title_backfill_from_index() -> None:
    """A fetch without a Paper still gets the wrong-file guard when possible.

    'paperx fetch <arxiv-id>' passes no title, so the TitleMismatch check
    never fired on the main fetch path. The store index often already holds
    the title (bound by a latex/html fetch or a previous PDF bind); the fetch
    now consults it before giving up on verification.
    """
    from paperx.core.ids import parse_id
    from paperx.core.store import Store

    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp))
        ident = parse_id("2406.13155")

        class _FakeArtifact:
            digest = "a" * 64
            size = 10
            path = Path(tmp)

        # Bind a title under the latex index, then confirm fetch_pdf picks
        # it up as the expected title when no Paper was supplied.
        store.bind(ident, "latex", _FakeArtifact(), title="Some Known Title")  # type: ignore[arg-type]

        title = ""
        captured: dict[str, object] = {}

        import paperx.fetch.pdf as pdf_mod

        original_download = pdf_mod._download_one

        def fake_download(session, candidate, *, store, deadline, allow_title_check, title, sleep, **kwargs):
            captured["title"] = title
            raise pdf_mod.FetchFailed("simulated stop after capturing the title")

        pdf_mod._download_one = fake_download
        try:
            report = pdf_mod.fetch_pdf(
                ident,
                store=store,
                session=requests.Session(),  # never used: download is stubbed
            )
        finally:
            pdf_mod._download_one = original_download
        eq("fetch backfills the title from the index", captured.get("title"), "Some Known Title")
        check("backfilled fetch reports its failure", not report.ok)


def test_candidates() -> None:
    arxiv = parse_id("2406.13155v3")
    candidates = candidates_for(arxiv)
    eq("arxiv candidate count", len(candidates), 1)
    eq("arxiv uses the versioned id", candidates[0].url, "https://arxiv.org/pdf/2406.13155v3.pdf")
    eq("arxiv origin", candidates[0].origin, "arxiv")

    bare = candidates_for(parse_id("2406.13155"))
    eq("bare arxiv id has no version", bare[0].url, "https://arxiv.org/pdf/2406.13155.pdf")

    legacy = candidates_for(parse_id("hep-th/9901001"))
    eq("legacy id keeps its slash in the URL", legacy[0].url, "https://arxiv.org/pdf/hep-th/9901001.pdf")

    pmc = candidates_for(parse_id("PMC7654321"))
    origins = [c.origin for c in pmc]
    eq("pmcid yields europepmc then pmc", origins, ["europepmc", "pmc"])
    check("europepmc url carries the id", "PMC7654321" in pmc[0].url)

    eq("a bare doi yields no derivable urls", candidates_for(parse_id("10.1038/nature12373")), [])

    # The chain must be deterministic and duplicate-free.
    again = [c.url for c in candidates_for(parse_id("PMC1234567"))]
    eq("no duplicate candidates", len(again), len(set(again)))


# ---------------------------------------------------------------- downloader


def test_downloader() -> None:
    store, tmp = temp_store()
    try:
        session = FakeSession(FakeResponse(200, [MINIMAL_PDF]))
        result = download_to_tempfile(session, "https://example.org/a.pdf", dest_dir=tmp.name)
        check("downloader wrote a file", result.path.is_file())
        eq("downloader size", result.size, len(MINIMAL_PDF))
        eq("downloader status", result.status, 200)
        result.path.unlink()

        # -- the deadline must be enforced per chunk, not per socket read.
        # The fake advances its own clock per chunk so the transfer is "slow in
        # wall-clock terms" without the test actually waiting.
        deadline_clock = FakeClock()

        class Dribble(FakeResponse):
            def iter_content(self, chunk_size: int = 1):
                for _ in range(100_000):
                    deadline_clock.now += 1.0  # one fake second per chunk
                    yield b"x" * 16

        clock = deadline_clock
        session = FakeSession(Dribble(200, []))
        try:
            download_to_tempfile(
                session,
                "https://example.org/slow.pdf",
                dest_dir=tmp.name,
                deadline=5.0,
                expect_pdf=False,
                max_bytes=10_000_000,
                clock=clock.time,
                sleep=clock.sleep,
            )
        except FetchFailed as exc:
            check("a dribbling server hits the deadline", "deadline" in str(exc).lower(), str(exc))
        else:
            check("a dribbling server hits the deadline", False, "no exception")

        # -- max_bytes
        session = FakeSession(FakeResponse(200, [b"%PDF-1.4", b"x" * 5000]))
        try:
            download_to_tempfile(session, "https://example.org/big.pdf", dest_dir=tmp.name, max_bytes=1000)
        except FetchFailed as exc:
            check("oversized body is rejected", "limit" in str(exc).lower(), str(exc))
        else:
            check("oversized body is rejected", False, "no exception")

        # -- html served with HTTP 200 is the classic trap
        session = FakeSession(FakeResponse(200, [b"<html>login</html>"]))
        try:
            download_to_tempfile(session, "https://example.org/x.pdf", dest_dir=tmp.name)
        except NotAPdf as exc:
            check("an html body is not accepted as a pdf", True)
            check("the wrong-content message mentions the type", "unknown content" in str(exc) or "text/html" in str(exc), str(exc))
        else:
            check("an html body is not accepted as a pdf", False, "no exception")

        # -- final statuses are not retried
        session = FakeSession(FakeResponse(404, []))
        try:
            download_to_tempfile(session, "https://example.org/missing.pdf", dest_dir=tmp.name)
        except NotAvailable as exc:
            eq("404 is reported", exc.status, 404)
        else:
            check("404 is reported", False)
        eq("404 is not retried", len(session.calls), 1)

        # -- retryable statuses are retried, then surfaced
        session = FakeSession(FakeResponse(503, []), repeat_last=True)
        clock = FakeClock()
        try:
            download_to_tempfile(
                session, "https://example.org/x.pdf", dest_dir=tmp.name,
                clock=clock.time, sleep=clock.sleep, attempts=3,
            )
        except FetchFailed as exc:
            eq("exhausted retries report 503", exc.status, 503)
        else:
            check("exhausted retries report 503", False)
        eq("retryable status is attempted three times", len(session.calls), 3)

        # -- a 503 followed by success is invisible to the caller
        session = FakeSession(FakeResponse(503, []), FakeResponse(200, [MINIMAL_PDF]))
        clock = FakeClock()
        result = download_to_tempfile(
            session, "https://example.org/x.pdf", dest_dir=tmp.name,
            clock=clock.time, sleep=clock.sleep,
        )
        eq("one transient failure is absorbed", result.status, 200)
        result.path.unlink()

        # -- a 403 is final: paywalls must not be hammered
        session = FakeSession(FakeResponse(403, []))
        try:
            download_to_tempfile(session, "https://example.org/paid.pdf", dest_dir=tmp.name)
        except FetchFailed as exc:
            check("403 mentions the paywall", "paywall" in str(exc).lower() or "denied" in str(exc).lower(), str(exc))
        eq("403 is not retried", len(session.calls), 1)

        # -- empty body
        session = FakeSession(FakeResponse(200, [b""]))
        try:
            download_to_tempfile(session, "https://example.org/empty.pdf", dest_dir=tmp.name)
        except FetchFailed as exc:
            check("an empty body fails", "empty" in str(exc).lower(), str(exc))

        # -- no staging files survive a failure
        leftovers = [p.name for p in Path(tmp.name).glob(".fetch-*")]
        eq("no staging files left behind", leftovers, [])
    finally:
        tmp.cleanup()


# ---------------------------------------------------------------- pdf fetch


def test_fetch_pdf() -> None:
    store, tmp = temp_store()
    try:
        paper = Paper(title="A Test Paper", source="arxiv", pdf_url="https://example.org/a.pdf")
        session = FakeSession(FakeResponse(200, [MINIMAL_PDF]))
        report = fetch_pdf(
            parse_id("2406.13155"), store=store, session=session, paper=paper,
            allow_title_check=False,
        )
        check("pdf fetch succeeds", report.ok)
        eq("pdf fetch made one candidate", len(report.attempts), 1)
        eq("pdf stored kind", report.artifact.kind, PDF)
        check("artifact digest is a sha256", len(report.artifact.digest) == 64)

        # -- second call is served from the index, no network
        session2 = FakeSession()
        again = fetch_pdf(parse_id("2406.13155"), store=store, session=session2, paper=paper)
        check("a second fetch is a cache hit", again.cached)
        eq("a cache hit does not call the network", len(session2.calls), 0)
        eq("the cache hit returns the same digest", again.artifact.digest, report.artifact.digest)

        # -- use_cache=False forces a refetch
        session3 = FakeSession(FakeResponse(200, [MINIMAL_PDF]))
        forced = fetch_pdf(
            parse_id("2406.13155"), store=store, session=session3, paper=paper,
            use_cache=False, allow_title_check=False,
        )
        eq("use_cache=False refetches", len(session3.calls), 1)
        eq("refetching identical bytes yields the same digest", forced.artifact.digest, report.artifact.digest)

        # -- a wrong file is rejected and the next candidate is tried
        store2, tmp2 = temp_store()
        try:
            paper2 = Paper(title="Right Paper", source="arxiv", pdf_url="https://example.org/wrong.pdf")
            session = FakeSession(
                FakeResponse(200, [b"<html>not a pdf</html>"]),
                FakeResponse(200, [MINIMAL_PDF]),
            )
            report = fetch_pdf(
                parse_id("2406.00001"), store=store2, session=session, paper=paper2,
                allow_title_check=False,
            )
            check("a rejected candidate falls through to the next", report.ok)
            eq("both candidates were recorded", len(report.attempts), 2)
            check("the first attempt is marked failed", not report.attempts[0].ok)
            check("the failure reason is recorded", bool(report.attempts[0].reason))
        finally:
            tmp2.cleanup()

        # -- nothing available: a report, not an exception
        store3, tmp3 = temp_store()
        try:
            session = FakeSession(FakeResponse(404, []))
            empty = fetch_pdf(parse_id("2406.00002"), store=store3, session=session)
            check("a paper with no copy is not an exception", not empty.ok)
            check("the report explains itself", bool(empty.reason))
        finally:
            tmp3.cleanup()
    finally:
        tmp.cleanup()


# ---------------------------------------------------------------- latex


def make_targz(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def test_latex() -> None:
    archive = make_targz({"main.tex": b"\\documentclass{article}", "refs.bib": b"@x{}"})

    store, tmp = temp_store()
    try:
        session = FakeSession(FakeResponse(200, [archive]))
        report = fetch_latex(parse_id("2406.13155"), store=store, session=session)
        check("latex fetch succeeds", report.ok)
        eq("latex members are listed", sorted(report.files), ["main.tex", "refs.bib"])
        eq("latex stored kind", report.artifact.kind, LATEX)

        cached = fetch_latex(parse_id("2406.13155"), store=store, session=FakeSession())
        check("latex cache hit", cached.ok)
        eq("latex cache keeps the member list", sorted(cached.files), ["main.tex", "refs.bib"])

        # -- source only exists for arXiv
        eq("latex for a doi is empty", fetch_latex(parse_id("10.1/x"), store=store, session=FakeSession()).ok, False)
    finally:
        tmp.cleanup()

    # -- single-file gzip submission
    store2, tmp2 = temp_store()
    try:
        session = FakeSession(FakeResponse(200, [gzip.compress(b"\\documentclass{article}")]))
        report = fetch_latex(parse_id("2406.99999"), store=store2, session=session)
        check("a gzipped single tex file is accepted", report.ok)
    finally:
        tmp2.cleanup()

    # -- path traversal in archive members must be refused
    evil = make_targz({"../../../etc/passwd": b"root", "ok.tex": b"fine"})
    store3, tmp3 = temp_store()
    try:
        session = FakeSession(FakeResponse(200, [evil]))
        report = fetch_latex(parse_id("2406.88888"), store=store3, session=session)
        check("traversal members are skipped", "../../../etc/passwd" not in report.files, str(report.files))
        check("safe members survive", "ok.tex" in report.files)

        out = Path(tmp3.name) / "extracted"
        written = safe_extract_archive(report.artifact.path, out)
        names = sorted(written)
        eq("extraction writes only safe members", names, ["ok.tex"])
        check("nothing escaped the destination", not (Path(tmp3.name) / ".." / ".." / "etc").exists())
    finally:
        tmp3.cleanup()


# ---------------------------------------------------------------- html


def test_html() -> None:
    store, tmp = temp_store()
    try:
        session = FakeSession(FakeResponse(200, [HTML_BODY]))
        report = fetch_html(parse_id("2406.13155"), store=store, session=session)
        check("html fetch succeeds", report.ok)
        eq("html stored kind", report.artifact.kind, HTML)

        cached = fetch_html(parse_id("2406.13155"), store=store, session=FakeSession())
        check("html cache hit", cached.ok)

        # -- the trap: arXiv answers 200 with the abstract page when no HTML exists
        store2, tmp2 = temp_store()
        try:
            session = FakeSession(FakeResponse(200, [ABSTRACT_PAGE]))
            report = fetch_html(parse_id("2406.77777"), store=store2, session=session)
            check("the abstract page is not mistaken for an article", not report.ok)
            check("the reason is explained", "abstract" in report.note.lower(), report.note)
        finally:
            tmp2.cleanup()

        # -- non-arXiv identifiers are refused up front
        report = fetch_html(parse_id("10.1/x"), store=store, session=FakeSession())
        check("html refuses non-arxiv ids", not report.ok)
    finally:
        tmp.cleanup()


# ---------------------------------------------------------------- resolvers


def test_resolvers() -> None:
    doi = parse_id("10.1038/nature12373")

    eq("unpaywall needs an email", resolve_unpaywall(FakeSession(), doi), [])

    payload = {
        "best_oa_location": {"url_for_pdf": "https://example.org/best.pdf"},
        "oa_locations": [{"url_for_pdf": "https://example.org/other.pdf"}, {"url_for_pdf": ""}],
    }
    session = FakeSession(FakeResponse(200, json_data=payload))
    found = resolve_unpaywall(session, doi, email="a@b.c")
    eq("unpaywall returns both locations", [c.url for c in found], ["https://example.org/best.pdf", "https://example.org/other.pdf"])
    eq("unpaywall passes the email", session.calls[0]["params"]["email"], "a@b.c")
    eq("unpaywall origin", found[0].origin, "unpaywall")

    # -- non-DOI identifiers short-circuit before any request
    session = FakeSession()
    eq("unpaywall ignores an arxiv id", resolve_unpaywall(session, parse_id("2406.13155"), email="a@b.c"), [])
    eq("no request was made", len(session.calls), 0)

    blob = {"response": {"results": {"result": [{"metadata": {"url": "https://repo/x.pdf"}}]}}}
    session = FakeSession(FakeResponse(200, json_data=blob))
    found = resolve_openaire(session, doi)
    eq("openaire digs urls out of nested json", [c.url for c in found], ["https://repo/x.pdf"])

    # -- a resolver that errors must not break the caller
    class Boom(FakeSession):
        def get(self, url: str, **kwargs: Any):
            raise requests.ConnectionError("down")

    eq("a dead resolver yields nothing", resolve_openaire(Boom(), doi), [])

    # -- resolve_core and resolve_europepmc
    eq("default resolver chain order", resolver_chain(), ("unpaywall",))
    eq("deep resolver chain order", resolver_chain(deep=True), ("unpaywall", "core", "europepmc", "openaire"))
    core_blob = {
        "results": [
            {
                "doi": "10.1038/nature12373",
                "downloadUrl": "https://core.ac.uk/download/123.pdf",
                "sourceFulltextUrls": ["https://repo.example.org/alt.pdf"],
            }
        ]
    }
    session = FakeSession(FakeResponse(200, json_data=core_blob))
    found_core = resolve_core(session, doi, api_key="secret-key")
    eq("core extracts downloadUrl and sourceFulltextUrls", [c.url for c in found_core], ["https://core.ac.uk/download/123.pdf", "https://repo.example.org/alt.pdf"])
    eq("core sends Bearer header", session.calls[0]["headers"]["Authorization"], "Bearer secret-key")

    epmc_blob = {
        "resultList": {
            "result": [
                {
                    "doi": "10.1038/nature12373",
                    "pmcid": "PMC1817752",
                    "fullTextUrlList": {
                        "fullTextUrl": [
                            {"documentStyle": "html", "url": "https://europepmc.org/article/1"},
                            {"documentStyle": "pdf", "url": "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1817752&blobtype=pdf"},
                        ]
                    },
                }
            ]
        }
    }
    session = FakeSession(FakeResponse(200, json_data=epmc_blob))
    found_epmc = resolve_europepmc(session, doi)
    eq(
        "europepmc extracts pdf fulltext and pmcid render",
        [c.url for c in found_epmc],
        [
            "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1817752&blobtype=pdf",
            "https://europepmc.org/articles/PMC1817752?pdf=render",
        ],
    )

    # -- a DOI with no derivable URL is routed through the lazy 4-stage resolvers.
    # Unpaywall, CORE, and Europe PMC yield nothing here; OpenAIRE then
    # supplies the link. The email must be configured or Unpaywall is skipped
    # entirely, which is itself part of the contract.
    store, tmp = temp_store()
    try:
        import os as _os

        previous_email = _os.environ.get("UNPAYWALL_EMAIL")
        _os.environ["UNPAYWALL_EMAIL"] = "tester@example.org"
        try:
            session = FakeSession(
                FakeResponse(200, json_data={}),  # unpaywall: nothing
                FakeResponse(200, json_data={}),  # core: nothing
                FakeResponse(200, json_data={}),  # europepmc: nothing
                FakeResponse(200, json_data=blob),  # openaire: found
                FakeResponse(200, [MINIMAL_PDF]),
            )
            report = fetch_pdf(doi, store=store, session=session, allow_title_check=False, deep=True)
            check("a doi is resolved through the oa chain", report.ok, report.reason)
            eq("the resolved candidate is attributed", report.attempts[0].origin, "openaire")
            eq("all four resolvers were consulted", len([c for c in session.calls if "pdf" not in c["url"]]), 4)
        finally:
            if previous_email is None:
                _os.environ.pop("UNPAYWALL_EMAIL", None)
            else:
                _os.environ["UNPAYWALL_EMAIL"] = previous_email
    finally:
        tmp.cleanup()

    # -- lazy short-circuit: if unpaywall succeeds, later resolvers are not called
    store_lazy, tmp_lazy = temp_store()
    try:
        import os as _os

        previous_email_lazy = _os.environ.get("UNPAYWALL_EMAIL")
        _os.environ["UNPAYWALL_EMAIL"] = "tester@example.org"
        try:
            session_lazy = FakeSession(
                FakeResponse(200, json_data={"best_oa_location": {"url_for_pdf": "https://repo/found.pdf"}}),
                FakeResponse(200, [MINIMAL_PDF]),
            )
            report_lazy = fetch_pdf(doi, store=store_lazy, session=session_lazy, allow_title_check=False)
            check("lazy resolver succeeds on first hit", report_lazy.ok, report_lazy.reason)
            eq("lazy resolver stops after unpaywall", len(session_lazy.calls), 2)
        finally:
            if previous_email_lazy is None:
                _os.environ.pop("UNPAYWALL_EMAIL", None)
            else:
                _os.environ["UNPAYWALL_EMAIL"] = previous_email_lazy
    finally:
        tmp_lazy.cleanup()

    # -- without a contact email, Unpaywall is skipped rather than failing.
    # PAPERX_HOME is redirected to an empty directory because get_env also
    # consults the user config file: a developer machine with an address
    # configured would otherwise silently change what this asserts.
    import os as _os

    previous_home = _os.environ.get("PAPERX_HOME")
    previous_email = _os.environ.pop("UNPAYWALL_EMAIL", None)
    empty_home = tempfile.TemporaryDirectory()
    _os.environ["PAPERX_HOME"] = empty_home.name
    store_noemail, tmp_noemail = temp_store()
    try:
        session = FakeSession(FakeResponse(200, json_data={}), repeat_last=True)
        report = fetch_pdf(doi, store=store_noemail, session=session, allow_title_check=False, deep=True)
        check("a doi with no resolver configured reports nothing", not report.ok)
        check(
            "openaire was still tried",
            any("openaire" in c["url"] for c in session.calls),
            str([c["url"][:40] for c in session.calls]),
        )
        check(
            "core and europepmc were still tried",
            any("core.ac.uk" in c["url"] for c in session.calls)
            and any("ebi.ac.uk" in c["url"] for c in session.calls),
            str([c["url"][:40] for c in session.calls]),
        )
        check(
            "unpaywall was skipped",
            not any("unpaywall" in c["url"] for c in session.calls),
            str([c["url"][:40] for c in session.calls]),
        )
        check(
            "the skip is explained",
            any("contact address" in note for note in report.notes),
            str(report.notes),
        )
    finally:
        tmp_noemail.cleanup()
        empty_home.cleanup()
        if previous_home is None:
            _os.environ.pop("PAPERX_HOME", None)
        else:
            _os.environ["PAPERX_HOME"] = previous_home
        if previous_email is not None:
            _os.environ["UNPAYWALL_EMAIL"] = previous_email

    # -- an arXiv id must never pay for a resolver round trip
    store2, tmp2 = temp_store()
    try:
        class NoLookup(FakeSession):
            def get(self, url: str, **kwargs: Any):
                if any(host in url for host in ("unpaywall", "openaire", "core.ac.uk", "ebi.ac.uk")):
                    raise AssertionError("resolver must not be consulted for an arXiv id")
                return super().get(url, **kwargs)

        session = NoLookup(FakeResponse(200, [MINIMAL_PDF]))
        report = fetch_pdf(parse_id("2406.13159"), store=store2, session=session, allow_title_check=False)
        check("an arxiv id skips the resolvers", report.ok)
        eq("only the arxiv url was requested", session.calls[0]["url"][:22], "https://arxiv.org/pdf/")
    finally:
        tmp2.cleanup()


# ---------------------------------------------------------------- ensure


def test_ensure() -> None:
    store, tmp = temp_store()
    try:
        paper = Paper(title="A Test Paper", source="arxiv", pdf_url="https://example.org/a.pdf")
        session = FakeSession(FakeResponse(200, [MINIMAL_PDF]))
        artifact = ensure(
            "2406.13155", PDF, store=store, session=session, paper=paper, allow_title_check=False
        )
        check("ensure returns an artifact", artifact is not None)
        eq("ensure honours the kind", artifact.kind, PDF)

        eq("ensure returns None for a missing copy",
           ensure("2406.55555", PDF, store=store, session=FakeSession(FakeResponse(404, []))), None)

        try:
            ensure("2406.13155", "nonsense", store=store, session=FakeSession())
        except ValueError as exc:
            check("ensure rejects an unknown kind", "nonsense" in str(exc))
        else:
            check("ensure rejects an unknown kind", False, "no exception")

        # -- ensure_all collects what it can and never raises for a miss
        store2, tmp2 = temp_store()
        try:
            session = FakeSession(
                FakeResponse(200, [gzip.compress(b"\\documentclass{article}")]),  # latex
                FakeResponse(200, [ABSTRACT_PAGE]),                            # html miss
                FakeResponse(200, [MINIMAL_PDF]),                              # pdf
            )
            result = ensure_all(
                "2406.13156", store=store2, session=session,
                paper=Paper(title="T", source="arxiv"), allow_title_check=False,
            )
            check("ensure_all collected latex", LATEX in result)
            check("ensure_all collected pdf", PDF in result)
            check("ensure_all recorded the html miss", "html" in result.notes)
            eq("best prefers latex", result.best.kind, LATEX)
            eq("kinds are readable", set(result.kinds), {LATEX, PDF})
        finally:
            tmp2.cleanup()
    finally:
        tmp.cleanup()


# ---------------------------------------------------------------- config


def test_user_config() -> None:
    """The contact address gates the DOI fallback, so it must be discoverable."""
    import os

    from paperx.core.env import get_env
    from paperx.core.userconfig import (
        KNOWN_KEYS,
        config_path,
        load,
        lookup,
        save,
        set_value,
        unset_value,
    )

    previous_home = os.environ.get("PAPERX_HOME")
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["PAPERX_HOME"] = tmp
        try:
            eq("a fresh home has no config", load(), {})
            eq("an absent file looks up empty", lookup("UNPAYWALL_EMAIL"), "")

            path = set_value("email", "someone@example.org")
            check("set_value writes a file", Path(path).is_file())
            eq("the value round-trips", load()["email"], "someone@example.org")
            eq("lookup maps email onto the env name", lookup("UNPAYWALL_EMAIL"), "someone@example.org")
            eq("get_env falls back to the file", get_env("UNPAYWALL_EMAIL"), "someone@example.org")

            # A real environment variable must win, so a one-off override works.
            os.environ["UNPAYWALL_EMAIL"] = "override@example.org"
            try:
                eq("the environment overrides the file", get_env("UNPAYWALL_EMAIL"), "override@example.org")
            finally:
                del os.environ["UNPAYWALL_EMAIL"]

            # Unknown keys are refused rather than silently stored.
            try:
                set_value("nonsense", "x")
            except KeyError as exc:
                check("unknown config keys are rejected", "nonsense" in str(exc), str(exc))
            else:
                check("unknown config keys are rejected", False, "no exception")

            check("unset removes the key", unset_value("email"))
            eq("the file is empty again", load(), {})
            check("unsetting twice reports a miss", not unset_value("email"))

            # A corrupt file is ignored, not fatal.
            config_path().write_text("{not json", encoding="utf-8")
            eq("a corrupt config reads as empty", load(), {})
        finally:
            if previous_home is None:
                os.environ.pop("PAPERX_HOME", None)
            else:
                os.environ["PAPERX_HOME"] = previous_home

    check("email is a known key", "email" in KNOWN_KEYS)


def test_missing_email_is_explained() -> None:
    """A DOI with no candidates must say *why*, not just 'not found'.

    The failure mode this guards against: Unpaywall is silently skipped when no
    contact address is configured, so a fixable configuration gap looked
    exactly like a paywalled paper.
    """
    import os

    from paperx.fetch.pdf import fetch_pdf

    previous_home = os.environ.get("PAPERX_HOME")
    saved_env = {
        var: os.environ.pop(var, None)
        for var in ("PAPERX_UNPAYWALL_EMAIL", "UNPAYWALL_EMAIL", "PAPERX_EMAIL", "EMAIL")
    }
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["PAPERX_HOME"] = tmp  # empty config: no email anywhere
        try:
            store, store_tmp = temp_store()
            try:
                # CORE, Europe PMC, OpenAIRE answer with nothing; Unpaywall skipped.
                session = FakeSession(FakeResponse(200, json_data={}), repeat_last=True)
                report = fetch_pdf(
                    parse_id("10.1234/does-not-exist"), store=store, session=session,
                    allow_title_check=False,
                )
                check("nothing was found", not report.ok)
                check("no candidate was attempted", not report.attempts)
                check(
                    "the report explains the missing contact address",
                    any("contact address" in note for note in report.notes),
                    str(report.notes),
                )
                check(
                    "the explanation names the fix",
                    any("paperx config set email" in note for note in report.notes),
                    str(report.notes),
                )
                check(
                    "reason carries the explanation",
                    "contact address" in report.reason,
                    report.reason,
                )
            finally:
                store_tmp.cleanup()

            # With an address configured the note changes: we did ask.
            from paperx.core.userconfig import set_value

            set_value("email", "someone@example.org")
            store, store_tmp = temp_store()
            try:
                session = FakeSession(
                    FakeResponse(200, json_data={}),
                    repeat_last=True,
                )
                report = fetch_pdf(
                    parse_id("10.1234/does-not-exist"), store=store, session=session,
                    allow_title_check=False,
                )
                check(
                    "with an address the resolvers are reported as queried",
                    any("was queried" in note or "were queried" in note for note in report.notes),
                    str(report.notes),
                )
            finally:
                store_tmp.cleanup()
        finally:
            if previous_home is None:
                os.environ.pop("PAPERX_HOME", None)
            else:
                os.environ["PAPERX_HOME"] = previous_home
            for var, val in saved_env.items():
                if val is not None:
                    os.environ[var] = val


# ---------------------------------------------------------------- layering


def test_layering() -> None:
    import paperx.fetch as fetch_module

    source = Path(fetch_module.__file__).read_text(encoding="utf-8")
    check("fetch does not import sources", "from ..sources" not in source)
    check("fetch does not import parse", "from ..parse" not in source)

    # Nothing in the layer may reach for a connector's removed download_pdf.
    for module in ("pdf", "tex", "html", "fallback", "download", "verify", "errors"):
        text = (Path(fetch_module.__file__).parent / f"{module}.py").read_text(encoding="utf-8")
        check(f"{module} does not call download_pdf", ".download_pdf(" not in text)
        check(f"{module} does not call read_paper", ".read_paper(" not in text)


# ---------------------------------------------------------------- online


def test_online() -> None:
    if not ONLINE:
        print("  (offline mode: real download checks skipped, pass --online to run them)")
        return

    store, tmp = temp_store()
    try:
        report = fetch_pdf(parse_id("1706.03762"), store=store)  # Attention Is All You Need
        check("online: arxiv pdf fetched", report.ok)
        if report.ok:
            check("online: artifact is a real pdf", looks_like_pdf(report.artifact.read_bytes()[:64]))

        latex = fetch_latex(parse_id("1706.03762"), store=store)
        check("online: arxiv latex fetched", latex.ok)
        check("online: latex has tex members", any(f.endswith(".tex") for f in latex.files))
    finally:
        tmp.cleanup()


# ---------------------------------------------------------------- main

SECTIONS = [
    ("magic bytes", test_magic_bytes),
    ("title similarity", test_title_similarity),
    ("title backfill", test_title_backfill_from_index),
    ("candidate chain", test_candidates),
    ("downloader", test_downloader),
    ("pdf fetch", test_fetch_pdf),
    ("latex", test_latex),
    ("html", test_html),
    ("resolvers", test_resolvers),
    ("ensure", test_ensure),
    ("user config", test_user_config),
    ("missing email", test_missing_email_is_explained),
    ("layering", test_layering),
    ("online", test_online),
]


def main() -> int:
    print("=" * 60)
    print("paperx fetch verification")
    print("=" * 60)
    install_socket_guard()
    try:
        for label, test in SECTIONS:
            print(f"  [{label}]")
            try:
                test()
            except Exception:
                FAILED.append(f"{label} raised:\n{traceback.format_exc()}")
    finally:
        remove_socket_guard()

    if not ONLINE:
        eq("no network access attempted", SOCKET_ATTEMPTS, 0)

    print("-" * 60)
    if FAILED:
        for failure in FAILED:
            print(f"FAIL  {failure}")
        print("-" * 60)
        print(f"FAILED  {len(FAILED)} (passed {PASSED})")
        return 1
    print(f"PASSED  {PASSED} of {PASSED}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
