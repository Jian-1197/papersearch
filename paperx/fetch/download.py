"""One downloader for every file, backed by core.http and core.ratelimit.

Enforces mkstemp staging + atomic consumption, per-chunk wall-clock deadlines,
status-specific handling (404 -> NotAvailable, 403 -> FetchFailed, 429 -> quota
or jittered retry), and PDF magic-byte verification.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import requests

from ..core.http import (
    QuotaExhausted,
    RetryPolicy,
    configure_session,
    http_status_kind,
    retry_after,
    run_retrying_request,
)
from ..core.ratelimit import GateTimeout, RateLimiter, backoff_delay
from .errors import FetchFailed, NotAPdf, NotAvailable
from .verify import looks_like_pdf

logger = logging.getLogger(__name__)

MAX_BYTES = 100 * 1024 * 1024  # Matches core.store.MAX_ARTIFACT_BYTES
DEFAULT_TIMEOUT = (10, 30)
DEFAULT_DEADLINE = 120.0
CHUNK = 64 * 1024

RETRYABLE_STATUS = frozenset({406, 429, 500, 502, 503, 504})
NOT_FOUND_STATUS = frozenset({402, 404, 410})
DENIED_STATUS = frozenset({400, 401, 403, 451})

_DOWNLOAD_POLICY = RetryPolicy(
    max_attempts=3,
    retryable_statuses=RETRYABLE_STATUS,
    backoff_initial=1.0,
    backoff_maximum=8.0,
    backoff_jitter=0.2,
)


@dataclass(slots=True)
class DownloadResult:
    """Where the bytes landed and what we learned about them."""

    path: Path
    size: int
    status: int
    url: str
    content_type: str = ""
    attempts: int = 1


def create_session(
    *,
    user_agent: str = "",
    accept: str = "",
    email: str = "",
    headers: Optional[Mapping[str, str]] = None,
) -> requests.Session:
    """Create a configured ``requests.Session`` for fetch operations."""
    return configure_session(
        requests.Session(),
        user_agent=user_agent,
        accept=accept,
        email=email,
        headers=headers,
    )


def download_to_tempfile(
    session: requests.Session,
    url: str,
    *,
    dest_dir: Optional[Path] = None,
    deadline: float = DEFAULT_DEADLINE,
    timeout: tuple[float, float] = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_BYTES,
    attempts: int = 3,
    expect_pdf: bool = True,
    headers: Optional[dict[str, str]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    limiter: Optional[RateLimiter] = None,
) -> DownloadResult:
    """Download ``url`` into a staged temp file using shared retry & rate limiting."""
    started = clock()
    open_response: Optional[requests.Response] = None
    attempts_used = 1

    def _close_open() -> None:
        nonlocal open_response
        if open_response is not None:
            try:
                open_response.close()
            except Exception:
                pass
            open_response = None

    def _remaining() -> float:
        return deadline - (clock() - started)

    def _send(attempt_idx: int) -> requests.Response:
        nonlocal open_response, attempts_used
        _close_open()
        attempts_used = attempt_idx + 1
        remaining = _remaining()
        if remaining <= 0:
            raise FetchFailed(
                f"deadline of {deadline:.0f}s elapsed before attempt {attempts_used}",
                url=url,
                kind="timeout",
            )
        try:
            if limiter is None:
                resp = session.get(
                    url, stream=True, timeout=timeout, headers=headers, allow_redirects=True
                )
            else:
                try:
                    with limiter.slot(timeout=remaining):
                        resp = session.get(
                            url, stream=True, timeout=timeout, headers=headers, allow_redirects=True
                        )
                except GateTimeout as exc:
                    raise FetchFailed(
                        f"rate limit gate timed out: {exc}", url=url, kind="timeout"
                    ) from exc
        except requests.Timeout as exc:
            raise FetchFailed(f"transport timeout: {exc}", url=url, kind="timeout") from exc
        except requests.RequestException as exc:
            raise FetchFailed(f"transport error: {exc}", url=url, kind="network") from exc
        open_response = resp
        return resp

    def _classify(
        response: requests.Response, _attempt: int
    ) -> tuple[str, Optional[float], Optional[Exception]]:
        status = response.status_code
        if status in NOT_FOUND_STATUS:
            raise NotAvailable(
                _describe_status(status),
                status=status,
                url=url,
                kind="not_available",
            )
        if status in DENIED_STATUS:
            raise FetchFailed(
                _describe_status(status),
                status=status,
                url=url,
                kind="http_4xx",
            )
        if status in RETRYABLE_STATUS:
            ra = retry_after(response)
            capped_ra = min(ra, 30.0) if ra is not None else None
            return (
                "retry",
                capped_ra,
                FetchFailed(
                    _describe_status(status),
                    status=status,
                    url=url,
                    kind=http_status_kind(status),
                ),
            )
        if status == 200:
            return ("ok", None, None)
        raise FetchFailed(
            f"unexpected HTTP {status}",
            status=status,
            url=url,
            kind=http_status_kind(status),
        )

    def _backoff(
        attempt_idx: int, _response: Any, delay_override: Optional[float]
    ) -> float:
        if delay_override is not None:
            return min(30.0, max(
                backoff_delay(
                    attempt_idx,
                    initial=_DOWNLOAD_POLICY.backoff_initial,
                    maximum=_DOWNLOAD_POLICY.backoff_maximum,
                    jitter=_DOWNLOAD_POLICY.backoff_jitter,
                ),
                delay_override,
            ))
        return _DOWNLOAD_POLICY.backoff_for(attempt_idx)

    def _sleep(delay: float) -> bool:
        if _remaining() <= delay:
            return False
        sleep(delay)
        return True

    def _is_cancelled() -> bool:
        return _remaining() <= 0

    def _on_cancelled(last_err: Optional[Exception]) -> BaseException:
        if isinstance(last_err, FetchFailed):
            return last_err
        return FetchFailed(
            f"deadline of {deadline:.0f}s elapsed before retry",
            url=url,
            kind="timeout",
        )

    def _on_exhausted(
        last_err: Optional[Exception], _last_resp: Any
    ) -> BaseException:
        if isinstance(last_err, FetchFailed):
            return last_err
        if last_err is not None:
            return FetchFailed(str(last_err), url=url, kind="unknown")
        return FetchFailed("download failed", url=url, kind="unknown")

    try:
        try:
            response = run_retrying_request(
                _send,
                max_attempts=max(1, attempts),
                retryable_exceptions=(FetchFailed,),
                classify_response=_classify,
                backoff_for=_backoff,
                sleep=_sleep,
                is_cancelled=_is_cancelled,
                on_cancelled=_on_cancelled,
                on_exhausted=_on_exhausted,
            )
        except QuotaExhausted as exc:
            raise FetchFailed(
                str(exc),
                status=429,
                url=url,
                kind="quota",
            ) from exc

        with response:
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            result = _stream_body(
                response,
                url=url,
                dest_dir=dest_dir,
                started=started,
                deadline=deadline,
                max_bytes=max_bytes,
                attempts=attempts_used,
                content_type=content_type,
                expect_pdf=expect_pdf,
                clock=clock,
            )
            open_response = None
            return result
    except BaseException:
        _close_open()
        raise


def _stream_body(
    response: requests.Response,
    *,
    url: str,
    dest_dir: Optional[Path],
    started: float,
    deadline: float,
    max_bytes: int,
    attempts: int,
    content_type: str,
    expect_pdf: bool,
    clock: Callable[[], float],
) -> DownloadResult:
    """Stream the body to a staged file, enforcing the deadline per chunk."""
    directory = Path(dest_dir) if dest_dir is not None else None
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        dir=str(directory) if directory else None, prefix=".fetch-", suffix=".part"
    )
    path = Path(name)
    size = 0
    first = b""

    try:
        with os.fdopen(descriptor, "wb") as handle:
            for chunk in response.iter_content(chunk_size=CHUNK):
                if not chunk:
                    continue
                if not first:
                    first = chunk[:1024]
                size += len(chunk)
                if size > max_bytes:
                    raise FetchFailed(
                        f"response exceeds the {max_bytes} byte limit",
                        url=url,
                        kind="transfer",
                    )
                if clock() - started > deadline:
                    raise FetchFailed(
                        f"deadline of {deadline:.0f}s elapsed mid-transfer",
                        url=url,
                        kind="timeout",
                    )
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())

        if size == 0:
            raise FetchFailed("empty response body", url=url, kind="transfer")

        if expect_pdf and not looks_like_pdf(first):
            raise NotAPdf(
                f"expected a PDF but received {content_type or 'unknown content'}",
                url=url,
                kind="not_a_pdf",
            )

        return DownloadResult(
            path=path,
            size=size,
            status=200,
            url=url,
            content_type=content_type,
            attempts=attempts,
        )
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _describe_status(status: int) -> str:
    if status == 403:
        return "HTTP 403 (access denied: paywall or bot challenge)"
    if status == 404:
        return "HTTP 404 (not found)"
    if status == 406:
        return "HTTP 406 (rejected: usually a throttling signal)"
    if status == 429:
        return "HTTP 429 (rate limited)"
    return f"HTTP {status}"
