"""Failure vocabulary for the fetch layer.

Two kinds of "no" have to stay distinguishable, because callers act on them
differently:

* 'NotAvailable' -- no retrievable copy exists (a paywalled DOI, a paper with no
  repository deposit). Expected, not exceptional; the CLI prints it and exits 0.
* 'FetchFailed' -- we could not complete a transfer that might have worked
  (timeout, 503, wrong file, truncated body). Retryable, and worth surfacing as
  a real error.

The upstream libraries collapsed both into 'raise Exception(...)', which forced
callers to string-match on the message to tell "no OA copy" from "network died".
"""

from __future__ import annotations


class FetchError(RuntimeError):
    """Base class for every fetch-layer failure."""

    def __init__(
        self,
        message: str = "",
        *,
        status: int | None = None,
        url: str = "",
        kind: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.url = url
        self.kind = kind


class NotAvailable(FetchError):
    """No copy of this work could be retrieved from any configured source.

    This is a definitive answer about the *corpus*, not about our connection:
    the DOI may be paywalled, or the repository may have nothing deposited.
    """


class FetchFailed(FetchError):
    """A transfer was attempted and failed for a technical reason."""


class NotAPdf(FetchFailed):
    """The bytes arrived but are not a PDF.

    Kept separate because the usual cause is not corruption: publishers return
    an HTML landing or login page with HTTP 200, which is exactly the case the
    magic-byte check exists to catch.
    """


class TitleMismatch(FetchFailed):
    """The PDF is well-formed but appears to be a different work.

    Aggregators occasionally serve the wrong file for a DOI. Storing it would
    silently poison the cache, so the download is rejected and the next
    candidate is tried.
    """
