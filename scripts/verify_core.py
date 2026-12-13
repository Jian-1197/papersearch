"""Stdlib-only behavioural check for the core layer.

pytest is not installed in this environment, so this script exercises the same
contracts the pytest suite asserts, using only the standard library. Run it
with:

    python scripts/verify_core.py

Both this and 'python -m pytest tests' must pass; the script exists so the
core layer can be verified without adding a dev dependency.
"""

from __future__ import annotations

import io
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from paperx.core import (  # noqa: E402
    ARXIV,
    DEFAULT_SOURCES,
    DOI,
    OPENALEX,
    OPT_IN_SOURCES,
    PDF,
    PMCID,
    PMID,
    REGISTERED_SOURCES,
    UNKNOWN,
    GateTimeout,
    Paper,
    RateLimiter,
    RateLimiterRegistry,
    Settings,
    Store,
    StoreError,
    backoff_delay,
    dedupe,
    parse_id,
)
from paperx.core.store import MAX_ARTIFACT_BYTES  # noqa: E402

PASSED = 0
FAILED: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASSED
    if condition:
        PASSED += 1
    else:
        FAILED.append(f"{name}{': ' + detail if detail else ''}")


def eq(name: str, actual, expected) -> None:
    check(name, actual == expected, f"expected {expected!r}, got {actual!r}")


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


# ---------------------------------------------------------------- ids

def test_ids() -> None:
    cases = [
        ("2406.13155", ARXIV, "2406.13155", None),
        ("2406.13155v3", ARXIV, "2406.13155", "v3"),
        ("arxiv:2406.13155", ARXIV, "2406.13155", None),
        ("https://arxiv.org/abs/2406.13155", ARXIV, "2406.13155", None),
        ("https://arxiv.org/pdf/2406.13155v3.pdf", ARXIV, "2406.13155", "v3"),
        ("hep-th/9901001", ARXIV, "hep-th/9901001", None),
        ("10.1038/nature12373", DOI, "10.1038/nature12373", None),
        ("doi:10.1145/3708319", DOI, "10.1145/3708319", None),
        ("https://doi.org/10.1038/nature12373", DOI, "10.1038/nature12373", None),
        ("pmid:12345678", PMID, "12345678", None),
        ("12345678", PMID, "12345678", None),
        ("PMC7654321", PMCID, "PMC7654321", None),
        ("W2741809807", OPENALEX, "W2741809807", None),
        ("https://openalex.org/W2741809807", OPENALEX, "W2741809807", None),
        ("graph neural networks", UNKNOWN, "graph neural networks", None),
    ]
    for raw, kind, value, version in cases:
        parsed = parse_id(raw)
        eq(f"parse_id({raw!r}).kind", parsed.kind, kind)
        eq(f"parse_id({raw!r}).value", parsed.value, value)
        eq(f"parse_id({raw!r}).version", parsed.version, version)

    # Query/fragment must be stripped BEFORE URL matching: the URL pattern is
    # anchored with '$', so a trailing query used to defeat the whole match.
    eq("arxiv url with query", parse_id("https://arxiv.org/abs/2406.13155?context=cs").kind, ARXIV)
    eq(
        "arxiv url with query value",
        parse_id("https://arxiv.org/abs/2406.13155?context=cs").value,
        "2406.13155",
    )
    eq("arxiv url with fragment", parse_id("https://arxiv.org/abs/2406.13155#x").kind, ARXIV)

    eq("legacy slash flattened", parse_id("hep-th/9901001").filesystem_stem, "hep-th__9901001")
    eq(
        "versioned and bare share stem",
        parse_id("2406.13155v3").filesystem_stem,
        parse_id("2406.13155").filesystem_stem,
    )
    eq("versioned property", parse_id("2406.13155v3").versioned, "2406.13155v3")
    check("unknown is not known", not parse_id("free text").is_known)


# ---------------------------------------------------------------- model

def test_model() -> None:
    eq(
        "doi key normalised",
        Paper(title="T", source="s", doi="10.1/X").identity_keys(include_title=False),
        ("doi:10.1/x",),
    )
    eq(
        "title key uses first author only",
        Paper(title="Deep  Learning", source="a", authors=["Smith, J", "Doe, A"]).identity_keys(),
        Paper(title="deep learning", source="b", authors=["Smith, J"]).identity_keys(),
    )
    eq(
        "id fallback",
        Paper(title="", source="zenodo", paper_id="ABC").identity_keys(),
        ("id:zenodo:abc",),
    )

    eq(
        "author string split",
        Paper(title="T", source="s", authors="Alice; Bob and Carol & Dave").authors,
        ["Alice", "Bob", "Carol", "Dave"],
    )
    # 'Family, Given' is ONE author. A bare comma used to split it into two
    # half-names (the comma branch only makes sense when a stronger separator
    # like '; ' shows the string is really a list).
    eq(
        "family-comma author stays whole",
        Paper(title="T", source="s", authors="Zhang, Wei").authors,
        ["Zhang, Wei"],
    )
    eq(
        "comma list with semicolons still splits",
        Paper(title="T", source="s", authors="Zhang, Wei; Li, Ming").authors,
        ["Zhang, Wei", "Li, Ming"],
    )
    eq("citations coerced", Paper(title="T", source="s", citations="42").citations, 42)
    eq("negative citations clamped", Paper(title="T", source="s", citations=-5).citations, 0)
    eq("bool citations rejected", Paper(title="T", source="s", citations=True).citations, 0)

    original = Paper(
        title="T", source="arxiv", paper_id="2406.13155",
        authors=["A", "B"], categories=["cs.LG"], citations=17, extra={"k": "v"},
    )
    restored = Paper.from_dict(original.to_dict())
    eq("round-trip authors", restored.authors, ["A", "B"])
    eq("round-trip categories", restored.categories, ["cs.LG"])
    eq("round-trip extra is mapping", restored.extra, {"k": "v"})
    eq("unknown fields ignored", Paper.from_dict({"title": "T", "source": "s", "zzz": 1}).title, "T")

    parsed = Paper(title="T", source="arxiv", paper_id="2406.13155v2").arxiv_id()
    check("arxiv_id from paper_id", parsed is not None and parsed.value == "2406.13155")
    check(
        "arxiv_id from url",
        Paper(title="T", source="x", url="https://arxiv.org/abs/2406.13155").arxiv_id() is not None,
    )
    check("non-arxiv has no arxiv_id", Paper(title="T", source="pubmed", paper_id="123").arxiv_id() is None)

    a = Paper(title="T", source="arxiv", doi="10.1/x", pdf_url="https://arxiv")
    b = Paper(title="T", source="crossref", doi="10.1/X", pdf_url="https://other")
    result = dedupe([a, b])
    eq("dedupe collapses", len(result), 1)
    eq("dedupe keeps first", result[0].pdf_url, "https://arxiv")


# ---------------------------------------------------------------- ratelimit

def test_ratelimit() -> None:
    clock = FakeClock()
    limiter = RateLimiter(3.0, clock=clock.time, sleep=clock.sleep)

    limiter.run_sync(lambda: None)
    eq("first call no sleep", clock.sleeps, [])

    limiter.run_sync(lambda: None)
    eq("second call full interval", clock.sleeps, [3.0])

    clock.now += 2.0
    limiter.run_sync(lambda: None)
    eq("partial elapsed sleeps remainder", clock.sleeps, [3.0, 1.0])
    check("slot advisory after run", limiter.seconds_until_next_slot() == 3.0)

    # GateTimeout must not run the operation.
    clock2 = FakeClock()
    limiter2 = RateLimiter(1.0, clock=clock2.time, sleep=clock2.sleep)
    ran: list[int] = []
    limiter2._lock.acquire()
    try:
        try:
            limiter2.run_sync(lambda: ran.append(1), timeout=0.01)
            check("gate timeout raised", False, "no exception")
        except GateTimeout:
            check("gate timeout raised", True)
    finally:
        limiter2._lock.release()
    eq("gate timeout did not run operation", ran, [])

    # A timeout must bound the interval sleep too, not just the lock wait.
    # A held-free lock with a 5s interval and timeout=0.1 used to sleep the
    # full 5 seconds and succeed, contradicting the documented contract.
    clock3 = FakeClock()
    limiter4 = RateLimiter(5.0, clock=clock3.time, sleep=clock3.sleep)
    limiter4.run_sync(lambda: None)  # last_started = now
    clock3.now += 0.1
    try:
        limiter4.run_sync(lambda: None, timeout=0.5)
        check("interval timeout raised", False, "no exception")
    except GateTimeout:
        check("interval timeout raised", True)
    # Nothing was consumed: the next slot still owes the full remainder.
    check("interval timeout consumed nothing", limiter4.seconds_until_next_slot() > 4.0)
    # And a budget that fits the remainder succeeds without truncation.
    try:
        limiter4.run_sync(lambda: None, timeout=10.0)
        check("ample timeout acquires", True)
    except GateTimeout:
        check("ample timeout acquires", False, "spurious timeout")
    eq("ample timeout slept the remainder", clock3.sleeps, [4.9])

    def boom():
        raise ValueError("nope")

    limiter3 = RateLimiter(0.0)
    try:
        limiter3.run_sync(boom)
    except ValueError:
        pass
    check("lock released after error", not limiter3._lock.locked())
    limiter3.run_sync(lambda: None)

    settings = Settings.resolve(".")
    registry = RateLimiterRegistry(settings)
    check(
        "same host shares limiter",
        registry.for_url("https://api.crossref.org/works")
        is registry.for_url("https://api.crossref.org/works?x=1"),
    )
    eq("arxiv interval", registry.for_url("https://export.arxiv.org/api").interval, 3.0)
    eq("openalex interval", registry.for_url("https://api.openalex.org/works").interval, 0.2)
    eq("unknown host default", registry.for_url("https://nope.invalid/x").interval, 1.0)

    eq("backoff 0", backoff_delay(0, initial=2.0), 2.0)
    eq("backoff 1", backoff_delay(1, initial=2.0), 4.0)
    eq("backoff capped", backoff_delay(20, initial=2.0, maximum=30.0), 30.0)
    eq("retry-after wins", backoff_delay(0, initial=2.0, retry_after=10.0), 10.0)
    eq("retry-after capped", backoff_delay(0, initial=2.0, maximum=30.0, retry_after=99999.0), 30.0)
    eq("retry-after ignored when smaller", backoff_delay(3, initial=2.0, retry_after=1.0), 16.0)


# ---------------------------------------------------------------- store

def test_store() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "store")

        a = store.put_bytes(b"%PDF-1.4 hello", kind=PDF)
        b = store.put_bytes(b"%PDF-1.4 hello", kind=PDF)
        eq("same bytes same digest", a.digest, b.digest)
        eq("one object stored", store.stats()["objects"], 1)
        eq("sharded path", a.path.parent.name, a.digest[:2])
        found = store.get(a.digest)
        check("get returns bytes", found is not None and found.read_bytes() == b"%PDF-1.4 hello")
        check("get missing is None", store.get("0" * 64) is None)

        streamed = store.put_stream(io.BytesIO(b"%PDF-1.4 hello"), kind=PDF)
        eq("stream matches bytes", streamed.digest, a.digest)

        before = store.stats()["objects"]
        try:
            store.put_stream(io.BytesIO(b"z" * (MAX_ARTIFACT_BYTES + 10)), kind=PDF)
            check("oversized stream rejected", False, "no exception")
        except StoreError:
            check("oversized stream rejected", True)
        eq("failed stream left no object", store.stats()["objects"], before)
        leftovers = [p for p in (store.root / "objects").iterdir() if p.name.startswith(".")]
        eq("no partial files", leftovers, [])

        ident = parse_id("2406.13155")
        store.bind(ident, PDF, a, title="A Paper")
        check("lookup works", store.lookup(ident, PDF) is not None)
        eq("metadata stored", store.lookup_metadata(ident, PDF)["title"], "A Paper")
        check(
            "pinned lookup cannot use an unknown revision",
            store.lookup(parse_id("2406.13155v3"), PDF) is None,
        )
        check("miss returns None", store.lookup(parse_id("2406.99999"), PDF) is None)

        legacy = parse_id("hep-th/9901001")
        store.bind(legacy, PDF, a)
        check("legacy slash id binds", store.lookup(legacy, PDF) is not None)

        # Path traversal must be refused. The old guard used
        # '".." in safe.split(".")', which never fires for a leading "..".
        for hostile in ("../../etc/passwd", "..\\..\\win", "..", "."):
            try:
                store.bind(parse_id(hostile), PDF, a)
                check(f"traversal rejected {hostile!r}", False, "no exception")
            except StoreError:
                check(f"traversal rejected {hostile!r}", True)
            except Exception as exc:  # pragma: no cover
                check(f"traversal rejected {hostile!r}", False, f"wrong error {exc!r}")

        import os

        os.unlink(a.path)
        check("stale index reads as miss", store.lookup(ident, PDF) is None)


# ---------------------------------------------------------------- config

def test_config() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings.resolve(Path(tmp) / "px").ensure()
        check("store dir created", settings.store.is_dir())
        check("cache dir created", settings.cache.is_dir())
        eq("arxiv interval", settings.interval_for("https://export.arxiv.org/api/query"), 3.0)
        eq("bare host interval", settings.interval_for("export.arxiv.org"), 3.0)
        eq("unknown interval", settings.interval_for("https://nope.invalid/x"), 1.0)

    eq("five default sources", len(DEFAULT_SOURCES), 5)
    eq(
        "default source set",
        set(DEFAULT_SOURCES),
        {"arxiv", "openreview", "europepmc", "openalex", "crossref"},
    )
    eq("two opt-in sources", set(OPT_IN_SOURCES), {"core", "zenodo"})
    eq(
        "seven registered sources",
        set(REGISTERED_SOURCES),
        {"arxiv", "openreview", "europepmc", "openalex", "crossref", "core", "zenodo"},
    )
    for dropped in ("acm", "dblp", "hal", "ssrn", "doaj", "base", "citeseerx", "openaire", "google_scholar"):
        check(f"{dropped} dropped", dropped not in REGISTERED_SOURCES)


def main() -> int:
    for name, fn in (
        ("ids", test_ids),
        ("model", test_model),
        ("ratelimit", test_ratelimit),
        ("store", test_store),
        ("config", test_config),
    ):
        try:
            fn()
        except Exception:
            FAILED.append(f"{name}: unexpected exception")
            traceback.print_exc()

    total = PASSED + len(FAILED)
    print(f"\n{'-' * 60}")
    if FAILED:
        print(f"FAILED  {len(FAILED)} of {total}")
        for item in FAILED:
            print(f"  x {item}")
        return 1
    print(f"PASSED  {PASSED} of {total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
