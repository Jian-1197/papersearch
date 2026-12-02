"""Fetch the LaTeX source package for an arXiv paper.

Why this exists at all: LaTeX is the highest-fidelity input available for
arXiv papers. A PDF gives you glyphs; the .tex source gives you sections,
equations, tables and figure references as structure. arXiv keeps the source
for essentially every submission, so this is the normal path for reading a
paper well, not a fallback.

The package is a 'tar.gz' (or rarely a plain '.gz' of a single file) containing
'*.tex', '*.bbl', figures and a '.fls'. Extraction has to be paranoid: archive
members can carry absolute paths or '..' segments, and a hostile or merely
sloppy archive must not be able to write outside the destination.
"""

from __future__ import annotations

import gzip
import logging
import os
import tarfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import requests

from ..core.ids import ARXIV, PaperId, canonicalize_arxiv_alias
from ..core.io import is_unsafe_member
from ..core.store import LATEX, Artifact, Store
from .download import DownloadResult, create_session, download_to_tempfile
from .errors import NotAvailable

logger = logging.getLogger(__name__)

ARXIV_EPRINT = "https://arxiv.org/e-print/{stem}"


@dataclass(slots=True)
class LatexReport:
    artifact: Optional[Artifact] = None
    files: list[str] = None  # type: ignore[assignment]
    note: str = ""

    def __post_init__(self) -> None:
        if self.files is None:
            self.files = []

    @property
    def ok(self) -> bool:
        return self.artifact is not None


def fetch_latex(
    identifier: PaperId,
    *,
    store: Store,
    session: Optional[requests.Session] = None,
    deadline: float = 120.0,
    use_cache: bool = True,
    sleep=None,
    registry=None,
) -> LatexReport:
    """Download and store the arXiv source package as a tar archive.

    The artifact stored is the *archive*, not the extracted files: the store is
    content-addressed and byte-oriented, and the parse layer can list members
    from the archive directly. Keeping the archive means one artifact per paper
    rather than a directory tree the store cannot hash.
    """
    report = LatexReport()
    identifier = canonicalize_arxiv_alias(identifier)

    if identifier.kind != ARXIV:
        report.note = "LaTeX source is only available for arXiv identifiers"
        return report

    if use_cache:
        cached = store.lookup(identifier, LATEX)
        if cached is not None:
            report.artifact = cached
            report.files = list(store.lookup_metadata(identifier, LATEX).get("files", []))
            return report

    session = session or create_session()
    url = ARXIV_EPRINT.format(stem=identifier.versioned)
    # arxiv.org is the host the search layer already paces at 3s; sharing the
    # registry is what stops a batch of fetches from bypassing that gate.
    limiter = registry.for_url(url) if registry is not None else None

    download_kwargs: dict = {
        "dest_dir": store.root / "objects",
        "deadline": deadline,
        # arXiv serves a gzip stream here, not a PDF.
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
        logger.info("no LaTeX source for %s: %s", identifier, exc)
        report.note = f"no LaTeX source: {exc}"
        return report

    try:
        members = _inspect_archive(result.path)
        with open(result.path, "rb") as handle:
            artifact = store.put_stream(handle, kind=LATEX)
    finally:
        try:
            os.unlink(result.path)
        except OSError:
            pass

    store.bind(identifier, LATEX, artifact, source="arxiv", url=url, files=members)
    report.artifact = artifact
    report.files = members
    return report


def _inspect_archive(path: Path) -> list[str]:
    """List readable members without extracting anything to disk."""
    names: list[str] = []
    try:
        with tarfile.open(path, "r:*") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                if is_unsafe_member(member.name):
                    logger.warning("skipping unsafe archive member: %r", member.name)
                    continue
                names.append(member.name)
        return names
    except tarfile.TarError:
        pass

    # A small number of arXiv submissions are a single gzipped .tex file rather
    # than a tarball.
    try:
        with gzip.open(path, "rb") as handle:
            handle.read(1024)
        return [path.name]
    except (OSError, EOFError):
        return names
