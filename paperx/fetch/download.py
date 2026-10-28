"""One downloader for every file, adapted from arxiv-mcp-server.

'stream_pdf_to_path' in 'arxiv_api.py' is the best download loop either
upstream project had, and the reasons are worth spelling out because a naive
implementation gets all four wrong:

1. **mkstemp staging + os.replace.** The destination never exists in a partial
   state, so a crash mid-transfer leaves no truncated file for a later run to
   mistake for a cache hit.
2. **Wall-clock deadline checked per chunk.** Socket timeouts bound each read,
   not the transfer: a server dribbling 1 byte per second never trips them.
   Only a total deadline catches that.
3. **Status-specific handling.** 406 on arXiv usually means "slow down", not
   "gone", so it earns a small bounded retry; 404 is final; 429 and 503 are
   transient. Treating them uniformly either gives up too early or hammers a
   host that is already refusing us.
4. **Magic-byte verification before the rename.** A publisher answering a PDF
   request with an HTTP-200 HTML login page is routine, and without this check
   the store fills with HTML files named '.pdf'.

Everything here is deliberately synchronous and takes an explicit session: the
fetch layer is called from both the CLI and (later) a batch loop, and hiding an
event loop inside it would force the caller's hand.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import requests

from ..core.ratelimit import RateLimiter
from .errors import FetchFailed, NotAPdf
from .verify import looks_like_pdf

logger = logging.getLogger(__name__)

#: Total bytes served by one transfer. Matches core's MAX_ARTIFACT_BYTES so a
#: file can never be downloaded successfully and then rejected by the store.
MAX_BYTES = 100 * 1024 * 1024

#: Per-read socket timeout (connect, read).
DEFAULT_TIMEOUT = (10, 30)

#: Total wall-clock budget for one transfer.
DEFAULT_DEADLINE = 120.0

CHUNK = 64 * 1024

#: Statuses worth retrying at all. 406 is included because arXiv returns it as
#: a throttle signal; 'attempts' below is what keeps that from becoming abuse.
RETRYABLE_STATUS = frozenset({406, 429, 500, 502, 503, 504})

#: Statuses that are a definitive "not here", never worth a retry.
FINAL_STATUS = frozenset({400, 401, 402, 403, 404, 410, 451})


@dataclass(slots=True)
class DownloadResult:
    """Where the bytes landed and what we learned about them."""

    path: Path
    size: int
    status: int
    url: str
    content_type: str = ""
    attempts: int = 1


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
    """Download 'url' into a staged temp file.

    The caller owns the returned file and must move or unlink it; nothing here
    touches the store, so the fetch layer stays the only thing that writes
    artifacts.

    Args:
        session: A requests session. Keep it shared so connections are reused.
        url: Absolute URL.
        dest_dir: Where to stage. Defaults to the system temp dir. Pass the
            store's object directory to keep the final move on one filesystem.
        deadline: Total seconds for the whole transfer, retries included.
        timeout: (connect, read) seconds per socket operation.
        max_bytes: Hard cap; exceeding it aborts the transfer.
        attempts: Maximum tries across retryable statuses.
        expect_pdf: Verify the PDF magic bytes before returning.
        headers: Extra request headers.
        clock: Indirection for tests.
        sleep: Indirection for tests.
        limiter: Optional host gate. When supplied, every actual HTTP request
            (not the backoff sleeps) is made inside 'limiter.slot()', so the
            fetch layer shares pacing with the search layer instead of
            bypassing it. None keeps the old ungated behaviour for callers
            that have no registry.

    Raises:
        NotAPdf: the bytes are not a PDF but 'expect_pdf' was set.
        FetchFailed: transport failure, final HTTP status, oversized body,
            or the deadline elapsed.
    """
    started = clock()
    last_error: Optional[FetchFailed] = None

    for attempt in range(1, max(1, attempts) + 1):
        remaining = deadline - (clock() - started)
        if remaining <= 0:
            raise FetchFailed(
                f"deadline of {deadline:.0f}s elapsed before attempt {attempt}", url=url
            )

        try:
            if limiter is None:
                response = session.get(
                    url, stream=True, timeout=timeout, headers=headers, allow_redirects=True
                )
            else:
                # The gate covers the request itself, never the backoff sleep
                # below -- holding a gate across a sleep would block every
                # other caller of the same host for no benefit (the same rule
                # the search layer's _get enforces).
                with limiter.slot():
                    response = session.get(
                        url, stream=True, timeout=timeout, headers=headers, allow_redirects=True
                    )
        except requests.RequestException as exc:
            last_error = FetchFailed(f"transport error: {exc}", url=url)
            if attempt < attempts:
                _pause(sleep, attempt, started, deadline, clock)
                continue
            raise last_error from exc

        with response:
            status = response.status_code

            if status in FINAL_STATUS:
                # 403 deserves its own wording: it is what a paywall or a
                # Cloudflare challenge returns, and retrying wastes time.
                raise FetchFailed(
                    _describe_status(status), status=status, url=url
                )

            if status in RETRYABLE_STATUS:
                last_error = FetchFailed(_describe_status(status), status=status, url=url)
                if attempt < attempts:
                    retry_after = _retry_after_seconds(response)
                    delay = retry_after if retry_after is not None else min(2 ** (attempt - 1), 8)
                    if clock() - started + delay < deadline:
                        sleep(delay)
                    continue
                raise last_error

            if status != 200:
                raise FetchFailed(
                    f"unexpected HTTP {status}", status=status, url=url
                )

            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()

            result = _stream_body(
                response,
                url=url,
                dest_dir=dest_dir,
                started=started,
                deadline=deadline,
                max_bytes=max_bytes,
                attempts=attempt,
                content_type=content_type,
                expect_pdf=expect_pdf,
                clock=clock,
            )
            return result

    raise last_error or FetchFailed("download failed", url=url)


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
                        f"response exceeds the {max_bytes} byte limit", url=url
                    )
                if clock() - started > deadline:
                    # The per-chunk deadline check is the only thing that stops
                    # a server dribbling bytes forever without tripping the
                    # socket read timeout.
                    raise FetchFailed(
                        f"deadline of {deadline:.0f}s elapsed mid-transfer", url=url
                    )
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())

        if size == 0:
            raise FetchFailed("empty response body", url=url)

        if expect_pdf and not looks_like_pdf(first):
            raise NotAPdf(
                f"expected a PDF but received {content_type or 'unknown content'}",
                url=url,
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


def _retry_after_seconds(response: requests.Response) -> Optional[float]:
    raw = (response.headers or {}).get("Retry-After")
    if not raw:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    # A hostile header must not park the process; cap at 30s and ignore <= 0.
    return min(value, 30.0) if value > 0 else None


def _pause(
    sleep: Callable[[float], None],
    attempt: int,
    started: float,
    deadline: float,
    clock: Callable[[], float],
) -> None:
    delay = min(2 ** (attempt - 1), 8)
    if clock() - started + delay < deadline:
        sleep(delay)
