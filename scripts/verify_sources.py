"""Stdlib-only behavioural check for the search layer.

Same contract as scripts/verify_core.py: no pytest, plain asserts reported by a
tiny harness. It differs in one way -- 'paperx.sources' itself imports requests,
feedparser and bs4, so this script needs the 'search' extra installed (it still
needs nothing but the standard library of its own).

The important property is that this suite is **offline**. Every connector is
built with an injected fake session and a spy rate limiter, and a socket guard
turns any real connection attempt into a test failure. That way "it passed"
cannot quietly mean "it happened to reach the network".

Run it with:

    python scripts/verify_sources.py

Add '--online' to let a handful of real queries through (opt-in, slow, and the
only mode where source availability is actually exercised).
"""

from __future__ import annotations

import asyncio
import socket
import sys
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Hermetic environment: the suite must not depend on machine state. A user
# config file (~/.paperx/config.json) or a leftover CORE_API_KEY in the shell
# leaks into connector construction and flips branches like CORE's 429 message
# ("anonymous tier" vs "despite an API key"), which made the same script pass
# on one machine and fail on another. Redirect the home to a scratch directory
# and drop every credential the layers know about, before anything is imported.
import os as _os
import tempfile as _tempfile

_SCRATCH_HOME = _tempfile.mkdtemp(prefix="paperx-verify-sources-")
_os.environ["PAPERX_HOME"] = _SCRATCH_HOME

# Remove the scratch home when the process ends, however it ends. Leaving it
# behind littered the working directory with one directory per run, which is
# how a verify script turns into a source of clutter.
import atexit as _atexit
import shutil as _shutil


def _cleanup_scratch_home() -> None:
    _shutil.rmtree(_SCRATCH_HOME, ignore_errors=True)


_atexit.register(_cleanup_scratch_home)
for _var in (
    "PAPERX_CORE_API_KEY", "CORE_API_KEY",
    "PAPERX_OPENALEX_API_KEY", "OPENALEX_API_KEY",
    "PAPERX_OPENALEX_EMAIL", "OPENALEX_EMAIL",
    "PAPERX_CROSSREF_EMAIL", "CROSSREF_EMAIL",
    "PAPERX_ZENODO_ACCESS_TOKEN", "ZENODO_ACCESS_TOKEN",
    "PAPERX_UNPAYWALL_EMAIL", "UNPAYWALL_EMAIL",
    "PAPERX_EMAIL", "EMAIL",
):
    _os.environ.pop(_var, None)

import requests  # noqa: E402  (needed once paperx.sources is imported)

from paperx.core import DEFAULT_SOURCES, Paper, RateLimiterRegistry, dedupe  # noqa: E402
from paperx.core.ratelimit import DEFAULT_INTERVAL, host_of  # noqa: E402
from paperx.sources import (  # noqa: E402
    SOURCES,
    SearchResult,
    Source,
    available,
    build,
    default_registry,
    search_all,
    search_all_sync,
)
from paperx.sources.acm import ACMSearcher  # noqa: E402
from paperx.sources.arxiv import ArxivSearcher  # noqa: E402
from paperx.sources.core import CORESearcher  # noqa: E402
from paperx.sources.crossref import CrossRefSearcher  # noqa: E402
from paperx.sources.europepmc import EuropePMCSearcher  # noqa: E402
from paperx.sources.openalex import OpenAlexSearcher  # noqa: E402
from paperx.sources.openreview import OpenReviewError, OpenReviewSearcher  # noqa: E402
from paperx.sources.zenodo import ZenodoSearcher  # noqa: E402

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

#: asyncio's ProactorEventLoop builds a self-pipe with socket.socketpair(), which
#: on Windows is implemented as a real connect to a loopback listener. The guard
#: therefore has to allow loopback and block everything else, or it would fail on
#: its own harness rather than on a connector.
_LOOPBACK = {"127.0.0.1", "::1", "localhost", "", None}


def _is_loopback(address: Any) -> bool:
    if isinstance(address, (str, bytes)):
        return True  # AF_UNIX path, never the network
    if isinstance(address, tuple) and address:
        return address[0] in _LOOPBACK
    return False


def _blocked_connect(self_or_address, *args: Any, **kwargs: Any):
    global SOCKET_ATTEMPTS
    address = self_or_address if isinstance(self_or_address, tuple) else (args[0] if args else None)
    if _is_loopback(address):
        return _real_connect(self_or_address, *args, **kwargs)
    SOCKET_ATTEMPTS += 1
    raise AssertionError(f"verify_sources must not touch the network (tried {address!r})")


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


class FakeResponse:
    """The slice of requests.Response the connectors actually touch."""

    def __init__(
        self,
        status_code: int = 200,
        content: bytes | str = b"",
        json_data: Any = None,
        text: str | None = None,
        url: str = "https://example.invalid/",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = dict(headers or {})
        self.content = content.encode("utf-8") if isinstance(content, str) else content
        self._json_data = json_data
        self.text = text if text is not None else self.content.decode("utf-8", "replace")
        self.url = url

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no JSON body in this fake response")
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)

    def close(self) -> None:
        """The relations helper always closes; real responses support it."""
        return None


class FakeSession:
    """A requests.Session stand-in that replays canned responses in order."""

    def __init__(self, *responses: FakeResponse, repeat_last: bool = False) -> None:
        self.headers: dict[str, str] = {}
        self.auth: Any = None
        self.calls: list[dict[str, Any]] = []
        self.header_snapshots: list[dict[str, str]] = []
        self._responses = list(responses)
        self._repeat_last = repeat_last

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, "params": params, "timeout": timeout, **kwargs})
        self.header_snapshots.append(dict(self.headers))
        if not self._responses:
            raise requests.ConnectionError("fake session has no response left")
        if len(self._responses) > 1 or not self._repeat_last:
            return self._responses.pop(0)
        return self._responses[0]

    @property
    def call_count(self) -> int:
        return len(self.calls)


class SpyLimiter:
    """Records how often a connector asked the host gate for a slot."""

    def __init__(self, host: str, interval: float = 0.0) -> None:
        self.host = host
        self.interval = interval
        self.slots = 0

    @contextmanager
    def slot(self, timeout: Any = None):
        self.slots += 1
        yield


class SpyRegistry:
    """One SpyLimiter per host, so host sharing can be asserted."""

    def __init__(self, intervals: dict[str, float] | None = None) -> None:
        self.limiters: dict[str, SpyLimiter] = {}
        self._intervals = intervals or {}

    def for_url(self, url: str) -> SpyLimiter:
        return self.for_host(host_of(url))

    def for_host(self, host: str) -> SpyLimiter:
        if host not in self.limiters:
            self.limiters[host] = SpyLimiter(host, self._intervals.get(host, 0.0))
        return self.limiters[host]


def wire(cls: type, *responses: FakeResponse, intervals=None, repeat_last: bool = False, **kwargs: Any):
    """Build a connector with a spy registry and a fake session."""
    registry = SpyRegistry(intervals)
    session = FakeSession(*responses, repeat_last=repeat_last)
    connector = cls(registry=registry, session=session, **kwargs)
    connector.sleep = lambda seconds: None  # type: ignore[assignment]
    return connector, registry, session


def slots(registry: SpyRegistry) -> int:
    return sum(limiter.slots for limiter in registry.limiters.values())


# ---------------------------------------------------------------- fixtures

ATOM_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <link href="http://arxiv.org/api/query?search_query=all:electron" rel="self" type="application/atom+xml"/>
  <title type="html">ArXiv Query</title>
  <id>http://arxiv.org/api/query?search_query=all:electron</id>
  <opensearch:totalResults>2</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/abs/2406.13155v1</id>
    <updated>2024-06-13T10:00:00Z</updated>
    <published>2024-06-13T09:00:00Z</published>
    <title>Attention Revisited</title>
    <summary>We study transformers; see 10.1038/nature12373 for context.</summary>
    <author><name>Ada Lovelace</name></author>
    <author><name>Alan Turing</name></author>
    <link href="http://arxiv.org/abs/2406.13155v1" rel="alternate" type="text/html"/>
    <link title="pdf" href="http://arxiv.org/pdf/2406.13155v1" rel="related" type="application/pdf"/>
    <category term="cs.CL" scheme="http://arxiv.org/schemas/atom"/>
    <category term="cs.AI" scheme="http://arxiv.org/schemas/atom"/>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/hep-th/9901001v2</id>
    <updated>1999-01-02T10:00:00Z</updated>
    <published>1999-01-01T10:00:00Z</published>
    <title>Legacy Identifier Paper</title>
    <summary>An old-style identifier.</summary>
    <author><name>Emmy Noether</name></author>
    <link title="pdf" href="http://arxiv.org/pdf/hep-th/9901001v2" rel="related" type="application/pdf"/>
    <category term="hep-th" scheme="http://arxiv.org/schemas/atom"/>
  </entry>
</feed>
"""

CROSSREF_JSON = {
    "message": {
        "items": [
            {
                "DOI": "10.1145/3708319",
                "type": "journal-article",
                "title": ["A Crossref Paper"],
                "author": [{"given": "Ada", "family": "Lovelace"}],
                "published": {"date-parts": [[2024, 5, 1]]},
                "URL": "https://doi.org/10.1145/3708319",
                "container-title": ["Journal of Testing"],
                "is-referenced-by-count": 12,
                "publisher": "ACM",
                "link": [{"content-type": "application/pdf", "URL": "https://example.org/paper.pdf"}],
            },
            {
                "DOI": "10.1145/peer.1",
                "type": "peer-review",
                "title": ["Review of: something"],
            },
            {
                "DOI": "10.1145/nodate",
                "type": "journal-article",
                "title": ["Paper Without A Date"],
            },
        ]
    }
}


def or_note(note_id: str, **content: Any) -> dict:
    return {
        "id": note_id,
        "forum": note_id,
        "readers": ["everyone"],
        "content": {key: {"value": value} for key, value in content.items()},
    }


OPENALEX_JSON = {
    "results": [
        {
            "id": "https://openalex.org/W2741809807",
            "title": "An OpenAlex Work",
            "doi": "https://doi.org/10.1234/oa.1",
            "publication_date": "2023-04-05",
            "cited_by_count": 5,
            "authorships": [
                {"author": {"display_name": "Grace Hopper"}},
                {"author": None},
            ],
            "abstract_inverted_index": {"Hello": [0], "world": [1]},
            "primary_location": None,
            "best_oa_location": {"pdf_url": "https://example.org/oa.pdf"},
            "open_access": {"is_oa": True, "oa_url": "https://example.org/landing"},
            "concepts": [{"display_name": "Computer Science"}],
            "referenced_works": ["https://openalex.org/W123"],
        },
        {
            "id": "https://openalex.org/W999",
            "title": "Only A Landing Page",
            "open_access": {"is_oa": True, "oa_url": "https://example.org/landing"},
            "authorships": [],
            "concepts": [],
            "referenced_works": [],
        },
        {"id": "https://openalex.org/W1", "title": None},
    ]
}

EUROPEPMC_JSON = {
    "resultList": {
        "result": [
            {
                "source": "MED",
                "id": "12345678",
                "title": "A Biomedical Paper",
                "authorList": {"author": [{"fullName": "Ada Lovelace"}]},
                "abstractText": "Text mentioning 10.1038/nature12373.",
                "pubYear": "2021",
                "pubMonth": "3",
                "journalTitle": "Nature",
                "citedByCount": 7,
                "fullTextUrlList": {
                    "fullTextUrl": [
                        {"documentStyle": "html", "url": "https://europepmc.org/article/1"},
                        {"documentStyle": "pdf", "url": "https://europepmc.org/article/1.pdf"},
                    ]
                },
                "keywordList": {"keyword": ["genomics", "crispr"]},
            },
            {
                "source": "PMC",
                "id": "7654321",
                "title": "A PMC Paper",
                "authorList": {"author": []},
                "pubYear": "not-a-year",
            },
        ]
    }
}

CORE_JSON = {
    "results": [
        {
            "id": 42,
            "title": "A CORE Paper",
            "abstract": "See 10.5555/core.1 for details.",
            "publishedDate": "2020-02-03T00:00:00Z",
            "downloadUrl": "https://core.ac.uk/download/42.pdf",
            "authors": [{"name": "Ada Lovelace"}, "Alan Turing"],
            "subjects": [{"name": "Computer Science"}],
            "tags": [{"name": "ml"}],
            "repository": {"name": "arXiv"},
            "citationCount": 3,
        }
    ]
}

ZENODO_JSON = {
    "hits": {
        "hits": [
            {
                "id": 1234567,
                "doi": "10.5281/zenodo.1234567",
                "metadata": {
                    "title": "A Zenodo Record",
                    "creators": [{"name": "Ada Lovelace"}, {"given_name": "Alan", "family_name": "Turing"}],
                    "description": "<p>An <b>abstract</b>.</p>",
                    "publication_date": "2022-07-08",
                },
                "files": [{"key": "paper.pdf", "links": {"self": "https://zenodo.org/api/files/paper.pdf"}}],
                "links": {"html": "https://zenodo.org/record/1234567"},
            },
            {"id": 2, "metadata": {"title": ""}},
        ]
    }
}


# ---------------------------------------------------------------- registry


def test_registry() -> None:
    eq("eight sources registered", len(SOURCES), 8)
    eq("registry order matches policy", available(), DEFAULT_SOURCES)
    eq("DEFAULT_SOURCES length", len(DEFAULT_SOURCES), 8)

    for name, factory in SOURCES.items():
        connector = factory(registry=SpyRegistry(), session=FakeSession())
        eq(f"{name} class name attribute", factory.name, name)
        eq(f"{name} instance name", connector.name, name)
        check(f"{name} satisfies the Source protocol", isinstance(connector, Source))
        check(f"{name} has search()", callable(getattr(connector, "search", None)))
        # The whole reason this layer exists: no file writing in search.
        check(f"{name} has no download_pdf", not hasattr(connector, "download_pdf"))
        check(f"{name} has no read_paper", not hasattr(connector, "read_paper"))
        check(f"{name} declares BASE_URL", bool(factory.BASE_URL))

    check("pypdf is not imported by the search layer", "pypdf" not in sys.modules)

    try:
        build("nope")
    except KeyError as exc:
        check("unknown source raises KeyError", "nope" in str(exc))
    else:
        check("unknown source raises KeyError", False, "no exception")

    # -- the shared registry is the point of the host-keyed design
    real = RateLimiterRegistry()
    eq("arxiv host interval", real.for_url("https://export.arxiv.org/api/query").interval, 3.0)
    eq("crossref host interval", real.for_url("https://api.crossref.org/works").interval, 1.0)
    check(
        "acm and crossref share one limiter",
        real.for_url(ACMSearcher.BASE_URL) is real.for_url(CrossRefSearcher.BASE_URL),
    )
    eq("unknown host falls back", real.for_url("https://example.invalid").interval, DEFAULT_INTERVAL)
    check("default_registry is a singleton", default_registry() is default_registry())


# ---------------------------------------------------------------- limiter wiring


def test_limiter_wiring() -> None:
    connector, registry, session = wire(ArxivSearcher, FakeResponse(200, ATOM_FEED))
    connector.search("transformers", limit=5)
    eq("arxiv takes exactly one slot for one request", slots(registry), 1)
    eq("arxiv slot host", next(iter(registry.limiters)), "export.arxiv.org")
    eq("arxiv request count", session.call_count, 1)

    # Retries must pace each attempt, and must not hold the gate while sleeping.
    connector, registry, session = wire(
        ArxivSearcher,
        FakeResponse(429, b""),
        FakeResponse(200, ATOM_FEED),
    )
    papers = connector.search("transformers", limit=5)
    eq("arxiv retries once then succeeds", len(papers), 2)
    eq("arxiv takes one slot per attempt", slots(registry), 2)

    connector, registry, _ = wire(
        ArxivSearcher,
        FakeResponse(429, b""),
    )
    connector.session._repeat_last = True
    try:
        connector.search("transformers", limit=1)
    except requests.RequestException:
        check("arxiv 429 exhaustion raises", True)
    else:
        check("arxiv 429 exhaustion raises", False, "no exception")
    eq("arxiv tries exactly MAX_ATTEMPTS times", slots(registry), ArxivSearcher.MAX_ATTEMPTS)

    # Every connector must go through _get; a raw session.get would skip the gate.
    for name, factory in SOURCES.items():
        connector, registry, _ = wire(factory, FakeResponse(500, b""))
        connector.session._repeat_last = True
        try:
            connector.search("x", limit=1)
        except Exception:
            pass
        check(f"{name} routes at least one request through the host gate", slots(registry) >= 1)


# ---------------------------------------------------------------- retry policy


def test_shared_retry() -> None:
    """Every connector retries transient statuses, not just the three that
    upstream happened to implement by hand.

    Europe PMC was observed returning a transient 5xx during a live run; with
    no retry that became a silently missing column in a concurrent search.
    """
    retryable = (429, 500, 502, 503, 504)

    for name, factory in SOURCES.items():
        connector, registry, session = wire(factory, FakeResponse(503, b""))
        session._repeat_last = True
        try:
            connector.search("x", limit=1)
        except Exception:
            pass
        check(
            f"{name} retries transient failures",
            session.call_count > 1,
            f"made {session.call_count} request(s)",
        )

    # One 503 followed by a success must be invisible to the caller.
    connector, registry, session = wire(
        EuropePMCSearcher,
        FakeResponse(503, b""),
        FakeResponse(200, json_data=EUROPEPMC_JSON),
    )
    papers = connector.search("biomed", limit=2)
    eq("europepmc recovers from one 503", len(papers), 2)
    eq("europepmc retried exactly once", session.call_count, 2)
    eq("europepmc paced both attempts", slots(registry), 2)

    # A Retry-After header is honoured, and is still clamped by the maximum.
    connector, _, session = wire(
        CrossRefSearcher,
        FakeResponse(429, b"", json_data=None),
        FakeResponse(200, json_data=CROSSREF_JSON),
    )
    connector.session._repeat_last = False
    sleeps: list[float] = []
    connector.sleep = sleeps.append  # type: ignore[assignment]
    response = FakeResponse(429, b"")
    response.headers["Retry-After"] = "3"
    connector.session._responses.insert(0, response)
    connector.search("biomed", limit=1)
    check("retry-after is honoured", sleeps and sleeps[0] == 3.0, f"sleeps={sleeps}")
    check("retry-after is clamped", all(x <= connector.BACKOFF_MAXIMUM for x in sleeps), f"sleeps={sleeps}")

    # 4xx that is not retryable must fail on the first attempt.
    connector, _, session = wire(CrossRefSearcher, FakeResponse(400, b""))
    try:
        connector.search("x", limit=1)
    except Exception:
        pass
    eq("a 400 is not retried", session.call_count, 1)

    # The retry helper must still hand back the last response so that
    # raise_for_status() reports the real upstream status.
    connector, _, session = wire(CrossRefSearcher, FakeResponse(503, b""))
    session._repeat_last = True
    try:
        connector.search("x", limit=1)
    except requests.HTTPError as exc:
        eq("exhausted retries report the real status", exc.response.status_code, 503)
    except Exception as exc:
        check("exhausted retries report the real status", False, f"got {type(exc).__name__}")
    else:
        check("exhausted retries report the real status", False, "no exception")
    eq("retries are bounded", session.call_count, CrossRefSearcher.MAX_ATTEMPTS)


# ---------------------------------------------------------------- url resolution


def test_url_resolution() -> None:
    """A connector passes a *path*; _get must turn it into an absolute URL.

    This is a regression guard. The offline suite originally only checked that
    a request was made, not what URL it went to, so every connector shipped
    calling 'session.get("/works")' -- which requests rejects outright. The
    live smoke test caught it; these assertions are what make it stay fixed.
    """
    connector = CrossRefSearcher(registry=SpyRegistry(), session=FakeSession())
    eq("a leading slash joins the base", connector._resolve_url("/works"), "https://api.crossref.org/works")
    eq("no path falls back to the base", connector._resolve_url(None), CrossRefSearcher.BASE_URL)
    eq("an absolute url passes through", connector._resolve_url("https://example.org/x"), "https://example.org/x")

    # urljoin would treat '/search/works' as root-absolute and drop CORE's /v3,
    # sending every CORE request to the wrong endpoint.
    core = CORESearcher(registry=SpyRegistry(), session=FakeSession())
    eq("core keeps its version segment", core._resolve_url("/search/works"), "https://api.core.ac.uk/v3/search/works")
    eq("core joins a bare path too", core._resolve_url("search/works"), "https://api.core.ac.uk/v3/search/works")

    zenodo = ZenodoSearcher(registry=SpyRegistry(), session=FakeSession())
    eq("zenodo record path", zenodo._resolve_url("/records"), "https://zenodo.org/api/records")

    # And the same, observed through an actual call.
    connector, _, session = wire(CrossRefSearcher, FakeResponse(200, json_data=CROSSREF_JSON))
    connector.search("x", limit=1)
    eq("crossref called an absolute url", session.calls[0]["url"], "https://api.crossref.org/works")

    connector, _, session = wire(CORESearcher, FakeResponse(200, json_data=CORE_JSON))
    connector.search("x", limit=1)
    eq("core called an absolute url", session.calls[0]["url"], "https://api.core.ac.uk/v3/search/works")


# ---------------------------------------------------------------- arxiv


def test_arxiv() -> None:
    connector, _, _ = wire(ArxivSearcher, FakeResponse(200, ATOM_FEED))
    papers = connector.search("transformers", limit=10)
    eq("arxiv result count", len(papers), 2)

    first = papers[0]
    eq("arxiv id keeps version", first.paper_id, "2406.13155v1")
    eq("arxiv source", first.source, "arxiv")
    eq("arxiv authors", first.authors, ["Ada Lovelace", "Alan Turing"])
    eq("arxiv pdf link", first.pdf_url, "http://arxiv.org/pdf/2406.13155v1")
    eq("arxiv categories", first.categories, ["cs.CL", "cs.AI"])
    eq("arxiv doi mined from summary", first.doi, "10.1038/nature12373")
    check("arxiv published is a datetime", first.published_date.year == 2024)

    legacy = papers[1]
    eq("legacy id keeps its slash", legacy.paper_id, "hep-th/9901001v2")
    eq("legacy id flattens on disk", Paper(title="x", source="arxiv", paper_id=legacy.paper_id).arxiv_id().filesystem_stem, "hep-th__9901001")

    connector, _, _ = wire(ArxivSearcher, FakeResponse(200, ATOM_FEED))
    eq("arxiv limit is respected", len(connector.search("q", limit=1)), 1)

    # -- query construction
    eq("bare word is prefixed", ArxivSearcher._build_search_query("transformer"), "all:transformer")
    eq(
        "multi-word prose starts with exact phrase",
        ArxivSearcher._build_search_query("graph neural nets"),
        'all:"graph neural nets"',
    )
    eq(
        "multi-word prose fallback ladder",
        ArxivSearcher._build_search_queries("the impact of climate change on agriculture"),
        (
            'all:"the impact of climate change on agriculture"',
            "all:impact AND all:climate AND all:change AND all:agriculture",
        ),
    )
    eq("field prefix passes through", ArxivSearcher._build_search_query("ti:attention"), "ti:attention")
    eq("boolean passes through", ArxivSearcher._build_search_query("foo AND bar"), "foo AND bar")
    eq("quoted query passes through", ArxivSearcher._build_search_query('"exact phrase"'), '"exact phrase"')
    eq(
        "whitespace is normalised",
        ArxivSearcher._build_search_query("  foo   bar  "),
        'all:"foo bar"',
    )
    eq(
        "natural language phrase keeps all words",
        ArxivSearcher._build_search_query("a survey of graph neural networks"),
        'all:"a survey of graph neural networks"',
    )

    # -- soft rate limit: HTTP 200 whose body says "Rate exceeded."
    connector, registry, _ = wire(
        ArxivSearcher,
        FakeResponse(200, b"Rate exceeded."),
    )
    connector.session._repeat_last = True
    try:
        connector.search("q", limit=1)
    except requests.RequestException as exc:
        check("arxiv soft rate limit raises", "Rate exceeded" in str(exc))
    else:
        check("arxiv soft rate limit raises", False, "no exception")

    # -- 406 with a usable feed is a success
    connector, _, _ = wire(ArxivSearcher, FakeResponse(406, ATOM_FEED))
    eq("arxiv 406 with a valid feed is accepted", len(connector.search("q", limit=10)), 2)

    # -- 406 with junk is a failure
    connector, registry, _ = wire(ArxivSearcher, FakeResponse(406, b"<html>nope</html>"))
    connector.session._repeat_last = True
    try:
        connector.search("q", limit=1)
    except requests.RequestException as exc:
        check("arxiv unusable 406 raises", "406" in str(exc))
    else:
        check("arxiv unusable 406 raises", False, "no exception")

    # -- an empty but well-formed feed is not an error
    empty_feed = ATOM_FEED.split("<entry>")[0] + "</feed>"
    connector, _, _ = wire(ArxivSearcher, FakeResponse(200, empty_feed))
    eq("arxiv empty feed returns no papers", connector.search("q", limit=5), [])


# ---------------------------------------------------------------- crossref / acm


def test_crossref_and_acm() -> None:
    connector, registry, session = wire(CrossRefSearcher, FakeResponse(200, json_data=CROSSREF_JSON))
    papers = connector.search("crossref paper", limit=10)
    eq("crossref drops non-paper types", len(papers), 2)
    first = papers[0]
    eq("crossref title", first.title, "A Crossref Paper")
    eq("crossref authors", first.authors, ["Ada Lovelace"])
    eq("crossref citations", first.citations, 12)
    eq("crossref pdf from link[]", first.pdf_url, "https://example.org/paper.pdf")
    eq("crossref category", first.categories, ["journal-article"])
    eq("crossref published date", first.published_date.day, 1)
    check("crossref missing date is None, not 1970", papers[1].published_date is None)
    eq("crossref polite mailto", session.calls[0]["params"]["mailto"], "paperx@example.org")
    eq("crossref slot host", next(iter(registry.limiters)), "api.crossref.org")

    # -- ACM injects its DOI prefix and rewrites the URLs
    connector, registry, session = wire(ACMSearcher, FakeResponse(200, json_data=CROSSREF_JSON))
    papers = connector.search("acm paper", limit=10)
    eq("acm prefix filter", session.calls[0]["params"]["filter"], "prefix:10.1145")
    eq("acm source rewrite", papers[0].source, "acm")
    eq("acm page url", papers[0].url, "https://dl.acm.org/doi/10.1145/3708319")
    eq("acm pdf url", papers[0].pdf_url, "https://dl.acm.org/doi/pdf/10.1145/3708319")

    connector, _, session = wire(ACMSearcher, FakeResponse(200, json_data=CROSSREF_JSON))
    connector.search("acm", limit=5, filter="type:journal-article")
    eq("acm preserves caller filters", session.calls[0]["params"]["filter"], "prefix:10.1145,type:journal-article")

    eq("acm doi normalisation", ACMSearcher._validate_acm_doi("doi:10.1145/3708319"), "10.1145/3708319")
    eq("acm doi url normalisation", ACMSearcher._validate_acm_doi("https://doi.org/10.1145/3708319"), "10.1145/3708319")
    try:
        ACMSearcher._validate_acm_doi("10.1038/nature12373")
    except ValueError:
        check("acm rejects a foreign DOI", True)
    else:
        check("acm rejects a foreign DOI", False, "no exception")

    # -- ACM and Crossref genuinely share one gate at runtime
    registry = SpyRegistry()
    acm = ACMSearcher(registry=registry, session=FakeSession(FakeResponse(200, json_data=CROSSREF_JSON)))
    crossref = CrossRefSearcher(registry=registry, session=FakeSession(FakeResponse(200, json_data=CROSSREF_JSON)))
    acm.search("x", limit=1)
    crossref.search("y", limit=1)
    eq("acm and crossref share one spy limiter", len(registry.limiters), 1)
    eq("shared gate saw both requests", slots(registry), 2)


# ---------------------------------------------------------------- openreview


def test_openreview() -> None:
    notes = [
        or_note(
            "abcDEF123",
            title="A Public Paper",
            authors=["Ada Lovelace"],
            abstract="An abstract.",
            pdf="/pdf/abcDEF123.pdf",
            keywords=["ml"],
            venue="ICLR 2024",
        ),
        {**or_note("private1", title="Private"), "readers": ["~Ada_Lovelace1"]},
        {**or_note("reply1", title="A review"), "replyto": "abcDEF123"},
        {**or_note("deleted1", title="Deleted"), "ddate": 1700000000000},
        or_note("announce1", title="Announcement Only"),
    ]
    connector, registry, _ = wire(
        OpenReviewSearcher,
        FakeResponse(200, json_data={"notes": notes}),
    )
    papers = connector.search("public", limit=10)
    eq("openreview keeps only public papers", len(papers), 1)
    paper = papers[0]
    eq("openreview id", paper.paper_id, "abcDEF123")
    eq("openreview pdf url", paper.pdf_url, "https://openreview.net/pdf?id=abcDEF123")
    eq("openreview forum url", paper.url, "https://openreview.net/forum?id=abcDEF123")
    eq("openreview venue", paper.extra["venue"], "ICLR 2024")
    eq("openreview slot host", next(iter(registry.limiters)), "api2.openreview.net")
    check("openreview uses the anonymous auth object", type(connector.session.auth).__name__ == "_AnonymousAuth")

    # -- pagination that stops advancing must not silently truncate.
    # A *short* page is a legitimate end-of-results signal; a full page that
    # only repeats ids is a broken cursor and must be reported.
    duplicate_page = [or_note("dup1", title="Same", authors=["A"], pdf="/pdf/x")] * 2
    connector, _, _ = wire(
        OpenReviewSearcher,
        FakeResponse(200, json_data={"notes": duplicate_page}),
        repeat_last=True,
    )
    try:
        connector.search("dup", limit=2)
    except OpenReviewError as exc:
        check("openreview detects a stalled cursor", "did not advance" in str(exc))
    else:
        check("openreview detects a stalled cursor", False, "no exception")

    # -- a 403 is an error, not an empty page
    connector, _, _ = wire(OpenReviewSearcher, FakeResponse(403, b""))
    try:
        connector.search("x", limit=1)
    except OpenReviewError:
        check("openreview 403 raises", True)
    else:
        check("openreview 403 raises", False, "no exception")

    try:
        connector.search("", limit=1)
    except ValueError:
        check("openreview rejects an empty query", True)
    else:
        check("openreview rejects an empty query", False, "no exception")


# ---------------------------------------------------------------- openalex


def test_openalex() -> None:
    connector, registry, _ = wire(OpenAlexSearcher, FakeResponse(200, json_data=OPENALEX_JSON))
    papers = connector.search("openalex", limit=10)
    eq("openalex skips titleless works", len(papers), 2)

    first = papers[0]
    eq("openalex id is bare", first.paper_id, "W2741809807")
    eq("openalex abstract reconstructed", first.abstract, "Hello world")
    eq("openalex doi stripped", first.doi, "10.1234/oa.1")
    eq("openalex authors survive a null", first.authors, ["Grace Hopper"])
    eq("openalex best_oa pdf wins", first.pdf_url, "https://example.org/oa.pdf")
    eq("openalex pdf_is_direct", first.extra["pdf_is_direct"], True)
    eq("openalex citations", first.citations, 5)
    eq("openalex references are bare ids", first.references, ["W123"])
    eq("openalex concepts", first.categories, ["Computer Science"])
    eq("openalex slot host", next(iter(registry.limiters)), "api.openalex.org")

    landing = papers[1]
    eq("openalex oa_url used as last resort", landing.pdf_url, "https://example.org/landing")
    eq("openalex flags a non-file url", landing.extra["pdf_is_direct"], False)

    eq("openalex inverted index", OpenAlexSearcher._reconstruct_abstract({"b": [1], "a": [0]}), "a b")
    eq("openalex empty index", OpenAlexSearcher._reconstruct_abstract(None), "")

    # -- an API key is optional and must never appear in the URL
    connector, _, session = wire(OpenAlexSearcher, FakeResponse(200, json_data={"results": []}), api_key="secret")
    connector.search("x", limit=1)
    eq("openalex key goes in a header", session.headers.get("Authorization"), "Bearer secret")
    eq("openalex key is not a parameter", "api_key" in (session.calls[0]["params"] or {}), False)

    connector, _, session = wire(OpenAlexSearcher, FakeResponse(200, json_data={"results": []}))
    check("openalex works without a key", "Authorization" not in session.headers)


# ---------------------------------------------------------------- europepmc / core / zenodo


def test_europepmc() -> None:
    connector, registry, session = wire(EuropePMCSearcher, FakeResponse(200, json_data=EUROPEPMC_JSON))
    papers = connector.search("biomed", limit=10)
    eq("europepmc result count", len(papers), 2)

    first = papers[0]
    eq("europepmc PMID prefix", first.paper_id, "PMID:12345678")
    eq("europepmc doi mined from abstract", first.doi, "10.1038/nature12373")
    eq("europepmc pdf url", first.pdf_url, "https://europepmc.org/article/1.pdf")
    eq("europepmc landing url", first.url, "https://europepmc.org/article/1")
    eq("europepmc citations", first.citations, 7)
    eq("europepmc keywords", first.keywords, ["genomics", "crispr"])
    eq("europepmc journal as category", first.categories, ["Nature"])
    eq("europepmc date", first.published_date.day, 1)
    eq("europepmc slot host", next(iter(registry.limiters)), "www.ebi.ac.uk")

    second = papers[1]
    eq("europepmc PMC prefix", second.paper_id, "PMC7654321")
    check("europepmc tolerates a bad year", second.published_date is None)
    eq("europepmc falls back to a pmc landing page", second.url, "https://www.ncbi.nlm.nih.gov/pmc/articles/7654321/")
    eq("europepmc page size is clamped", session.calls[0]["params"]["pageSize"], 10)


def test_core() -> None:
    connector, registry, session = wire(
        CORESearcher,
        FakeResponse(429, b""),
        FakeResponse(200, json_data=CORE_JSON),
    )
    papers = connector.search("core", limit=5)
    eq("core retries after 429", len(papers), 1)
    eq("core took two slots", slots(registry), 2)
    paper = papers[0]
    eq("core id", paper.paper_id, "42")
    eq("core authors from mixed shapes", paper.authors, ["Ada Lovelace", "Alan Turing"])
    eq("core doi mined from abstract", paper.doi, "10.5555/core.1")
    eq("core pdf url", paper.pdf_url, "https://core.ac.uk/download/42.pdf")
    eq("core repository", paper.extra["repository"], "arXiv")
    check("core parses an ISO timestamp", paper.published_date.year == 2020)

    # -- a rejected key falls back to anonymous, then restores the header
    connector, _, session = wire(
        CORESearcher,
        FakeResponse(401, b""),
        FakeResponse(200, json_data=CORE_JSON),
        api_key="revoked-key",
    )
    papers = connector.search("core", limit=5)
    eq("core anonymous fallback returns results", len(papers), 1)
    eq("core sent the key first", session.header_snapshots[0].get("Authorization"), "Bearer revoked-key")
    check("core dropped the key on retry", "Authorization" not in session.header_snapshots[1])
    eq("core restored the key afterwards", session.headers.get("Authorization"), "Bearer revoked-key")

    connector, _, _ = wire(CORESearcher, FakeResponse(503, b""), repeat_last=True)
    try:
        connector.search("core", limit=1)
    except requests.HTTPError as exc:
        check("core 503 exhaustion raises", True)
        check("core 503 message names the status", "503" in str(exc), str(exc))
    except Exception:
        check("core 503 exhaustion raises", True)
    else:
        check("core 503 exhaustion raises", False, "no exception")

    # -- a 429 has to explain the anonymous tier, not just report a number
    connector, _, _ = wire(CORESearcher, FakeResponse(429, b""), repeat_last=True)
    try:
        connector.search("core", limit=1)
    except requests.HTTPError as exc:
        message = str(exc)
        check("core 429 mentions the anon tier", "anonymous tier" in message, message)
        check("core 429 names CORE_API_KEY", "CORE_API_KEY" in message, message)
    else:
        check("core 429 explains itself", False, "no exception")

    connector, _, _ = wire(CORESearcher, FakeResponse(429, b""), repeat_last=True, api_key="k")
    try:
        connector.search("core", limit=1)
    except requests.HTTPError as exc:
        check("core 429 with a key mentions the quota", "quota" in str(exc), str(exc))
    else:
        check("core 429 with a key explains itself", False, "no exception")


def test_zenodo() -> None:
    connector, registry, session = wire(ZenodoSearcher, FakeResponse(200, json_data=ZENODO_JSON))
    papers = connector.search("zenodo", limit=10)
    eq("zenodo skips titleless records", len(papers), 1)
    paper = papers[0]
    eq("zenodo id", paper.paper_id, "zenodo:1234567")
    eq("zenodo doi", paper.doi, "10.5281/zenodo.1234567")
    eq("zenodo authors from both shapes", paper.authors, ["Ada Lovelace", "Alan Turing"])
    eq("zenodo strips html from the abstract", paper.abstract, "An abstract .")
    eq("zenodo pdf from files", paper.pdf_url, "https://zenodo.org/api/files/paper.pdf")
    eq("zenodo record url", paper.url, "https://zenodo.org/record/1234567")
    eq("zenodo slot host", next(iter(registry.limiters)), "zenodo.org")

    connector, _, session = wire(
        ZenodoSearcher,
        FakeResponse(200, json_data={"hits": {"hits": []}}),
        access_token="tok",
    )
    connector.search("x", limit=1)
    eq("zenodo token goes in a header", session.headers.get("Authorization"), "Bearer tok")

    connector, _, session = wire(ZenodoSearcher, FakeResponse(200, json_data={"hits": {"hits": []}}))
    check("zenodo works without a token", "Authorization" not in session.headers)


# ---------------------------------------------------------------- relations


def test_relations() -> None:
    """The citation-graph helpers are offline-testable except for the HTTP call.

    What matters here is the guard rails, because they are the difference
    between "no citations" and "we asked the wrong thing":
    title rejection, identifier normalisation, redirect validation, and the
    request/time budget.
    """
    from paperx.sources.openalex_relations import (
        OpenAlexRelationError,
        _Budget,
        normalize_identifier,
        related_works,
        validate_options,
    )

    # -- identifiers: a DOI or a W-id, nothing else
    eq("normalize a bare DOI", normalize_identifier("10.1038/nature12373"), "doi:10.1038/nature12373")
    eq("normalize doi: prefix", normalize_identifier("doi:10.1038/NATURE12373"), "doi:10.1038/nature12373")
    eq("normalize a doi.org URL", normalize_identifier("https://doi.org/10.1038/nature12373"), "doi:10.1038/nature12373")
    eq("normalize a W-id", normalize_identifier("W2741809807"), "W2741809807")
    eq("W-id is upper-cased", normalize_identifier("w2741809807"), "W2741809807")
    eq("normalize an openalex URL", normalize_identifier("https://openalex.org/W2741809807"), "W2741809807")

    for bad, why in [
        ("attention is all you need", "a title"),
        ("https://example.com/W123", "a foreign host"),
        ("https://doi.org/10.1/x?q=1", "a URL with a query"),
        ("2406.13155", "an arxiv id"),
    ]:
        try:
            normalize_identifier(bad)
        except ValueError:
            check(f"rejects {why}", True)
        else:
            check(f"rejects {why}", False, f"{bad!r} was accepted")

    # -- option bounds
    validate_options(10, 3, 4, 30)
    check("valid options are accepted", True)
    for args, why in [
        ((0, 3, 4, 30), "max_results below range"),
        ((501, 3, 4, 30), "max_results above range"),
        ((10, 6, 4, 30), "max_pages above range"),
        ((10, 3, 1, 30), "max_requests below range"),
        ((10, 3, 9, 30), "max_requests above range"),
        ((10, 3, 4, 0), "timeout of zero"),
        ((10, 3, 4, 61), "timeout above range"),
        ((True, 3, 4, 30), "a bool masquerading as an int"),
    ]:
        try:
            validate_options(*args)
        except ValueError:
            check(f"rejects {why}", True)
        else:
            check(f"rejects {why}", False, str(args))

    # -- the budget actually stops a runaway lookup
    budget = _Budget(max_requests=1, seconds=5.0)
    budget.requests_made = 1
    try:
        budget.request_json(None, "https://api.openalex.org/works/W1")
    except OpenAlexRelationError as exc:
        check("the request budget is enforced", "request budget" in str(exc), str(exc))
    else:
        check("the request budget is enforced", False, "no exception")

    eq("a fresh budget allows a request", _Budget(2, 5.0).requests_made, 0)

    # -- unknown edge names never reach the network
    connector, registry, session = wire(OpenAlexSearcher, FakeResponse(200, json_data={}))
    try:
        related_works(connector, "10.1234/x", "bogus-edge")
    except ValueError as exc:
        check("an unknown edge is rejected", "relationship" in str(exc), str(exc))
    else:
        check("an unknown edge is rejected", False, "no exception")
    eq("no request was made for a bad edge", session.call_count, 0)

    # -- every relation request goes through the shared host gate
    seed = {"id": "https://openalex.org/W2741809807"}
    page = {"results": [], "meta": {"count": 0}}
    connector, registry, session = wire(
        OpenAlexSearcher,
        FakeResponse(200, json_data=seed),
        FakeResponse(200, json_data=page),
    )
    result = related_works(connector, "10.1038/nature12373", "cites", max_results=5)
    eq("an empty relation set is a result, not an error", result["total"], 0)
    eq("direction names the edge", result["direction"], "citing")
    eq("the seed lookup was followed by one page", session.call_count, 2)
    check("both requests took a limiter slot", slots(registry) == 2, str(slots(registry)))
    eq("the relation filter names the seed work", session.calls[1]["params"]["filter"], "cites:W2741809807")

    # -- cited_by names the other direction
    connector, _, session = wire(
        OpenAlexSearcher,
        FakeResponse(200, json_data=seed),
        FakeResponse(200, json_data=page),
    )
    result = related_works(connector, "10.1038/nature12373", "cited_by", max_results=5)
    eq("cited_by reports 'referenced'", result["direction"], "referenced")
    eq("cited_by filter", session.calls[1]["params"]["filter"], "cited_by:W2741809807")

    # -- an unsafe redirect must be refused rather than followed
    class Redirect(FakeResponse):
        def __init__(self, target: str) -> None:
            super().__init__(302, b"", headers={"Location": target})

    for target, why in [
        ("http://api.openalex.org/works/W1", "a downgrade to http"),
        ("https://evil.example.com/works/W1", "a foreign host"),
        ("https://api.openalex.org/authors/A1", "a path that is not a work"),
    ]:
        connector, _, _ = wire(OpenAlexSearcher, Redirect(target))
        try:
            related_works(connector, "10.1234/x", "cites")
        except OpenAlexRelationError as exc:
            check(f"refuses {why}", "redirect" in str(exc).lower(), str(exc))
        else:
            check(f"refuses {why}", False, "no exception")

    # -- a valid safe redirect is actually followed via Location header
    connector, _, session = wire(
        OpenAlexSearcher,
        Redirect("https://api.openalex.org/works/W2741809807"),
        FakeResponse(200, json_data=seed),
        FakeResponse(200, json_data=page),
    )
    redirected = related_works(connector, "10.1038/nature12373", "cites", max_results=5)
    eq("safe redirect resolves seed work", redirected["work_id"], "W2741809807")
    eq("safe redirect takes 3 requests", session.call_count, 3)

    # -- a 404 is "not found", not "no citations"
    connector, _, _ = wire(OpenAlexSearcher, FakeResponse(404, b""))
    try:
        related_works(connector, "10.1234/x", "cites")
    except OpenAlexRelationError as exc:
        check("a 404 is an error, not an empty set", "not found" in str(exc).lower(), str(exc))
    else:
        check("a 404 is an error, not an empty set", False, "no exception")


# ---------------------------------------------------------------- aggregation


class _StaticSource:
    def __init__(self, name: str, papers: list[Paper] | None = None, error: Exception | None = None, delay: float = 0.0):
        self.name = name
        self._papers = papers or []
        self._error = error
        self._delay = delay
        self.calls: list[dict[str, Any]] = []

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        self.calls.append({"query": query, "limit": limit, **kwargs})
        if self._delay:
            time.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return list(self._papers)


def test_aggregation() -> None:
    good = _StaticSource("good", [Paper(title="Good Paper", source="good", doi="10.1/same")])
    other = _StaticSource("other", [Paper(title="Other Paper", source="other", doi="10.1/other")])
    bad = _StaticSource("bad", error=RuntimeError("upstream is down"))

    result = search_all_sync("q", [good, other, bad], limit=7)
    check("aggregation returns a SearchResult", isinstance(result, SearchResult))
    eq("aggregation keeps the healthy sources", len(result.papers), 2)
    eq("aggregation records the failure", result.errors, {"bad": "RuntimeError: upstream is down"})
    eq("aggregation counts per source", result.per_source, {"good": 1, "other": 1, "bad": 0})
    check("aggregation is not ok when a source failed", not result.ok)
    eq("aggregation keeps the query", result.query, "q")
    eq("limit is forwarded", good.calls[0]["limit"], 7)
    eq("len(result) is the paper count", len(result), 2)

    # -- no source failed => ok, even with zero hits
    empty = search_all_sync("nothing", [_StaticSource("empty")])
    check("an empty but clean search is ok", empty.ok)
    eq("empty search has no papers", len(empty.papers), 0)

    # -- dedupe across sources, first occurrence wins
    first = _StaticSource("first", [Paper(title="Dup", source="first", doi="10.1/dup", pdf_url="https://a/x.pdf")])
    second = _StaticSource("second", [Paper(title="Dup", source="second", doi="10.1/dup", pdf_url="")])
    merged = search_all_sync("q", [first, second])
    eq("dedupe collapses the same doi", len(merged.papers), 1)
    eq("dedupe keeps the higher-priority record", merged.papers[0].source, "first")
    eq("dedupe keeps its better pdf url", merged.papers[0].pdf_url, "https://a/x.pdf")
    eq("dedupe still counts both sources", merged.per_source, {"first": 1, "second": 1})

    # -- the timeout path
    slow = _StaticSource("slow", [Paper(title="Slow", source="slow")], delay=0.5)
    fast = _StaticSource("fast", [Paper(title="Fast", source="fast")])
    timeout_started = time.monotonic()
    timed = search_all_sync("q", [slow, fast], timeout=0.05)
    timeout_elapsed = time.monotonic() - timeout_started
    check("a timed-out source is reported, not raised", "slow" in timed.errors)
    eq("a timeout keeps the other results", [p.source for p in timed.papers], ["fast"])
    # The timeout must actually end the call. 'asyncio.to_thread' used the
    # loop's default executor, which 'asyncio.run' joins on shutdown, so a
    # 0.05s budget used to cost 0.5s of wall clock (the thread ran to
    # completion while everyone waited). The private daemon executor returns
    # at the budget; give it slack for scheduling, not for the full delay.
    check(
        "a timeout ends the call near its budget",
        timeout_elapsed < 0.3,
        f"took {timeout_elapsed:.2f}s with a 0.05s budget",
    )
    check(
        "a timeout names the budget in its error",
        "0.05" in timed.errors.get("slow", ""),
        timed.errors.get("slow", ""),
    )

    # -- unknown names are a programming error
    try:
        search_all_sync("q", ["definitely-not-a-source"])
    except KeyError:
        check("unknown source name raises", True)
    else:
        check("unknown source name raises", False, "no exception")

    # -- an empty selection is legal
    eq("no sources means no papers", search_all_sync("q", []).papers, [])

    # -- calling from inside a loop must not silently spawn a nested loop
    async def _inner() -> SearchResult:
        return await search_all("q", [fast])

    inner = asyncio.run(_inner())
    eq("search_all is awaitable", len(inner.papers), 1)

    # -- to_dict round-trips for the CLI
    payload = search_all_sync("q", [good]).to_dict()
    eq("to_dict query", payload["query"], "q")
    eq("to_dict count", payload["count"], 1)
    eq("to_dict keeps lists as lists", isinstance(payload["papers"][0]["authors"], list), True)
    eq("to_dict errors", payload["errors"], {})

    # -- dedupe is the core identity, not a title match
    eq(
        "dedupe uses doi first",
        dedupe([Paper(title="A", source="x", doi="10.1/a"), Paper(title="B", source="y", doi="10.1/a")])[0].title,
        "A",
    )


# ---------------------------------------------------------------- end-to-end wiring


def test_end_to_end_wiring() -> None:
    """The whole registry, driven through injected sessions, in one call."""
    sessions = {
        name: FakeSession(FakeResponse(200, b""))
        for name in SOURCES
    }
    # Give each connector a response of the shape it expects at the top level.
    sessions["arxiv"] = FakeSession(FakeResponse(200, ATOM_FEED))
    sessions["crossref"] = FakeSession(FakeResponse(200, json_data=CROSSREF_JSON))
    sessions["acm"] = FakeSession(FakeResponse(200, json_data=CROSSREF_JSON))
    sessions["openalex"] = FakeSession(FakeResponse(200, json_data=OPENALEX_JSON))
    sessions["europepmc"] = FakeSession(FakeResponse(200, json_data=EUROPEPMC_JSON))
    sessions["core"] = FakeSession(FakeResponse(200, json_data=CORE_JSON))
    sessions["zenodo"] = FakeSession(FakeResponse(200, json_data=ZENODO_JSON))
    sessions["openreview"] = FakeSession(FakeResponse(200, json_data={"notes": []}))

    registry = SpyRegistry()
    connectors = [
        SOURCES[name](registry=registry, session=sessions[name]) for name in SOURCES
    ]
    result = asyncio.run(search_all("attention", connectors, limit=5))

    eq("end-to-end touches every source", set(result.per_source), set(SOURCES))
    eq("end-to-end has no failures", result.errors, {})
    check("end-to-end returns papers", len(result.papers) > 0)
    check("every source asked its host for a slot", slots(registry) >= len(SOURCES), f"slots={slots(registry)}")
    eq(
        "every host asked for a slot",
        sorted(registry.limiters),
        sorted({host_of(c.BASE_URL) for c in connectors}),
    )


# ---------------------------------------------------------------- online (opt-in)


def test_online() -> None:
    """Opt-in only: real network, real rate limits."""
    if not ONLINE:
        print("  (offline mode: real-network checks skipped, pass --online to run them)")
        return
    result = search_all_sync("attention is all you need", ["arxiv", "crossref"], limit=3, timeout=60)
    check("online: at least one paper", len(result.papers) > 0, str(result.errors))


# ---------------------------------------------------------------- main

SECTIONS = [
    ("registry", test_registry),
    ("limiter wiring", test_limiter_wiring),
    ("url resolution", test_url_resolution),
    ("shared retry", test_shared_retry),
    ("arxiv", test_arxiv),
    ("crossref / acm", test_crossref_and_acm),
    ("openreview", test_openreview),
    ("openalex", test_openalex),
    ("relations", test_relations),
    ("europepmc", test_europepmc),
    ("core", test_core),
    ("zenodo", test_zenodo),
    ("aggregation", test_aggregation),
    ("end-to-end", test_end_to_end_wiring),
    ("online", test_online),
]


def main() -> int:
    print("=" * 60)
    print("paperx sources verification")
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
