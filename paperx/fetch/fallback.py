"""Where else might this paper live?

The upstream projects each hard-coded a retrieval chain inside a download
method, so the chain and the transfer were impossible to test separately and
each connector grew its own slightly different copy. Here the chain only builds
candidate URLs; 'download.py' is the single thing that moves bytes.

Order matters and is not arbitrary:

    identifier-native (arXiv/PMCID)  ->  paper.pdf_url  ->  unpaywall(DOI)
    ->  core  ->  europepmc  ->  openaire

Identifier-native links come first because they are derived from the identifier
itself and cannot be wrong about *which* paper they point at. Among the DOI OA
resolvers, Unpaywall (when a contact email is configured) is fastest and most
accurate, followed by CORE and Europe PMC, with slower repository-heavy OpenAIRE
last.

Every candidate records where it came from. When a fetch fails, the report says
"tried arXiv, then CORE, then Europe PMC" rather than "no PDF" -- the difference
between "this is paywalled" and "our CORE key is missing" is exactly what a user
needs in order to act.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
import time
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

import requests

from ..core.http import (
    DEFAULT_COOLDOWN_4XX_STATUSES,
    DEFAULT_RETRYABLE_STATUS_CODES,
    QuotaExhausted,
    RetryPolicy,
    classify_source_error,
    http_status_kind,
    retry_after,
    run_retrying_request,
    without_session_auth,
)
from ..core.ids import ARXIV, DOI, PMCID, PaperId, parse_doi
from ..core.quota import QuotaCache, format_quota_wait, scope_fingerprint
from ..core.ratelimit import GateTimeout

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ResolverIssue:
    """Structured failure reported by an OA resolver stage."""

    origin: str
    kind: str
    message: str
    status_code: Optional[int] = None
    retry_after: Optional[int] = None

    def format(self) -> str:
        return f"{self.origin}: {self.message}"


@dataclass(frozen=True, slots=True)
class Candidate:
    """One URL we might download, and where it came from."""

    url: str
    origin: str
    identifier: PaperId
    headers: dict[str, str] = field(default_factory=dict)


#: Europe PMC and PMC host the same corpus through different front doors; the
#: Europe PMC route is kept first because it serves a stable PDF path without
#: the ncbi.nlm.nih.gov redirect chain.
EUROPEPMC_PDF = "https://europepmc.org/articles/{pmcid}?pdf=render"
PMC_PDF = "https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/pdf/"

ARXIV_PDF = "https://arxiv.org/pdf/{stem}{version}.pdf"


def candidates_for(identifier: PaperId, *, paper=None) -> list[Candidate]:
    """Build the fallback chain for an identifier.

    Only *derivable* URLs are produced: this function performs no network
    access, so it is cheap to call and trivially testable. Resolvers that need
    a lookup (Unpaywall, OpenAIRE) are represented by their documented URL
    patterns; if a resolver is down the candidate simply fails in the download
    step and the chain moves on.
    """
    out: list[Candidate] = []

    if identifier.kind == ARXIV:
        out.append(
            Candidate(
                url=ARXIV_PDF.format(
                    stem=identifier.value, version=identifier.version or ""
                ),
                origin="arxiv",
                identifier=identifier,
            )
        )

    if identifier.kind == PMCID:
        pmcid = identifier.value.upper()
        out.append(
            Candidate(
                url=EUROPEPMC_PDF.format(pmcid=pmcid),
                origin="europepmc",
                identifier=identifier,
            )
        )
        out.append(
            Candidate(
                url=PMC_PDF.format(pmcid=pmcid),
                origin="pmc",
                identifier=identifier,
            )
        )

    if identifier.kind == DOI:
        # Unpaywall's API returns JSON, not a PDF, so it cannot be a plain
        # candidate. The resolver lives in 'resolve_*' below and is only used
        # when the caller asks for it.
        pass

    return out


#: Hosts the resolvers talk to, so callers can rate limit them with the same
#: registry the search layer uses.
OPENAIRE_API = "https://api.openaire.eu/search/publications"
CORE_API = "https://api.core.ac.uk/v3/search/works"
EUROPEPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
UNPAYWALL_API = "https://api.unpaywall.org/v2"

DEFAULT_TIMEOUT: float = 8.0
_NON_PDF_SUFFIXES = (".html", ".htm", ".xhtml", ".xml", ".txt")
_NON_PDF_HOSTS = frozenset({"doi.org", "dx.doi.org", "pubmed.ncbi.nlm.nih.gov", "orcid.org"})


def _is_plausible_pdf_url(url: str) -> bool:
    """Filter out obvious non-PDF landing/HTML URLs while keeping repo download endpoints."""
    if not isinstance(url, str):
        return False
    text = url.strip()
    if not text.startswith(("http://", "https://")):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower()
    if host in _NON_PDF_HOSTS:
        return False
    if host.endswith("arxiv.org") and path.startswith("/abs/"):
        return False
    if path.endswith(_NON_PDF_SUFFIXES):
        return False
    return True


def _record_issue(
    issues: Optional[list[ResolverIssue]],
    origin: str,
    kind: str,
    message: str,
    *,
    status_code: Optional[int] = None,
    retry_after_s: Optional[float] = None,
) -> None:
    if issues is None:
        return
    ra = (
        max(1, int(round(retry_after_s)))
        if retry_after_s is not None and retry_after_s > 0
        else None
    )
    issues.append(
        ResolverIssue(
            origin=origin,
            kind=kind,
            message=message,
            status_code=status_code,
            retry_after=ra,
        )
    )


def _resolve_get(
    session: Any,
    origin: str,
    url: str,
    *,
    params: dict[str, str | int] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    registry: Any = None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
    scope: str = "",
    max_attempts: int = 2,
) -> Any:
    """Rate-limited, retrying GET shared by all OA fallback resolvers."""
    if quota_cache is not None:
        active = quota_cache.active_cooldown(origin, scope=scope)
        if active is not None:
            remaining = float(active["remaining"])
            if active.get("kind") == "http_4xx":
                code = active.get("status_code")
                label = f"HTTP {code}" if code else "HTTP 4xx"
                _record_issue(
                    issues,
                    origin,
                    "http_4xx",
                    f"skipped: {label} cooling down for {format_quota_wait(remaining)}",
                    status_code=code,
                    retry_after_s=remaining,
                )
            else:
                _record_issue(
                    issues,
                    origin,
                    "quota",
                    f"skipped: quota resets in {format_quota_wait(remaining)}",
                    status_code=429,
                    retry_after_s=remaining,
                )
            return None

    sleep_fn = sleep if sleep is not None else time.sleep
    limiter = registry.for_url(url) if registry is not None else None
    req_kwargs: dict[str, Any] = {"params": params, "timeout": timeout}
    if headers:
        req_kwargs["headers"] = headers

    def _send(_attempt: int) -> Any:
        if limiter is None:
            return session.get(url, **req_kwargs)
        try:
            with limiter.slot(timeout=timeout):
                return session.get(url, **req_kwargs)
        except GateTimeout as exc:
            raise requests.Timeout(str(exc)) from exc

    def _classify(response: Any, attempt: int) -> tuple[str, Optional[float], Optional[Exception]]:
        code = getattr(response, "status_code", 0)
        if 200 <= code < 400:
            return ("ok", None, None)
        if code in DEFAULT_RETRYABLE_STATUS_CODES:
            return ("retry", retry_after(response), None)
        return ("done", None, None)

    policy = RetryPolicy(
        max_attempts=max_attempts,
        backoff_initial=0.5,
        backoff_maximum=min(2.0, max(0.5, float(timeout))),
        backoff_jitter=0.2,
    )

    def _backoff(attempt: int, _response: Any, delay_override: Optional[float]) -> float:
        return policy.backoff_for(attempt, delay_override)

    def _sleep(seconds: float) -> bool:
        sleep_fn(max(0.0, float(seconds)))
        return True

    def _on_quota(quota: QuotaExhausted) -> None:
        if quota_cache is not None:
            quota_cache.record(origin, quota.reset_in, reason=str(quota), scope=scope)

    def _on_success(_response: Any) -> None:
        if quota_cache is not None:
            quota_cache.record_http_success(origin, scope=scope)

    try:
        response = run_retrying_request(
            _send,
            max_attempts=max_attempts,
            retryable_exceptions=(requests.RequestException, OSError),
            classify_response=_classify,
            backoff_for=_backoff,
            sleep=_sleep,
            on_quota=_on_quota,
            on_success=_on_success,
        )
    except QuotaExhausted as exc:
        _record_issue(
            issues,
            origin,
            "quota",
            str(exc),
            status_code=429,
            retry_after_s=exc.reset_in,
        )
        return None
    except Exception as exc:
        logger.debug("%s lookup failed for %s: %s", origin, url, exc)
        info = classify_source_error(exc)
        _record_issue(
            issues,
            origin,
            str(info.get("kind") or "network"),
            str(exc),
            status_code=info.get("status_code"),
        )
        return None

    status = getattr(response, "status_code", 0)
    if status == 404:
        return None
    if status != 200:
        if quota_cache is not None and status in DEFAULT_COOLDOWN_4XX_STATUSES:
            quota_cache.record_http_failure(origin, status, scope=scope)
        _record_issue(
            issues,
            origin,
            http_status_kind(status),
            f"HTTP {status}",
            status_code=status,
        )
        return None
    return response


def _resolve_json(
    session: Any,
    origin: str,
    url: str,
    *,
    params: dict[str, str | int] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    registry: Any = None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
    scope: str = "",
) -> Optional[dict[str, Any]]:
    response = _resolve_get(
        session,
        origin,
        url,
        params=params,
        headers=headers,
        timeout=timeout,
        registry=registry,
        issues=issues,
        sleep=sleep,
        quota_cache=quota_cache,
        scope=scope,
    )
    if response is None:
        return None
    try:
        payload = response.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _normalise_doi_value(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    parsed = parse_doi(text)
    return (parsed.value if parsed is not None else text).lower()


def resolve_openaire(
    session,
    identifier: PaperId,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    registry=None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
) -> list[Candidate]:
    """Ask OpenAIRE for repository copies of a DOI.

    OpenAIRE indexes repository deposits, which is where the green OA copies
    live when the publisher copy is paywalled.
    """
    if identifier.kind != DOI:
        return []
    payload = _resolve_json(
        session,
        "openaire",
        OPENAIRE_API,
        params={"doi": identifier.value, "format": "json"},
        timeout=timeout,
        registry=registry,
        issues=issues,
        sleep=sleep,
        quota_cache=quota_cache,
    )
    if payload is None:
        return []
    return _urls_from_blob(payload, identifier, "openaire")


def resolve_core(
    session,
    identifier: PaperId,
    *,
    api_key: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    registry=None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
) -> list[Candidate]:
    """Ask CORE v3 for OA repository copies of a DOI."""
    if identifier.kind != DOI:
        return []
    params: dict[str, str | int] = {"q": f'doi:"{identifier.value}"', "limit": 3}
    key = (api_key or "").strip()
    headers = {"Authorization": f"Bearer {key}"} if key else None
    scope = scope_fingerprint(key)

    stage_issues: Optional[list[ResolverIssue]] = [] if key else issues
    response = _resolve_get(
        session,
        "core",
        CORE_API,
        params=params,
        headers=headers,
        timeout=timeout,
        registry=registry,
        issues=stage_issues,
        sleep=sleep,
        quota_cache=quota_cache if not key else None,
        scope=scope,
    )
    if (
        response is None
        and key
        and stage_issues
        and stage_issues[-1].status_code in {401, 403}
    ):
        with without_session_auth(session):
            response = _resolve_get(
                session,
                "core",
                CORE_API,
                params=params,
                timeout=timeout,
                registry=registry,
                issues=issues,
                sleep=sleep,
                quota_cache=quota_cache,
                scope=scope_fingerprint(""),
            )
    elif key and stage_issues and issues is not None:
        issues.extend(stage_issues)

    if response is None:
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []
    results = payload.get("results")
    if not isinstance(results, list):
        return []

    target_doi = _normalise_doi_value(identifier.value)
    urls: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        item_doi = item.get("doi")
        if item_doi and _normalise_doi_value(str(item_doi)) != target_doi:
            continue
        download_url = item.get("downloadUrl")
        if isinstance(download_url, str) and _is_plausible_pdf_url(download_url):
            urls.append(download_url.strip())
        raw_fulltext = item.get("sourceFulltextUrls")
        fulltext_urls = (
            [raw_fulltext]
            if isinstance(raw_fulltext, str)
            else raw_fulltext
            if isinstance(raw_fulltext, list)
            else []
        )
        for fulltext in fulltext_urls:
            if isinstance(fulltext, str) and _is_plausible_pdf_url(fulltext):
                urls.append(fulltext.strip())
        for candidate in _urls_from_blob(item, identifier, "core"):
            if _is_plausible_pdf_url(candidate.url):
                urls.append(candidate.url)

    return [Candidate(url=url, origin="core", identifier=identifier) for url in dict.fromkeys(urls)]


def resolve_europepmc(
    session,
    identifier: PaperId,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    registry=None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
) -> list[Candidate]:
    """Ask Europe PMC for OA PDF links and PMCIDs matching a DOI."""
    if identifier.kind != DOI:
        return []
    params: dict[str, str | int] = {
        "query": f'DOI:"{identifier.value}"',
        "format": "json",
        "resultType": "lite",
        "pageSize": 3,
    }
    payload = _resolve_json(
        session,
        "europepmc",
        EUROPEPMC_SEARCH,
        params=params,
        timeout=timeout,
        registry=registry,
        issues=issues,
        sleep=sleep,
        quota_cache=quota_cache,
    )
    if payload is None:
        return []

    target_doi = _normalise_doi_value(identifier.value)
    result_list = payload.get("resultList")
    results = result_list.get("result") if isinstance(result_list, dict) else None
    if not isinstance(results, list):
        return []
    oa_urls: list[str] = []
    sub_urls: list[str] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        item_doi = item.get("doi")
        if item_doi and _normalise_doi_value(str(item_doi)) != target_doi:
            continue
        ft_container = item.get("fullTextUrlList")
        fulltext_list = ft_container.get("fullTextUrl") if isinstance(ft_container, dict) else None
        entries = (
            fulltext_list
            if isinstance(fulltext_list, list)
            else [fulltext_list]
            if isinstance(fulltext_list, dict)
            else []
        )
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("documentStyle") or "").lower() != "pdf":
                continue
            url = entry.get("url")
            if not isinstance(url, str) or not _is_plausible_pdf_url(url):
                continue
            avail_code = str(entry.get("availabilityCode") or "").strip().upper()
            if avail_code == "S":
                sub_urls.append(url.strip())
            else:
                oa_urls.append(url.strip())
        pmcid = str(item.get("pmcid") or "").strip().upper()
        if pmcid:
            if not pmcid.startswith("PMC"):
                pmcid = f"PMC{pmcid}"
            oa_urls.append(EUROPEPMC_PDF.format(pmcid=pmcid))

    urls = oa_urls + sub_urls
    return [Candidate(url=url, origin="europepmc", identifier=identifier) for url in dict.fromkeys(urls)]


def resolve_unpaywall(
    session,
    identifier: PaperId,
    *,
    email: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    registry=None,
    issues: Optional[list[ResolverIssue]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    quota_cache: Optional[QuotaCache] = None,
) -> list[Candidate]:
    """Ask Unpaywall for the best OA location of a DOI.

    Unpaywall requires an email address; without one it answers 422. That is
    reported as "not configured" rather than as a fetch failure.
    """
    if identifier.kind != DOI:
        return []
    if not email:
        logger.debug("unpaywall skipped: no contact email configured")
        return []
    url = f"{UNPAYWALL_API}/{quote(identifier.value, safe='')}"
    payload = _resolve_json(
        session,
        "unpaywall",
        url,
        params={"email": email},
        timeout=timeout,
        registry=registry,
        issues=issues,
        sleep=sleep,
        quota_cache=quota_cache,
        scope=scope_fingerprint(email),
    )
    if payload is None:
        return []

    oa_locations = payload.get("oa_locations")
    locations = [payload.get("best_oa_location")] + (
        list(oa_locations) if isinstance(oa_locations, list) else []
    )
    urls: list[str] = []
    for location in locations:
        if not isinstance(location, dict):
            continue
        pdf_url = location.get("url_for_pdf") or ""
        if isinstance(pdf_url, str) and _is_plausible_pdf_url(pdf_url):
            urls.append(pdf_url.strip())
    return [Candidate(url=u, origin="unpaywall", identifier=identifier) for u in dict.fromkeys(urls)]


def _urls_from_blob(payload, identifier: PaperId, origin: str) -> list[Candidate]:
    """Dig every plausible PDF URL out of an arbitrary JSON blob.

    OpenAIRE and CORE both nest URLs several layers deep under keys that vary
    by record type. Rather than model each schema, walk the structure and keep
    anything that looks like a PDF link -- the download step validates the
    bytes anyway, so a false positive costs one rejected candidate, not a bad
    artifact.
    """
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    if str(key).lower() in {"url", "webresourceurl", "downloadurl", "fulltexturl"} and (
                        value.lower().endswith(".pdf") or "/pdf" in value.lower()
                    ):
                        found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str) and node.startswith(("http://", "https://")) and node.lower().endswith(".pdf"):
            found.append(node)

    walk(payload)
    return [Candidate(url=url, origin=origin, identifier=identifier) for url in dict.fromkeys(found)]


def resolver_chain(*, deep: bool = False) -> tuple[str, ...]:
    """Names of the resolvers, in the order 'ensure' should consult them."""
    if deep:
        return ("unpaywall", "core", "europepmc", "openaire")
    return ("unpaywall",)
