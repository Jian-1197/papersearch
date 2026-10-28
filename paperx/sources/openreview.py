"""OpenReview -- anonymous, public-paper-only API v2 connector.

Ported from paper-search-mcp. The upstream file was already the hardened one
(it refuses .netrc credentials, validates note shape, and several checks exist
purely to reject private submissions, reviews and deleted records), so the
parsing logic is kept essentially verbatim.

Changes for this layer:

* imports point at paperx.core; the '.public_pdf' import disappears together
  with download_pdf, which was its only user.
* '_note_id' is gone too -- it only guarded the PDF fetch.
* HTTP failures still raise. Upstream is deliberately strict here and that
  matches the Source contract: "no results" and "cannot ask" are different.

No account, credentials, private submissions, reviews or replies are used.
Search examines at most 1,000 public paper hits in 100-record offset pages.
API v1-only records are outside this connector's scope.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import requests

from ..core.model import Paper
from .base import BaseSource


class _AnonymousAuth(requests.auth.AuthBase):
    def __call__(self, request):
        # An explicit no-op auth object suppresses requests' .netrc lookup,
        # while preserving normal proxy and TLS-certificate configuration.
        request.headers.pop("Authorization", None)
        return request


class OpenReviewError(RuntimeError):
    """The public OpenReview service could not fulfill a request."""


class OpenReviewSearcher(BaseSource):
    """Search public OpenReview API v2 papers."""

    name = "openreview"
    BASE_URL = "https://api2.openreview.net"
    ACCEPT = "application/json"

    PAGE_SIZE = 100
    MAX_RESULTS = 1000

    def __init__(self, *, registry: Any = None, session: Any = None) -> None:
        super().__init__(registry=registry, session=session)
        # Do not pick up .netrc credentials for this anonymous-only connector.
        self.session.auth = _AnonymousAuth()

    # -- HTTP -------------------------------------------------------------

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = self._get_retrying(
                self.BASE_URL + path,
                params=params,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise OpenReviewError("OpenReview request failed (network or timeout)") from None
        if response.status_code in {401, 403}:
            raise OpenReviewError(
                "OpenReview denied anonymous access; private/authenticated content is not supported"
            )
        if response.status_code != 200:
            raise OpenReviewError(f"OpenReview API returned HTTP {response.status_code}")
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise OpenReviewError("OpenReview returned invalid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("notes"), list):
            raise OpenReviewError("OpenReview response is missing its notes array")
        return data

    # -- parsing ----------------------------------------------------------

    @staticmethod
    def _value(content: dict[str, Any], key: str, default: Any = None) -> Any:
        value = content.get(key, default)
        return value.get("value", default) if isinstance(value, dict) else value

    @staticmethod
    def _date(value: Any) -> Any:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        try:
            return datetime.fromtimestamp(value / 1000, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None

    def _parse_note(self, note: dict[str, Any]) -> Paper | None:
        if not isinstance(note, dict):
            raise OpenReviewError("OpenReview returned a malformed note")
        content = note.get("content")
        if not isinstance(content, dict):
            raise OpenReviewError("OpenReview note is missing its content object")

        # Explicitly exclude public reviews/replies, private and deleted records.
        note_id = note.get("id")
        if (
            not isinstance(note_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", note_id)
            or note.get("forum") != note_id
            or note.get("replyto")
            or note.get("ddate")
            or not isinstance(note.get("readers"), list)
            or "everyone" not in note["readers"]
        ):
            return None

        title = self._value(content, "title", "")
        if not isinstance(title, str) or not title.strip():
            return None
        authors = self._value(content, "authors", [])
        abstract = self._value(content, "abstract", "")
        # Top-level announcements are not papers. Public papers must expose at
        # least one paper-specific field in addition to a title.
        pdf = self._value(content, "pdf", "")
        if not authors and not abstract and not pdf:
            return None

        pdf_url = ""
        if isinstance(pdf, str) and pdf:
            parsed = urlparse(pdf)
            if (
                (not parsed.scheme and not parsed.netloc and pdf.startswith("/pdf"))
                or (
                    parsed.scheme == "https"
                    and parsed.hostname in {"openreview.net", "api2.openreview.net"}
                    and not parsed.username
                    and not parsed.password
                    and not parsed.port
                    and parsed.path.startswith("/pdf")
                )
            ):
                pdf_url = f"https://openreview.net/pdf?id={note_id}"

        doi = self._value(content, "doi", "")
        keywords = self._value(content, "keywords", [])
        return Paper(
            paper_id=note_id,
            title=title.strip(),
            authors=[a for a in authors if isinstance(a, str)] if isinstance(authors, list) else [],
            abstract=abstract if isinstance(abstract, str) else "",
            doi=doi if isinstance(doi, str) else "",
            published_date=self._date(note.get("pdate") or note.get("cdate") or note.get("tcdate")),
            updated_date=self._date(note.get("mdate") or note.get("tmdate")),
            pdf_url=pdf_url,
            url=f"https://openreview.net/forum?id={note_id}",
            source=self.name,
            keywords=[k for k in keywords if isinstance(k, str)] if isinstance(keywords, list) else [],
            extra={"venue": self._value(content, "venue", ""), "api_version": 2},
        )

    # -- search -----------------------------------------------------------

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search up to 1,000 public API v2 papers; at most 1,000 hits scanned.

        Raises:
            ValueError: for an out-of-range limit or an empty query.
            OpenReviewError: on HTTP failure, malformed payloads, pagination
                that does not advance, or hitting the scan cap.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 0 <= limit <= self.MAX_RESULTS:
            raise ValueError("OpenReview limit must be an integer from 0 to 1000")
        if not limit:
            return []
        if not isinstance(query, str) or not query.strip():
            raise ValueError("OpenReview query must not be empty")

        papers: list[Paper] = []
        seen: set[str] = set()
        offset = 0
        while offset < self.MAX_RESULTS:
            page_size = min(self.PAGE_SIZE, limit - len(papers), self.MAX_RESULTS - offset)
            data = self._get_json(
                "/notes/search",
                {
                    "term": query,
                    "content": "all",
                    "group": "all",
                    "source": "forum",
                    "limit": page_size,
                    "offset": offset,
                },
            )
            notes = data["notes"]
            previous_count = len(seen)
            page_ids: set[str] = set()
            for note in notes:
                paper = self._parse_note(note)
                if paper is None:
                    continue
                page_ids.add(paper.paper_id)
                if paper.paper_id in seen:
                    continue
                seen.add(paper.paper_id)
                papers.append(paper)
                if len(papers) == limit:
                    return papers
            if not notes or len(notes) < page_size:
                return papers
            if page_ids and len(seen) == previous_count:
                raise OpenReviewError("OpenReview pagination did not advance")
            offset += len(notes)
        raise OpenReviewError(
            "OpenReview scan limit of 1000 reached before enough public papers were found; "
            "narrow the query"
        )
