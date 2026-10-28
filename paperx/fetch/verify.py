"""Is this file actually the paper we asked for?

Two independent checks, because each one alone has a known blind spot:

* 'looks_like_pdf' -- magic bytes. Catches the common publisher behaviour of
  answering a PDF request with HTTP 200 and an HTML login or landing page.
* 'title_similarity' -- compares the requested title against the title inside
  the document. Catches the rarer case of a well-formed but *wrong* PDF, which
  magic bytes cannot see.

The second check needs to read text out of the PDF, and 'pypdf' belongs to the
parse layer. So it degrades: with pypdf installed the check runs, without it
'verify_pdf_title' reports that it skipped instead of failing the download.
That keeps the search extra sufficient for fetching, while the stronger
guarantee arrives with the pdf extra.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

#: Below this, two titles are treated as different works. 0.6 is inherited from
#: paper-search-mcp's '_title_similarity', where it was tuned against aggregator
#: metadata that routinely truncates or re-cases titles.
TITLE_SIMILARITY_THRESHOLD = 0.6

#: How much of the first page to read when looking for the title.
_FIRST_PAGE_CHARS = 4000

_PUNCT_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE_RE = re.compile(r"\s+")


@lru_cache(maxsize=1)
def pdf_support_available() -> bool:
    """Whether pypdf is importable. Cached: the answer cannot change mid-run."""
    return importlib.util.find_spec("pypdf") is not None


def looks_like_pdf(head: bytes) -> bool:
    """True when the bytes begin with a PDF header.

    Tolerates a leading UTF-8 BOM and whitespace, which some repository file
    servers prepend; a strict 'startswith(b"%PDF-")' rejected those.
    """
    if not head:
        return False
    probe = head[:1024].replace(b"\xef\xbb\xbf", b"", 1).lstrip()
    return probe.startswith(b"%PDF-")


def normalize_title(value: str) -> str:
    """Fold case, accents, punctuation and whitespace for comparison."""
    if not value:
        return ""
    text = unicodedata.normalize("NFKD", value)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold()
    text = _PUNCT_RE.sub(" ", text)
    return _SPACE_RE.sub(" ", text).strip()


def title_similarity(left: str, right: str) -> float:
    """Similarity in [0, 1] between two titles; 'left' is the reference.

    The score is the larger of a sequence ratio and a token-overlap ratio. One
    number alone is not enough: sequence matching punishes a subtitle being
    appended (common in repository metadata), while token containment ignores
    word order and would match a shuffled title. Taking the maximum means a
    record fails only when *both* views agree it is a different work.

    The overlap divisor is the *reference* token count ('left'), not the
    smaller of the two. Dividing by min made any short reference title a
    perfect subset match for a long unrelated-ish title ('Attention' scored
    1.0 against 'Attention Is All You Need'), letting a tangential title
    verify a wrong file. Dividing by the reference keeps the tolerant
    direction -- a served title that *adds* a subtitle to the reference still
    scores high -- while a served title that is merely a fragment of the
    reference scores low.
    """
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    sequence = SequenceMatcher(None, a, b).ratio()

    tokens_a, tokens_b = set(a.split()), set(b.split())
    if not tokens_a or not tokens_b:
        return sequence
    # Containment measured against the reference ('left'): how much of what
    # we asked for is present in what we were served. A one-token reference
    # saturates containment trivially ('Attention' is inside almost any
    # ML title), so a single-word reference falls back to the sequence ratio
    # -- word order and length still have to agree there.
    if len(tokens_a) >= 2:
        overlap = len(tokens_a & tokens_b) / len(tokens_a)
    else:
        overlap = 0.0
    return max(sequence, overlap)


def titles_match(expected: str, found: str, *, threshold: float = TITLE_SIMILARITY_THRESHOLD) -> bool:
    return title_similarity(expected, found) >= threshold


def _read_title_from_pdf(path: Path) -> str:
    """Best-effort title extraction: document metadata first, then page one."""
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - depends on installed extras
        return ""

    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        logger.debug("could not open %s as a PDF: %s", path, exc)
        return ""

    try:
        metadata = reader.metadata or {}
        title = (metadata.get("/Title") or "").strip()
        # Reject placeholder titles that publishers emit verbatim.
        if title and title.lower() not in {"untitled", "microsoft word", "document"}:
            return title
    except Exception:  # pragma: no cover - malformed metadata
        pass

    try:
        if not reader.pages:
            return ""
        text = reader.pages[0].extract_text() or ""
    except Exception as exc:
        logger.debug("could not extract page 1 of %s: %s", path, exc)
        return ""
    # The title normally sits in the first lines; take the leading block rather
    # than the whole page, which is mostly authors and affiliations.
    return text[:_FIRST_PAGE_CHARS].strip()


def verify_pdf_title(
    path: Path,
    expected_title: str,
    *,
    threshold: float = TITLE_SIMILARITY_THRESHOLD,
) -> bool | None:
    """Compare a downloaded PDF's title against 'expected_title'.

    Returns:
        True  -- the titles match.
        False -- they do not; the caller should reject the file.
        None  -- the check could not run (no pypdf, or no readable title).
                 Missing evidence is not evidence of a mismatch, so callers
                 must treat this as "accept".
    """
    if not expected_title.strip():
        return None
    if not pdf_support_available():
        logger.debug("pypdf is not installed; skipping the PDF title check")
        return None

    found = _read_title_from_pdf(path)
    if not found:
        return None
    return titles_match(expected_title, found, threshold=threshold)
