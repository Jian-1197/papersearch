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
from ..core.ids import ARXIV, DOI, PaperId, canonicalize_arxiv_alias, parse_doi, parse_id
from ..core.quota import QuotaCache
from ..core.store import HTML, LATEX, PDF, Artifact, Store
from .download import DownloadResult, create_session, download_to_tempfile
from .errors import FetchError, FetchFailed, NotAPdf, NotAvailable, TitleMismatch
from .fallback import (
    Candidate,
    ResolverIssue,
    candidates_for,
    resolve_core,
    resolve_europepmc,
    resolve_openaire,
    resolve_unpaywall,
    resolver_chain,
)
from .verify import verify_pdf_title

logger = logging.getLogger(__name__)

_CORPUS_MISS_KINDS = frozenset({"not_available", "not_a_pdf", "title_mismatch"})


@dataclass(slots=True)
class Attempt:
    """One candidate we tried, and how it went."""

    url: str
    origin: str
    ok: bool
    reason: str = ""
    size: int = 0
    error_kind: str = ""
    status: Optional[int] = None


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
    issues: list[ResolverIssue] = field(default_factory=list)
    queried_resolvers: int = 0
    has_oa_candidates: bool = False

    @property
    def ok(self) -> bool:
        return self.artifact is not None

    def _failure(self) -> tuple[str, Optional[int]]:
        """Choose a single cause so the status always refers to the reported error."""
        if self.ok:
            return "", None
        if self.issues:
            issue = self.issues[0]
            return issue.kind or "unknown", issue.status_code

        first_status = None
        for attempt in self.attempts:
            if attempt.ok:
                continue
            first_status = first_status or attempt.status
            kind = attempt.error_kind or "unknown"
            if kind in _CORPUS_MISS_KINDS:
                continue
            # A publisher block counts as a paywall only with clean OA confirmation.
            if (
                kind == "http_4xx"
                and attempt.status in {401, 403}
                and attempt.origin != "arxiv"
                and self.queried_resolvers > 0
                and not self.has_oa_candidates
            ):
                continue
            return kind, attempt.status
        return "not_available", first_status

    @property
    def error_kind(self) -> str:
        return self._failure()[0]

    @property
    def error_status(self) -> Optional[int]:
        return self._failure()[1]

    @property
    def reason(self) -> str:
        """Report both resolver and transfer failures in priority order."""
        if self.ok:
            return "ok"
        messages = [issue.format() for issue in self.issues]
        messages.extend(f"{a.origin}: {a.reason}" for a in self.attempts if not a.ok)
        messages.extend(self.notes)
        detail = "; ".join(dict.fromkeys(messages))
        if self.attempts:
            return detail
        return f"no retrievable copy found ({detail})" if detail else "no retrievable copy found"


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
    deep: bool = False,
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
    raw_identifier = identifier
    identifier = canonicalize_arxiv_alias(identifier)

    if use_cache:
        cached = store.lookup(identifier, PDF)
        if cached is not None:
            report.artifact = cached
            report.cached = True
            return report

    own_session = session is None
    session = session or create_session()
    quota_cache = QuotaCache() if own_session else None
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

    def try_candidates(batch: list[Candidate], seen_urls: set[str]) -> Optional[Artifact]:
        for candidate in batch:
            if not candidate.url or candidate.url in seen_urls:
                continue
            seen_urls.add(candidate.url)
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
            except NotAvailable as exc:
                attempt.reason = str(exc)
                attempt.error_kind = exc.kind or "not_available"
                attempt.status = exc.status
                logger.debug("candidate %s not available: %s", candidate.url, exc)
                continue
            except (NotAPdf, TitleMismatch) as exc:
                attempt.reason = str(exc)
                attempt.error_kind = exc.kind or (
                    "not_a_pdf" if isinstance(exc, NotAPdf) else "title_mismatch"
                )
                attempt.status = exc.status
                logger.debug("candidate %s rejected: %s", candidate.url, exc)
                continue
            except (FetchFailed, FetchError) as exc:
                attempt.reason = str(exc)
                attempt.error_kind = exc.kind or "unknown"
                attempt.status = exc.status
                logger.debug("candidate %s failed: %s", candidate.url, exc)
                continue

            attempt.ok = True
            attempt.size = artifact.size
            report.artifact = artifact
            return artifact
        return None

    seen_urls: set[str] = set()
    if candidates and try_candidates(candidates, seen_urls) is not None:
        return report

    # A DOI (including an alias like 10.48550/arXiv.* when direct arXiv PDF
    # fails, or a DOI whose direct/metadata pdf_url failed) has OA copies in
    # repositories that have to be asked. Resolvers are consulted lazily
    # stage-by-stage, stopping as soon as one stage yields a valid PDF.
    fallback_doi_id = _fallback_doi_for(raw_identifier, identifier, paper)
    if fallback_doi_id is not None:
        email = get_env("UNPAYWALL_EMAIL", "")
        core_api_key = get_env("CORE_API_KEY", "")
        stage_issues: list[ResolverIssue] = []
        for stage in resolver_chain(deep=deep):
            if stage == "unpaywall" and not email:
                continue
            report.queried_resolvers += 1
            stage_candidates = _resolve_for_stage(
                stage,
                session,
                fallback_doi_id,
                email=email,
                core_api_key=core_api_key,
                registry=registry,
                issues=stage_issues,
                sleep=sleep,
                quota_cache=quota_cache,
            )
            if stage_candidates:
                report.has_oa_candidates = True
            if fallback_doi_id != identifier:
                stage_candidates = [
                    Candidate(
                        url=c.url,
                        origin=c.origin,
                        identifier=identifier,
                        headers=c.headers,
                    )
                    for c in stage_candidates
                ]
            if stage_candidates and try_candidates(stage_candidates, seen_urls) is not None:
                return report

        if stage_issues:
            report.issues.extend(stage_issues)
            report.notes.extend(issue.format() for issue in stage_issues)

        if not report.has_oa_candidates and not stage_issues:
            # 'no retrievable copy' and 'we never asked the one service that
            # might have had it' are very different answers, and the second is
            # fixable by the user. Saying nothing here made a missing contact
            # address look like a paywall.
            if not email:
                if deep:
                    report.notes.append(
                        "CORE, Europe PMC and OpenAIRE returned no open copy; "
                        "Unpaywall was not queried because no contact address is "
                        "configured; set one with 'paperx config set email you@example.org'"
                    )
                else:
                    report.notes.append(
                        "Unpaywall was not queried because no contact address is "
                        "configured; set one with 'paperx config set email you@example.org'"
                    )
            elif deep:
                report.notes.append(
                    "Unpaywall, CORE, Europe PMC and OpenAIRE were queried and returned no open copy"
                )
            else:
                report.notes.append(
                    "Unpaywall was queried and returned no open copy "
                    "(pass --deep to check CORE, Europe PMC and OpenAIRE)"
                )
            if not report.attempts:
                logger.info("no PDF candidates for %s", identifier)
            return report
        if not email:
            report.notes.append(
                "Unpaywall was not queried because no contact address is "
                "configured; set one with 'paperx config set email you@example.org'"
            )

    if not candidates and not report.attempts:
        logger.info("no PDF candidates for %s", identifier)
    return report


def _fallback_doi_for(
    raw_identifier: PaperId,
    canonical_identifier: PaperId,
    paper,
) -> Optional[PaperId]:
    """Return a DOI PaperId for OA resolution after direct candidates fail."""
    # A publisher copy or unversioned OA result cannot prove an arXiv revision.
    if canonical_identifier.kind == ARXIV and canonical_identifier.version:
        return None
    if raw_identifier.kind == DOI:
        return raw_identifier
    raw_text = getattr(canonical_identifier, "raw", "")
    if raw_text:
        try:
            reparsed = parse_id(raw_text)
        except ValueError:
            reparsed = None
        if reparsed is not None and reparsed.kind == DOI:
            return reparsed
    paper_doi = getattr(paper, "doi", "") if paper is not None else ""
    parsed_doi = parse_doi(paper_doi)
    if parsed_doi is not None:
        return PaperId(kind=DOI, value=parsed_doi.value, raw=paper_doi)
    return None


def _resolve_for_stage(
    stage: str,
    session: requests.Session,
    identifier,
    *,
    email: str,
    core_api_key: str = "",
    registry=None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
) -> list[Candidate]:
    if stage == "openaire":
        return resolve_openaire(
            session, identifier, registry=registry, issues=issues, sleep=sleep, quota_cache=quota_cache
        )
    if stage == "core":
        return resolve_core(
            session,
            identifier,
            api_key=core_api_key,
            registry=registry,
            issues=issues,
            sleep=sleep,
            quota_cache=quota_cache,
        )
    if stage == "europepmc":
        return resolve_europepmc(
            session, identifier, registry=registry, issues=issues, sleep=sleep, quota_cache=quota_cache
        )
    if stage == "unpaywall":
        return resolve_unpaywall(
            session,
            identifier,
            email=email,
            registry=registry,
            issues=issues,
            sleep=sleep,
            quota_cache=quota_cache,
        )
    return []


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

    if identifier.kind == ARXIV and identifier.version:
        return candidates_for(identifier)

    if paper is not None and getattr(paper, "pdf_url", ""):
        # OpenAlex marks an 'oa_url' that is frequently a landing page; the
        # search layer records that as paper.pdf_is_direct = False.
        if getattr(paper, "pdf_is_direct", True):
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
