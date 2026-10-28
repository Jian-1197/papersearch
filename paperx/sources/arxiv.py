"""arXiv -- the source with the strictest usage policy and the longest history.

Ported from paper-search-mcp. What changed:

* the class-level 'Lock' plus _pace_locked (a hard-coded 3 s sleep) is gone.
  arXiv's terms cap us at one request per 3 s, and core.config already encodes
  that as 'export.arxiv.org': 3.0 -- so the limiter is fetched from the shared
  registry instead of being reinvented per class.
* the retry loop no longer holds that lock while sleeping. Holding a host gate
  across a backoff would block every other user of export.arxiv.org for the
  duration of the wait, for no benefit.
* download_pdf / read_paper / _pdf_path are gone. PDF retrieval, its 100 MiB
  cap, the %PDF- magic check and the atomic rename all belong to the fetch
  layer, which has to do them for every source, not just this one.

What was kept verbatim, because it is hard-won:

* '_is_usable_406_feed' -- arXiv answers rate-limited or hostile clients with
  HTTP 406 while still returning a perfectly good Atom feed. Accepting any 406
  would hide a real error; rejecting all of them throws away valid results.
  The upstream check verifies feed identity, opensearch total, every entry id
  and shape, and that each entry can actually be consumed.
* '_is_soft_rate_limit' -- arXiv also signals throttling with a 200 whose body
  is the literal text "Rate exceeded.".
* '_build_search_query' -- plain prose gets quoted, structured queries
  (ti:, au:, AND/OR/ANDNOT) pass through untouched.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any
from xml.etree import ElementTree

import feedparser
import requests

from ..core.ids import extract_doi
from ..core.model import Paper
from .base import BaseSource

logger = logging.getLogger(__name__)

_ATOM_FEED_TAG = "{http://www.w3.org/2005/Atom}feed"
_ENTRY_ID_RE = re.compile(
    r"https?://arxiv\.org/abs/(?:[0-9]{4}\.[0-9]{4,5}|"
    r"[a-z-]+(?:\.[A-Z]{2})?/[0-9]{7})(?:v[0-9]+)?"
)
_FEED_ID_RE = re.compile(r"https?://arxiv\.org/api/[^\s]+")


class ArxivSearcher(BaseSource):
    """Search arXiv through its Atom API."""

    name = "arxiv"
    BASE_URL = "https://export.arxiv.org/api/query"
    ACCEPT = "application/atom+xml, application/xml;q=0.9, */*;q=0.8"

    MAX_ATTEMPTS = 3
    RETRYABLE_STATUS_CODES = frozenset((429, 500, 502, 503, 504))
    #: Seconds to wait before attempt n+1, and the longer pause arXiv asks for
    #: when it says "Rate exceeded.".
    RETRY_DELAY = 1.5
    SOFT_LIMIT_DELAY = 5.0
    MAX_RESULTS_PER_REQUEST = 2000

    _FIELD_PREFIX_RE = re.compile(
        r"(?:^|\s)(ti|au|abs|co|jr|cat|rn|id|all):",
        re.IGNORECASE,
    )
    _BOOLEAN_OP_RE = re.compile(r"(?:^|\s)(AND|OR|ANDNOT)(?:\s|$)")

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search arXiv.

        Args:
            query: Free text, or arXiv's structured syntax.
            limit: Maximum records to return.
            **kwargs: 'sort_by' ('relevance' | 'lastUpdatedDate' |
                'submittedDate') and 'sort_order' ('ascending' | 'descending').

        Raises:
            requests.RequestException: when no usable response was obtained.
        """
        params = {
            "search_query": self._build_search_query(query),
            "max_results": max(1, min(int(limit), self.MAX_RESULTS_PER_REQUEST)),
            "sortBy": kwargs.get("sort_by", "relevance"),
            "sortOrder": kwargs.get("sort_order", "descending"),
        }
        response = self._request_with_retries(params)

        feed = feedparser.parse(response.content)
        papers: list[Paper] = []
        for entry in feed.entries:
            try:
                papers.append(self._paper_from_entry(entry))
            except Exception as exc:
                logger.warning("Error parsing arXiv entry: %s", exc)
                continue
            if len(papers) >= limit:
                break
        return papers

    # -- request path -----------------------------------------------------

    def _request_with_retries(self, params: dict[str, Any]) -> requests.Response:
        """Issue one paced, retried arXiv request sequence.

        Pacing is the shared host gate's job, so this method only decides
        *when to try again* -- the sleeps happen outside the gate.
        """
        response: requests.Response | None = None
        saw_unusable_406 = False

        for attempt in range(self.MAX_ATTEMPTS):
            try:
                response = self._get(params=params)
            except requests.RequestException as exc:
                response = None
                logger.warning("arXiv request failed (attempt %s/%s): %s",
                               attempt + 1, self.MAX_ATTEMPTS, exc)
                if attempt < self.MAX_ATTEMPTS - 1:
                    self.sleep((attempt + 1) * self.RETRY_DELAY)
                continue

            if response.status_code == 200:
                if not self._is_soft_rate_limit(response):
                    return response
                if attempt < self.MAX_ATTEMPTS - 1:
                    self.sleep((attempt + 1) * self.SOFT_LIMIT_DELAY)
                    continue
                raise requests.RequestException(
                    "arxiv rate-limited: 'Rate exceeded.' body persisted "
                    f"across {self.MAX_ATTEMPTS} attempts"
                )

            if response.status_code == 406:
                if self._is_usable_406_feed(response):
                    return response
                saw_unusable_406 = True
                if attempt < self.MAX_ATTEMPTS - 1:
                    self.sleep((attempt + 1) * self.RETRY_DELAY)
                continue

            if response.status_code in self.RETRYABLE_STATUS_CODES:
                if attempt < self.MAX_ATTEMPTS - 1:
                    self.sleep((attempt + 1) * self.RETRY_DELAY)
                    continue
                if response.status_code == 429:
                    raise requests.RequestException(
                        "arxiv rate-limited: HTTP 429 persisted "
                        f"across {self.MAX_ATTEMPTS} attempts"
                    )
            break

        if saw_unusable_406:
            raise requests.RequestException(
                "arxiv search failed: HTTP 406 without a usable arXiv Atom feed; "
                f"no successful response within {self.MAX_ATTEMPTS} attempts"
            )
        if response is None:
            raise requests.RequestException(
                f"arxiv search failed: no response after {self.MAX_ATTEMPTS} attempts"
            )
        raise requests.RequestException(
            f"arxiv search failed: HTTP {response.status_code}"
        )

    @staticmethod
    def _is_soft_rate_limit(response: requests.Response) -> bool:
        """Detect arXiv's HTTP-200 '"Rate exceeded."' response."""
        body_head = (response.content or b"")[:64]
        if isinstance(body_head, str):
            body_head = body_head.encode("utf-8", errors="ignore")
        return body_head.strip().lower().startswith(b"rate exceeded")

    @classmethod
    def _is_usable_406_feed(cls, response: requests.Response) -> bool:
        """Only recover nonempty, well-formed arXiv results behind a bad status.

        feedparser tolerates malformed XML and plain HTML, so "it parsed" is
        not evidence of success. Empty feeds and arXiv API error entries must
        not be mistaken for a 406 that actually worked.
        """
        try:
            root = ElementTree.fromstring(response.content)
            if root.tag != _ATOM_FEED_TAG:
                return False
            feed = feedparser.parse(response.content)
            if feed.bozo or feed.version != "atom10" or not feed.entries:
                return False
            if not _FEED_ID_RE.fullmatch(feed.feed.get("id", "")):
                return False
            total = int(feed.feed.get("opensearch_totalresults", "0"))
            if total < len(feed.entries):
                return False
            for entry in feed.entries:
                if not _ENTRY_ID_RE.fullmatch(entry.get("id", "")):
                    return False
                if not all(entry.get(field, "").strip() for field in ("title", "summary")):
                    return False
                if not entry.get("authors") or not entry.get("tags"):
                    return False
                cls._paper_from_entry(entry)
            return True
        except (ElementTree.ParseError, ValueError, TypeError, AttributeError, KeyError):
            return False

    @classmethod
    def _build_search_query(cls, query: str) -> str:
        """Quote plain phrases while preserving arXiv's structured syntax."""
        normalized = " ".join((query or "").split())
        if (
            '"' in normalized
            or cls._FIELD_PREFIX_RE.search(normalized)
            or cls._BOOLEAN_OP_RE.search(normalized)
        ):
            return normalized
        if re.search(r"\s", normalized):
            return 'all:"' + normalized + '"'
        return f"all:{normalized}"

    # -- parsing ----------------------------------------------------------

    @staticmethod
    def _paper_from_entry(entry: Any) -> Paper:
        authors = [author.get("name", "") for author in entry.get("authors", []) if author.get("name")]
        published = datetime.strptime(entry["published"], "%Y-%m-%dT%H:%M:%SZ")
        updated = datetime.strptime(entry["updated"], "%Y-%m-%dT%H:%M:%SZ")
        pdf_url = next(
            (link.href for link in entry.get("links", []) if link.get("type") == "application/pdf"),
            "",
        )

        doi = entry.get("doi", "") or extract_doi(entry.get("summary", "")) or extract_doi(entry.get("id", ""))
        for link in entry.get("links", []):
            if link.get("title") == "doi":
                doi = doi or extract_doi(link.get("href", ""))

        return Paper(
            # Legacy identifiers carry the category (hep-th/9901001); keeping
            # the slash here is correct -- flattening happens at write time via
            # PaperId.filesystem_stem.
            paper_id=entry["id"].split("/abs/", 1)[-1],
            title=entry.get("title", ""),
            authors=authors,
            abstract=entry.get("summary", ""),
            url=entry.get("id", ""),
            pdf_url=pdf_url,
            published_date=published,
            updated_date=updated,
            source="arxiv",
            categories=[tag.get("term", "") for tag in entry.get("tags", []) if tag.get("term")],
            keywords=[],
            doi=doi,
        )
