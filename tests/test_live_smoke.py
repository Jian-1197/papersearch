"""Opt-in live network smoke tests for real API recall."""

from __future__ import annotations

import os
import re
import time
import warnings
from typing import Any, Optional
from uuid import uuid4

import pytest
import requests

from paperx.core.http import QuotaExhausted, SourceCooldown
from paperx.core.quota import format_quota_wait
from paperx.sources.arxiv import ArxivSearcher
from paperx.sources.crossref import CrossRefSearcher
from paperx.sources.europepmc import EuropePMCSearcher
from paperx.sources.zenodo import ZenodoSearcher

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("PAPERX_LIVE_TESTS") != "1",
        reason="set PAPERX_LIVE_TESTS=1 to run live network smoke tests",
    ),
]

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s*(\d{3})\b", re.IGNORECASE)
_ENVIRONMENT_HTTP_STATUSES = frozenset({403, 429})
_SKIP_CACHE_KEY = "paperx/live_smoke_skips"
_WARN_SKIP_STREAK = 5
_WARN_SKIP_AGE_SECONDS = 86400.0


def _extract_http_status(exc: BaseException) -> Optional[int]:
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    direct_code = getattr(exc, "status_code", None)
    if isinstance(direct_code, int) and not isinstance(direct_code, bool):
        return direct_code
    match = _HTTP_STATUS_RE.search(str(exc))
    if match:
        return int(match.group(1))
    return None


def _is_environment_outage(exc: BaseException) -> bool:
    """Only treat 403/429/5xx, transport/timeouts, and quota exhaustion as outages.

    Other 4xx codes (such as 400 Bad Request or 404 Not Found) and JSON decode
    errors point to broken query construction or client regressions and must fail.
    """
    if isinstance(exc, QuotaExhausted):
        return True
    if isinstance(exc, SourceCooldown):
        code = _extract_http_status(exc)
        return code is None or code in _ENVIRONMENT_HTTP_STATUSES or 500 <= code < 600
    if isinstance(exc, requests.RequestException):
        if isinstance(exc, ValueError):
            return False
        code = _extract_http_status(exc)
        if code is not None:
            return code in _ENVIRONMENT_HTTP_STATUSES or 500 <= code < 600
        return True
    return False


def _probe(searcher: Any, label: str, *, query: str = "quantum") -> str:
    """Return a skip reason when an upstream API is unreachable, else ''.

    Raises non-outage errors (e.g. HTTP 400 query errors, parse errors) so real
    regressions fail loudly instead of silently skipping.
    """
    try:
        searcher.search(query, limit=1)
    except (requests.RequestException, QuotaExhausted, SourceCooldown) as exc:
        if _is_environment_outage(exc):
            return f"{label} unreachable: {exc}"
        raise
    return ""


def _read_skip_state(cache: Any) -> dict[str, dict[str, Any]]:
    if cache is None:
        return {}
    raw = cache.get(_SKIP_CACHE_KEY, {})
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _record_skip_streak(
    cache: Any,
    label: str,
    *,
    now: Optional[float] = None,
) -> tuple[int, float]:
    ts = time.time() if now is None else float(now)
    state = _read_skip_state(cache)
    prev = state.get(label) or {}
    prev_count = prev.get("count")
    count = (
        int(prev_count) + 1
        if isinstance(prev_count, int) and not isinstance(prev_count, bool) and prev_count >= 1
        else 1
    )
    first_raw = prev.get("first_skipped_at")
    first_at = (
        float(first_raw)
        if isinstance(first_raw, (int, float))
        and not isinstance(first_raw, bool)
        and count > 1
        else ts
    )
    elapsed = max(0.0, ts - first_at)
    state[label] = {
        "count": count,
        "first_skipped_at": round(first_at, 3),
        "last_skipped_at": round(ts, 3),
    }
    if cache is not None:
        cache.set(_SKIP_CACHE_KEY, state)
    return count, elapsed


def _clear_skip_streak(cache: Any, label: str) -> None:
    if cache is None:
        return
    state = _read_skip_state(cache)
    if label in state:
        del state[label]
        cache.set(_SKIP_CACHE_KEY, state)


def _max_skip_streak_limit() -> Optional[int]:
    raw = (os.environ.get("PAPERX_LIVE_MAX_SKIP_STREAK") or "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val > 0 else None


def _ensure_reachable(
    searcher: Any,
    label: str,
    *,
    query: str = "quantum",
    cache: Any = None,
    now: Optional[float] = None,
) -> None:
    reason = _probe(searcher, label, query=query)
    if not reason:
        _clear_skip_streak(cache, label)
        return

    count, elapsed = _record_skip_streak(cache, label, now=now)
    streak_detail = f"skip #{count}"
    if elapsed >= 60.0:
        streak_detail += f", {format_quota_wait(elapsed)} elapsed"
    full_reason = f"{reason} ({streak_detail})"

    if count >= _WARN_SKIP_STREAK or elapsed >= _WARN_SKIP_AGE_SECONDS:
        warnings.warn(
            f"{label} live tests skipped {count} consecutive runs "
            f"({format_quota_wait(max(1.0, elapsed))} elapsed): {reason}",
            UserWarning,
            stacklevel=2,
        )

    max_skips = _max_skip_streak_limit()
    if max_skips is not None and count >= max_skips:
        pytest.fail(
            f"{label} live tests skipped {count} consecutive runs "
            f"(limit PAPERX_LIVE_MAX_SKIP_STREAK={max_skips}): {reason}"
        )

    pytest.skip(full_reason)


@pytest.fixture(scope="module")
def _require_arxiv(request: pytest.FixtureRequest) -> None:
    # Structured unique term misses Fastly CDN cache so origin 403s are detected
    # in one lightweight request rather than masked by a cached 'quantum' hit.
    _ensure_reachable(
        ArxivSearcher(),
        "arXiv API",
        query=f"all:paperxprobe{uuid4().hex[:8]}",
        cache=getattr(request.config, "cache", None),
    )


@pytest.fixture(scope="module")
def _require_europepmc(request: pytest.FixtureRequest) -> None:
    _ensure_reachable(
        EuropePMCSearcher(),
        "Europe PMC",
        cache=getattr(request.config, "cache", None),
    )


@pytest.fixture(scope="module")
def _require_crossref(request: pytest.FixtureRequest) -> None:
    _ensure_reachable(
        CrossRefSearcher(),
        "Crossref",
        cache=getattr(request.config, "cache", None),
    )


@pytest.fixture(scope="module")
def _require_zenodo(request: pytest.FixtureRequest) -> None:
    _ensure_reachable(
        ZenodoSearcher(),
        "Zenodo",
        cache=getattr(request.config, "cache", None),
    )


@pytest.mark.usefixtures("_require_arxiv")
def test_live_arxiv_exact_title_in_top3():
    hits = ArxivSearcher().search("attention is all you need", limit=3)
    ids = [(paper.paper_id or "") for paper in hits]
    assert any(pid.startswith("1706.03762") for pid in ids), (
        f"expected 1706.03762 within top-3, got {ids}"
    )


@pytest.mark.usefixtures("_require_arxiv")
def test_live_arxiv_benchmark_queries_return_something():
    """Natural-language benchmark queries should return at least one relevant hit."""
    searcher = ArxivSearcher()
    topics = (
        "attention is all you need",
        "a survey of graph neural networks",
        "the impact of climate change on agriculture",
        "contrastive learning for self-supervised representation",
        "large language models for code generation",
        "image segmentation with deep learning",
        "graph neural networks",
        "segment anything medical",
    )
    for topic in topics:
        hits = searcher.search(topic, limit=5)
        assert len(hits) >= 1, f"no live arXiv hits for {topic!r}"


@pytest.mark.usefixtures("_require_arxiv")
def test_live_arxiv_nonsense_query_returns_no_noise():
    """Nonexistent queries must return empty rather than OR-padded noise."""
    searcher = ArxivSearcher()
    for nonsense in (
        "zzzqqq nonexistent phrase test",
        "blockchain quantum teleportation for coffee brewing",
    ):
        hits = searcher.search(nonsense, limit=5)
        assert len(hits) == 0, (
            f"nonsense query {nonsense!r} returned {len(hits)} papers: "
            f"{[h.title for h in hits]}"
        )


@pytest.mark.usefixtures("_require_europepmc")
def test_live_europepmc_single_source_search():
    searcher = EuropePMCSearcher()
    hits = searcher.search("graph neural networks", limit=5)
    assert len(hits) > 0
    assert all(paper.title for paper in hits)


@pytest.mark.usefixtures("_require_crossref")
def test_live_crossref_overfetch_fills_small_limit():
    hits = CrossRefSearcher().search("transformer attention", limit=3)
    assert len(hits) == 3
    assert all(paper.title for paper in hits)


@pytest.mark.usefixtures("_require_zenodo")
def test_live_zenodo_large_limit_clamps_without_400():
    hits = ZenodoSearcher().search("graphene", limit=26)
    assert 0 < len(hits) <= 25
