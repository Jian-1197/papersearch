"""Text normalization shared by matching, metadata and document checks."""

import html
import re
import unicodedata
from typing import Iterable

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v", "phd", "md"})
_JATS_ABSTRACT_HEADER_RE = re.compile(
    r"^\s*<(?:jats:)?title[^>]*>\s*abstract\s*</(?:jats:)?title>\s*",
    re.IGNORECASE,
)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:(?:jats:)?(?:p|sec|title|abstract|list|list-item|def-list|def-item)|"
    r"p|div|br|li|ul|ol|h[1-6]|tr|td|th|blockquote)\b[^>]*>",
    re.IGNORECASE,
)
_XML_TAG_RE = re.compile(r"<[^>]+>")


def clean_markup_text(raw: str) -> str:
    """Strip JATS/XML/HTML tags and entities while normalizing whitespace."""
    text = str(raw or "")
    if not text:
        return ""
    if "<" in text:
        text = _JATS_ABSTRACT_HEADER_RE.sub("", text)
        text = _BLOCK_TAG_RE.sub(" ", text)
        text = _XML_TAG_RE.sub("", text)
    if "&" in text:
        text = html.unescape(text)
    return " ".join(text.split()).strip()


def _ascii_fold(text: str) -> str:
    """Fold Unicode accents into plain ASCII lowercase."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return decomposed.encode("ascii", "ignore").decode("ascii").lower()


def normalize_title_key(title: str) -> str:
    """Normalise a title for cross-source matching and title verification."""
    folded = _ascii_fold(title)
    return _NON_ALNUM_RE.sub(" ", folded).strip()


def author_surname(author: str) -> str:
    """Extract a normalised surname from 'Given Family' or 'Family, Given'."""
    raw = (author or "").strip()
    if not raw:
        return ""
    if "," in raw:
        candidate = raw.split(",", 1)[0].strip()
    else:
        tokens = [tok for tok in raw.split() if tok]
        while len(tokens) > 1 and (
            (tokens[-1].isdigit() and len(tokens[-1]) == 4)
            or _NON_ALNUM_RE.sub("", _ascii_fold(tokens[-1])) in NAME_SUFFIXES
        ):
            tokens.pop()
        candidate = tokens[-1] if tokens else ""
    return _NON_ALNUM_RE.sub("", _ascii_fold(candidate))


def first_author_surname(authors: Iterable[str]) -> str:
    """Normalised surname of the first author, or '' when absent."""
    for author in authors:
        surname = author_surname(author)
        if surname:
            return surname
    return ""
