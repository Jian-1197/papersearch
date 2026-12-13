"""Bounded, one-hop OpenAlex citation lookups.

Ported from paper-search-mcp's 'openalex_relations.py'. That module was already
the best part of the upstream project and is kept essentially intact -- what it
got right is worth spelling out, because a naive version gets each of these
wrong:

* **A work ID, never a title.** Titles are ambiguous; resolving one to a work
  would silently answer about the wrong paper. 'normalize_identifier' accepts a
  DOI or an OpenAlex W-id and refuses everything else.
* **A request and time budget.** 'related_works' cannot run away: at most
  'max_requests' and 'timeout_seconds', both checked *between* and *after*
  requests, so a slow upstream cannot stretch a lookup indefinitely.
* **Redirects are validated, not followed.** OpenAlex normally answers with a
  302 from a DOI to a work URL. Following blindly would let the API send the
  request anywhere; the port re-checks scheme, host, path shape and that no
  credentials ride along.
* **A 404 and an empty relation set are different answers.** The seed lookup
  raising "work not found" is distinct from "this work has no citations", which
  is why 'OpenAlexRelationError' exists separately from a result with
  'total == 0'.

Two changes for this layer:

* requests go through 'searcher._get()' rather than 'searcher.session.get', so
  the shared host gate applies (api.openalex.org is shared with search).
* the direction naming is documented at the call site: see 'EDGE_FOR_DIRECTION'
  in 'openalex.py' -- OpenAlex expresses the filter from the perspective of the
  works being returned, which is the opposite of how a user thinks about it.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests

from ..core.http import (
    QuotaExhausted,
    SourceCooldown,
    classify_rate_limit,
    classify_source_error,
    http_status_kind,
)
from ..core.ids import ARXIV, DOI, OPENALEX, parse_id
from .base import BaseSource


class OpenAlexRelationError(RuntimeError):
    """An upstream failure, distinct from a successful empty relationship set."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "unknown",
        status_code: Optional[int] = None,
        retry_after: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.retry_after = retry_after


def normalize_identifier(identifier: str) -> str:
    """Return 'W123...' or 'doi:10.x/y' from a DOI or OpenAlex work ID.

    Raises:
        ValueError: for anything that is not one of those, including titles.
    """
    if not isinstance(identifier, str):
        raise ValueError("identifier must be a DOI or OpenAlex work ID")
    value = identifier.strip()
    if value.lower().startswith(("https://", "http://")):
        url = urlsplit(value)
        if url.netloc.lower() not in {"doi.org", "dx.doi.org", "openalex.org"}:
            raise ValueError("identifier URL must be from doi.org or openalex.org")
        if url.query or url.fragment:
            raise ValueError("identifier URL must not contain a query or fragment")
        value = unquote(url.path.lstrip("/"))
        if url.netloc.lower() == "openalex.org":
            if not re.fullmatch(r"W\d+", value, re.IGNORECASE):
                raise ValueError("expected an OpenAlex work ID such as W2741809807")
    elif value.lower().startswith("doi:"):
        value = value[4:].strip()
    if re.fullmatch(r"W\d+", value, re.IGNORECASE):
        return value.upper()
    if re.fullmatch(r"10\.\d{4,9}/[^\s\x00-\x1f\x7f]+", value):
        return "doi:" + value.lower()
    raise ValueError("use a DOI or OpenAlex work ID; paper titles are ambiguous")


def normalize_graph_identifier(raw: str) -> tuple[str, str]:
    """Translate a user-supplied identifier into one OpenAlex accepts.

    Returns ``(identifier, note)`` where ``note`` is empty unless an arXiv ID
    was translated to its DataCite DOI. Raises ``ValueError`` for unsupported
    inputs such as free text or PMID/PMCID.
    """
    parsed = parse_id(raw)
    if parsed.kind == ARXIV:
        doi = f"10.48550/arXiv.{parsed.value}"
        return doi, f"arXiv id translated to its DataCite DOI: {doi}"
    if parsed.kind in {DOI, OPENALEX}:
        return parsed.value, ""
    raise ValueError(
        "citation graphs need a DOI or an OpenAlex work ID "
        f"(got {raw!r}); a title is ambiguous, and PMID/PMCID are not "
        "indexed by OpenAlex"
    )


def validate_options(max_results, max_pages, max_requests, timeout_seconds) -> None:
    """Reject out-of-range budgets before any request is made."""
    for name, value, minimum, maximum in (
        ("max_results", max_results, 1, 500),
        ("max_pages", max_pages, 1, 5),
        ("max_requests", max_requests, 2, 8),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
            raise ValueError(f"{name} must be an integer from {minimum} to {maximum}")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or not 0 < timeout_seconds <= 60
    ):
        raise ValueError("timeout_seconds must be greater than 0 and at most 60")


@dataclass
class _Budget:
    """Caps one lookup by request count and wall-clock time."""

    max_requests: int
    seconds: float
    requests_made: int = 0
    deadline: float = field(init=False)

    def __post_init__(self) -> None:
        self.deadline = time.monotonic() + self.seconds

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise OpenAlexRelationError(
                "OpenAlex lookup exceeded its time budget",
                kind="timeout",
            )
        return remaining

    def _validate_redirect(self, url: str, location: str) -> str:
        target = urljoin(url, location)
        parts = urlsplit(target)
        if (
            parts.scheme != "https"
            or parts.netloc != "api.openalex.org"
            or not re.fullmatch(r"/works/W\d+", parts.path)
            or parts.query
            or parts.fragment
        ):
            raise OpenAlexRelationError(
                "OpenAlex returned an unsafe or unsupported redirect",
                kind="network",
            )
        return target

    @staticmethod
    def _raise_for_response_error(searcher: Any, response: requests.Response) -> None:
        if response.status_code == 404:
            raise OpenAlexRelationError(
                "OpenAlex work was not found (HTTP 404)",
                kind="not_found",
                status_code=404,
            )
        if response.status_code == 429:
            quota = classify_rate_limit(response)
            if quota is not None:
                if isinstance(searcher, BaseSource):
                    searcher.record_quota(quota)
                ra = (
                    int(round(quota.reset_in))
                    if quota.reset_in and quota.reset_in > 0
                    else None
                )
                raise OpenAlexRelationError(
                    f"OpenAlex {quota}",
                    kind="quota",
                    status_code=429,
                    retry_after=ra,
                )
        if isinstance(searcher, BaseSource):
            searcher.record_response_health(response)
        raise OpenAlexRelationError(
            f"OpenAlex lookup failed (HTTP {response.status_code}); "
            "check API access, key, or rate/request budget",
            kind=http_status_kind(response.status_code),
            status_code=response.status_code,
        )

    def request_json(self, searcher, url, params=None):
        while True:
            remaining = self.remaining()
            if self.requests_made >= self.max_requests:
                raise OpenAlexRelationError(
                    "OpenAlex lookup exhausted its request budget",
                    kind="budget",
                )
            self.requests_made += 1
            try:
                response = searcher._get(
                    url,
                    params=params,
                    timeout=min(10.0, remaining),
                    allow_redirects=False,
                )
            except (QuotaExhausted, SourceCooldown) as exc:
                info = classify_source_error(exc)
                raise OpenAlexRelationError(
                    f"OpenAlex {exc}",
                    kind=str(info.get("kind") or "unknown"),
                    status_code=429 if isinstance(exc, QuotaExhausted) else info.get("status_code"),
                    retry_after=info.get("retry_after"),
                ) from exc
            except requests.RequestException as exc:
                info = classify_source_error(exc)
                raise OpenAlexRelationError(
                    "OpenAlex lookup failed: network/timeout error",
                    kind=str(info.get("kind") or "network"),
                    status_code=info.get("status_code"),
                ) from exc
            try:
                self.remaining()
                if response.status_code in (301, 302, 307, 308):
                    url = self._validate_redirect(url, response.headers.get("Location", ""))
                    continue
                if response.status_code != 200:
                    self._raise_for_response_error(searcher, response)
                if isinstance(searcher, BaseSource):
                    searcher.record_response_health(response)
                try:
                    data = response.json()
                except ValueError as exc:
                    raise OpenAlexRelationError("OpenAlex returned invalid JSON") from exc
                self.remaining()
                if not isinstance(data, dict):
                    raise OpenAlexRelationError("OpenAlex returned an invalid response object")
                return data
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()


def related_works(
    searcher,
    identifier: str,
    edge: str,
    max_results: int = 10,
    *,
    filter: str = "",
    max_pages: int = 5,
    max_requests: int = 8,
    timeout_seconds: float = 30.0,
) -> dict:
    """Fetch one hop of the citation graph, at most 'max_pages' pages.

    Args:
        searcher: An 'OpenAlexSearcher'; supplies '_get' and '_parse_work'.
        identifier: DOI or OpenAlex work ID. Titles are refused.
        edge: 'cites' (works that cite the seed) or 'cited_by' (works the seed
            cites). Note the direction is expressed from the *returned* works,
            which is the opposite of how a user phrases the question.
        max_results: 1-500.
        filter: Extra OpenAlex filter, ANDed with the relation.
        max_pages: 1-5.
        max_requests: 2-8, including the seed lookup.
        timeout_seconds: total budget for the lookup.

    Raises:
        ValueError: bad identifier, bad edge, or out-of-range options.
        OpenAlexRelationError: the upstream failed, or the budget ran out.
    """
    validate_options(max_results, max_pages, max_requests, timeout_seconds)
    normalized = normalize_identifier(identifier)
    if edge not in {"cites", "cited_by"}:
        raise ValueError("unsupported relationship")
    if not isinstance(filter, str):
        raise ValueError("filter must be a string")

    budget = _Budget(max_requests, timeout_seconds)
    # Same polite-pool parameter as the search path: the seed lookup and every
    # page of the relation query should reach the same pool the user's mailto
    # buys them. Resolved once, before any request is made.
    mailto = (getattr(searcher, "email", "") or "").strip()

    # The seed lookup exists so a DOI can be turned into a W-id before the
    # relation filter is built. It also means a nonexistent work fails loudly
    # here instead of silently returning an empty relationship set.
    seed_params: dict[str, str] = {"select": "id"}
    if mailto:
        seed_params["mailto"] = mailto
    seed = budget.request_json(
        searcher,
        f"{searcher.BASE_URL}/{quote(normalized, safe=':')}",
        seed_params,
    )
    try:
        work_id = normalize_identifier(seed.get("id"))
        if not work_id.startswith("W"):
            raise ValueError("not a work ID")
    except ValueError as exc:
        raise OpenAlexRelationError("OpenAlex seed response has no valid work ID") from exc

    relation_filter = f"{edge}:{work_id}"
    if filter.strip():
        relation_filter += "," + filter.strip()

    page_size = min(max_results, 100)
    papers: list[dict] = []
    seen: set[str] = set()
    scanned = pages = skipped = 0
    total_available = 0
    stop_reason = "complete"

    for page in range(1, max_pages + 1):
        budget.remaining()
        if budget.requests_made >= max_requests:
            stop_reason = "request_budget"
            break
        page_params: dict[str, Any] = {
            "filter": relation_filter,
            "sort": "cited_by_count:desc",
            "per_page": page_size,
            "page": page,
        }
        if mailto:
            page_params["mailto"] = mailto
        data = budget.request_json(
            searcher,
            searcher.BASE_URL,
            page_params,
        )
        results = data.get("results")
        meta = data.get("meta")
        count = meta.get("count") if isinstance(meta, dict) else None
        if (
            not isinstance(results, list)
            or isinstance(count, bool)
            or not isinstance(count, int)
            or count < 0
            or len(results) > page_size
        ):
            raise OpenAlexRelationError("OpenAlex returned an invalid relationship page")

        pages += 1
        total_available = count
        for item in results:
            scanned += 1
            try:
                paper = searcher._parse_work(item)
            except (TypeError, ValueError, AttributeError) as exc:
                raise OpenAlexRelationError("OpenAlex returned a malformed work") from exc
            if paper is None or not paper.paper_id or paper.paper_id in seen:
                skipped += 1
                continue
            seen.add(paper.paper_id)
            papers.append(paper.to_dict())
            if len(papers) == max_results:
                break
        if not results or scanned >= count:
            break
        if len(papers) >= max_results:
            stop_reason = "max_results"
            break
    else:
        stop_reason = "page_budget"

    budget.remaining()
    return {
        "work_id": work_id,
        "direction": "citing" if edge == "cites" else "referenced",
        "papers": papers,
        "total": len(papers),
        "total_available": total_available,
        "truncated": stop_reason != "complete",
        "stop_reason": stop_reason,
        "pages_fetched": pages,
        "requests_made": budget.requests_made,
        "skipped_results": skipped,
    }
