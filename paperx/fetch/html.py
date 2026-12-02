"""Fetch the arXiv HTML rendering of a paper.

arXiv has served an HTML version of most recent submissions since 2023. It
provides structured headings, expanded HTML tables, MathML annotations, and
direct figure URLs alongside the LaTeX source.

The one trap: arXiv answers the HTML endpoint with the *abstract page* when no
HTML rendering exists, and does so with HTTP 200. Storing that would give
downstream readers a page containing only the abstract, which looks like
success and produces a silently wrong result. So the response is checked for
the marker only the real article rendering carries.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

import requests

from ..core.ids import ARXIV, PaperId, canonicalize_arxiv_alias
from ..core.store import HTML, Artifact, Store
from .download import DownloadResult, create_session, download_to_tempfile
from .errors import NotAvailable

logger = logging.getLogger(__name__)

ARXIV_HTML = "https://arxiv.org/html/{stem}{version}"

#: The article rendering carries this class on its body wrapper; the abstract
#: page does not. Used to tell "HTML exists" from "arXiv redirected me".
_HTML_MARKER = b"ltx_page_content"


@dataclass(slots=True)
class HtmlReport:
    artifact: Optional[Artifact] = None
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.artifact is not None


def fetch_html(
    identifier: PaperId,
    *,
    store: Store,
    session: Optional[requests.Session] = None,
    deadline: float = 60.0,
    use_cache: bool = True,
    sleep=None,
    registry=None,
) -> HtmlReport:
    """Download the arXiv HTML rendering, if one exists."""
    report = HtmlReport()
    identifier = canonicalize_arxiv_alias(identifier)

    if identifier.kind != ARXIV:
        report.note = "HTML rendering is only available for arXiv identifiers"
        return report

    if use_cache:
        cached = store.lookup(identifier, HTML)
        if cached is not None:
            report.artifact = cached
            return report

    session = session or create_session()
    url = ARXIV_HTML.format(stem=identifier.value, version=identifier.version or "")
    limiter = registry.for_url(url) if registry is not None else None

    download_kwargs: dict = {
        "dest_dir": store.root / "objects",
        "deadline": deadline,
        "expect_pdf": False,
        "limiter": limiter,
    }
    if sleep is not None:
        download_kwargs["sleep"] = sleep

    try:
        result: DownloadResult = download_to_tempfile(
            session,
            url,
            **download_kwargs,
        )
    except NotAvailable as exc:
        report.note = f"no HTML rendering: {exc}"
        return report

    try:
        with open(result.path, "rb") as handle:
            head = handle.read(64 * 1024)
        if _HTML_MARKER not in head:
            # HTTP 200 with the abstract page: a "no" dressed as a "yes".
            report.note = "arXiv returned the abstract page instead of an HTML rendering"
            return report

        with open(result.path, "rb") as handle:
            artifact = store.put_stream(handle, kind=HTML)
    finally:
        try:
            os.unlink(result.path)
        except OSError:
            pass

    store.bind(identifier, HTML, artifact, source="arxiv", url=url)
    report.artifact = artifact
    return report
