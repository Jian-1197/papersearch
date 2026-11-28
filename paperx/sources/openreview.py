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
from typing import Any, Optional
from urllib.parse import urlparse

import requests

from ..core.model import Paper
from .base import BaseSource

_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_REJECTED_STATUSES = frozenset({"rejected", "withdrawn", "desk_rejected"})
_JOURNAL_VENUE_RE = re.compile(
    r"\b(?:tmlr|jmlr|transactions|journal)\b", re.IGNORECASE
)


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
            body = getattr(response, "text", "") or ""
            if "ChallengeRequiredError" in body:
                raise OpenReviewError(
                    "OpenReview requires interactive challenge verification on this endpoint"
                )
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

    @staticmethod
    def _classify_venue(venue: str, venue_id: str) -> tuple[str, str]:
        """Classify an OpenReview note's acceptance status and publication type."""
        v = (venue or "").strip()
        vid = (venue_id or "").strip()
        combined = f"{v} {vid}".lower()
        if "withdrawn" in combined:
            return "withdrawn", "preprint"
        if "desk reject" in combined or "desk_reject" in combined:
            return "desk_rejected", "preprint"
        if "reject" in combined:
            return "rejected", "preprint"
        if (
            "submitted to" in combined
            or "under review" in combined
            or vid.lower().endswith("/submission")
        ):
            return "submitted", "preprint"
        if v:
            pub_type = "article" if _JOURNAL_VENUE_RE.search(combined) else "inproceedings"
            return "accepted", pub_type
        return "unknown", "misc"

    @staticmethod
    def _paper_year(paper: Paper) -> Optional[int]:
        for text in (
            paper.venue,
            str((paper.extra or {}).get("venue") or ""),
            str((paper.extra or {}).get("venue_id") or ""),
        ):
            match = _YEAR_RE.search(text)
            if match:
                return int(match.group(1))
        if paper.published_date is not None:
            return getattr(paper.published_date, "year", None)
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
        raw_venue = self._value(content, "venue", "")
        venue_str = raw_venue.strip() if isinstance(raw_venue, str) else ""
        raw_venue_id = self._value(content, "venueid", "")
        venue_id_str = raw_venue_id.strip() if isinstance(raw_venue_id, str) else ""
        raw_bibtex = self._value(content, "_bibtex", "")
        bibtex_str = raw_bibtex.strip() if isinstance(raw_bibtex, str) else ""

        venue_status, pub_type = self._classify_venue(venue_str, venue_id_str)
        extra: dict[str, Any] = {
            "venue": venue_str,
            "venue_id": venue_id_str,
            "venue_status": venue_status,
            "pub_type": pub_type,
            "api_version": 2,
        }
        if bibtex_str:
            extra["bibtex"] = bibtex_str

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
            venue=venue_str if venue_status == "accepted" else "",
            source=self.name,
            keywords=[k for k in keywords if isinstance(k, str)] if isinstance(keywords, list) else [],
            extra=extra,
        )

    def get_paper_by_id(self, forum_id: str) -> Optional[Paper]:
        """Look up one public OpenReview paper by its forum id."""
        clean = (forum_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", clean):
            return None
        data = self._get_json("/notes", {"id": clean})
        for note in data["notes"]:
            paper = self._parse_note(note)
            if paper is not None and paper.paper_id == clean:
                return paper
        return None

    # -- search -----------------------------------------------------------

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search up to 1,000 public API v2 papers; at most 1,000 hits scanned.

        By default, explicitly rejected, desk-rejected and withdrawn notes are
        filtered out so CS conference searches return accepted papers and
        active submissions rather than rejected drafts. Pass
        'include_rejected=True' to keep them, or 'accepted_only=True' to keep
        only accepted venues.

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

        include_rejected = bool(kwargs.get("include_rejected", False))
        accepted_only = bool(kwargs.get("accepted_only", False))
        year_filter = kwargs.get("year")
        target_year: Optional[int] = None
        if year_filter is not None and not isinstance(year_filter, bool):
            try:
                target_year = int(year_filter)
            except (TypeError, ValueError):
                target_year = None

        papers: list[Paper] = []
        seen: set[str] = set()
        offset = 0
        strict_filter = accepted_only or target_year is not None
        # When client-side filtering is active (year / accepted_only / rejected
        # notes skipped), pull larger pages and bound the scan so a small
        # '--limit 3 --year 2024' does not trickle through 1,000 notes 3 at a
        # time at 1 req/s.
        scan_cap = 250 if strict_filter else self.MAX_RESULTS
        skipped_by_filter = 0
        while offset < scan_cap:
            remaining = limit - len(papers)
            if strict_filter or skipped_by_filter > 0:
                wanted = max(remaining, 50)
            else:
                wanted = remaining
            page_size = min(self.PAGE_SIZE, wanted, scan_cap - offset)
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

                status = str((paper.extra or {}).get("venue_status") or "")
                if not include_rejected and status in _REJECTED_STATUSES:
                    skipped_by_filter += 1
                    continue
                if accepted_only and status != "accepted":
                    skipped_by_filter += 1
                    continue
                if target_year is not None and self._paper_year(paper) != target_year:
                    skipped_by_filter += 1
                    continue

                papers.append(paper)
                if len(papers) == limit:
                    return papers
            if not notes or len(notes) < page_size:
                return papers
            if page_ids and len(seen) == previous_count:
                raise OpenReviewError("OpenReview pagination did not advance")
            offset += len(notes)
        if strict_filter or skipped_by_filter > 0:
            return papers
        raise OpenReviewError(
            "OpenReview scan limit of 1000 reached before enough public papers were found; "
            "narrow the query"
        )
