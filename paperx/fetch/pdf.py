"""Fetch a paper's PDF into the store.

Order of preference, and why:

1. **The source's own 'pdf_url'.** Cheapest, and most likely to be the version
   of record. For arXiv it is authoritative; for OpenAlex it is whatever
   location OpenAlex believes is a file.
2. **The OA fallback chain** ('fallback.py'), which tries repositories in the
   order that historically yields the fewest wrong files.

Each candidate is downloaded to a temp file, checked for PDF magic bytes, and
-- when pypdf is installed -- compared by title before anything enters the
store. A candidate that fails either check is discarded and the next is tried,
which is why a fetch returns a report of everything it attempted rather than
just the winner.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Callable, Optional

import requests

from ..core.env import get_env
from ..core.ids import PaperId
from ..core.store import HTML, LATEX, PDF, Artifact, Store
from .download import DownloadResult, download_to_tempfile
from .errors import FetchError, FetchFailed, TitleMismatch
from .fallback import Candidate, candidates_for, resolve_openaire, resolve_unpaywall
from .verify import verify_pdf_title

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Attempt:
    """One candidate we tried, and how it went."""

    url: str
    origin: str
    ok: bool
    reason: str = ""
    size: int = 0


@dataclass(slots=True)
class FetchReport:
    """The outcome of fetching one artifact, including what it cost.

    'artifact' is None on failure; 'attempts' then explains every candidate
    that was rejected, so the CLI can print something better than "failed".
    """

    artifact: Optional[Artifact] = None
    attempts: list[Attempt] = field(default_factory=list)
    cached: bool = False
    #: Extra context when no candidate could even be built (as opposed to
    #: candidates that were tried and rejected).
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.artifact is not None

    @property
    def reason(self) -> str:
        """A one-line summary suitable for a CLI error message."""
        if self.ok:
            return "ok"
        if not self.attempts:
            base = "no retrievable copy found"
            return f"{base} ({'; '.join(self.notes)})" if self.notes else base
        return "; ".join(f"{a.origin}: {a.reason}" for a in self.attempts)


def fetch_pdf(
    identifier: PaperId,
    *,
    store: Store,
    session: Optional[requests.Session] = None,
    paper=None,
    extra_urls: Optional[list[Candidate]] = None,
    deadline: float = 120.0,
    allow_title_check: bool = True,
    use_cache: bool = True,
    sleep: Optional[Callable[[float], None]] = None,
    registry=None,
) -> FetchReport:
    """Retrieve a PDF for 'identifier' and put it in the store.

    Args:
        identifier: Parsed identifier; also the cache key.
        store: Where the artifact lands.
        session: Shared requests session (recommended for connection reuse).
        paper: Optional 'core.model.Paper' carrying a better title/pdf_url.
        extra_urls: Additional candidates to try before the fallback chain.
        deadline: Total seconds per candidate transfer.
        allow_title_check: Disable to accept the first file that is a valid PDF.
        use_cache: Consult the store's index before any network access.
        sleep: Indirection for tests.
        registry: Optional RateLimiterRegistry. When given, every network
            request (resolver lookups and candidate downloads alike) is paced
            by the shared per-host gate, the same one the search layer uses.
            None keeps the historical ungated behaviour.

    Returns:
        FetchReport. A missing copy is reported, not raised: "no OA version
        exists" is an answer about the corpus, and the CLI exits 0 on it.
    """
    report = FetchReport()

    if use_cache:
        cached = store.lookup(identifier, PDF)
        if cached is not None:
            report.artifact = cached
            report.cached = True
            return report

    session = session or requests.Session()
    candidates = _candidates(identifier, paper, extra_urls)
    title = (getattr(paper, "title", "") or "") if paper is not None else ""
    if not title and allow_title_check:
        # 'paperx fetch <arxiv-id>' runs without a Paper, so the requested
        # title was empty and the wrong-file protection never fired. The store
        # index often already knows the title (a latex/html fetch binds it,
        # and every successful PDF bind records what it downloaded); using it
        # restores the TitleMismatch guard on the main fetch path.
        for kind in (LATEX, HTML, PDF):
            stored = store.lookup_metadata(identifier, kind).get("title")
            if stored:
                title = str(stored)
                break

    # A DOI has no derivable URL: the OA copies live in repositories that have
    # to be asked. Resolvers are consulted only when nothing so far can serve
    # this identifier, so a working arXiv link never pays for an extra lookup.
    resolver_note = ""
    if not candidates and identifier.kind == "doi":
        email = get_env("UNPAYWALL_EMAIL", "")
        for candidate in _resolve_doi(session, identifier, email=email, registry=registry):
            candidates.append(candidate)
        if not candidates:
            # 'no retrievable copy' and 'we never asked the one service that
            # might have had it' are very different answers, and the second is
            # fixable by the user. Saying nothing here made a missing contact
            # address look like a paywall.
            if not email:
                resolver_note = (
                    "Unpaywall was not queried because no contact address is "
                    "configured; set one with 'paperx config set email you@example.org'"
                )
            else:
                resolver_note = (
                    "OpenAIRE and Unpaywall were queried and returned no open copy"
                )

    if not candidates:
        # Nothing to try at all: distinguish "we asked everyone and got nothing"
        # from "we never asked the one service that could have answered".
        logger.info("no PDF candidates for %s", identifier)
        report.notes = [resolver_note] if resolver_note else []
        return report

    for candidate in candidates:
        attempt = Attempt(url=candidate.url, origin=candidate.origin, ok=False)
        report.attempts.append(attempt)
        try:
            artifact = _download_one(
                session,
                candidate,
                store=store,
                deadline=deadline,
                allow_title_check=allow_title_check,
                title=title,
                sleep=sleep,
                registry=registry,
            )
        except (FetchFailed, FetchError) as exc:
            attempt.reason = str(exc)
            logger.debug("candidate %s rejected: %s", candidate.url, exc)
            continue

        attempt.ok = True
        attempt.size = artifact.size
        report.artifact = artifact
        return report

    return report


def _resolve_doi(session: requests.Session, identifier, *, email: str, registry=None) -> list[Candidate]:
    """Ask the OA resolvers for repository copies of a DOI.

    Failure of any resolver is not fatal: an unreachable Unpaywall simply
    contributes no candidates, and the report will say the chain found nothing.
    """
    resolved: list[Candidate] = []
    for candidate in resolve_openaire(session, identifier, registry=registry):
        resolved.append(candidate)
    for candidate in resolve_unpaywall(session, identifier, email=email, registry=registry):
        resolved.append(candidate)
    if not resolved:
        logger.debug("no OA resolver produced a candidate for %s", identifier)
    return resolved


def _download_one(
    session: requests.Session,
    candidate: Candidate,
    *,
    store: Store,
    deadline: float,
    allow_title_check: bool,
    title: str,
    sleep: Optional[Callable[[float], None]],
    registry=None,
) -> Artifact:
    """Download, validate and store one candidate. Returns the store Artifact."""
    download_kwargs = {"deadline": deadline}
    if sleep is not None:
        download_kwargs["sleep"] = sleep
    if registry is not None:
        # Per-candidate URL: the chain mixes hosts (arxiv.org, europepmc.org,
        # repositories...), and each host must be paced against itself.
        download_kwargs["limiter"] = registry.for_url(candidate.url)

    # Stage inside the store's object tree: 'os.replace' across filesystems is
    # a copy, which would defeat the atomic-swap guarantee.
    staging = store.root / "objects"

    result: DownloadResult = download_to_tempfile(
        session,
        candidate.url,
        dest_dir=staging,
        headers=candidate.headers or None,
        **download_kwargs,
    )

    try:
        if allow_title_check and title:
            verdict = verify_pdf_title(result.path, title)
            if verdict is False:
                raise TitleMismatch(
                    f"downloaded PDF does not match the requested title "
                    f"(served by {candidate.origin})",
                    url=candidate.url,
                )
        bound_title = title
        if not bound_title:
            # No expected title was known, so nothing was verified. Record
            # what this file says it is: a later '--force' refetch can then
            # check a newly served file against it, which is the only guard
            # against an aggregator silently swapping the bytes.
            from .verify import _read_title_from_pdf

            try:
                bound_title = _read_title_from_pdf(result.path)
            except Exception:
                bound_title = ""

        with open(result.path, "rb") as handle:
            artifact = store.put_stream(handle, kind=PDF)
    finally:
        # put_stream has copied the bytes by now; the staging file is spent
        # whether or not validation succeeded.
        try:
            os.unlink(result.path)
        except OSError:
            pass

    store.bind(
        candidate.identifier,
        PDF,
        artifact,
        source=candidate.origin,
        url=candidate.url,
        title=bound_title,
    )
    return artifact


def _candidates(
    identifier: PaperId,
    paper,
    extra_urls: Optional[list[Candidate]],
) -> list[Candidate]:
    """Assemble the ordered, de-duplicated candidate list for this identifier."""
    ordered: list[Candidate] = []
    seen: set[str] = set()

    def add(candidate: Candidate) -> None:
        if candidate.url and candidate.url not in seen:
            seen.add(candidate.url)
            ordered.append(candidate)

    if paper is not None and getattr(paper, "pdf_url", ""):
        # OpenAlex marks an 'oa_url' that is frequently a landing page; the
        # search layer records that as extra["pdf_is_direct"] = False.
        extra = getattr(paper, "extra", {}) or {}
        if extra.get("pdf_is_direct", True):
            add(
                Candidate(
                    url=paper.pdf_url,
                    origin=getattr(paper, "source", "source"),
                    identifier=identifier,
                )
            )

    for candidate in extra_urls or []:
        add(candidate)

    for candidate in candidates_for(identifier, paper=paper):
        add(candidate)

    return ordered
