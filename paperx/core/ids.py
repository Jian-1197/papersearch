"""Unified identifier handling.

The two upstream projects each normalised a *different* subset of the same
problem and neither reused the other:

* paper-search-mcp had 'utils.extract_doi' -- one regex, nothing else.
* arxiv-mcp-server had 'arxiv_ids.py' -- thorough, but arXiv-only.

This module is the single place that answers "what did the user point at?".
It normalises arXiv / DOI / PMID / PMCID / OpenAlex / OpenReview / Zenodo / CORE
IDs and keeps the provider-specific canonical form so callers never re-derive it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

ARXIV = "arxiv"
DOI = "doi"
PMID = "pmid"
PMCID = "pmcid"
OPENALEX = "openalex"
OPENREVIEW = "openreview"
ZENODO = "zenodo"
CORE = "core"
UNKNOWN = "unknown"

# --------------------------------------------------------------------------
# arXiv
# --------------------------------------------------------------------------

# New-style (2406.13155[v3]) and old-style (hep-th/9901001[v2]) identifiers.
_ARXIV_RE = re.compile(
    r"^(?P<stem>"
    r"\d{4}\.\d{4,5}"
    r"|[a-z][a-z\-]*(?:\.[a-z]{2})?(?:/[a-z\-]+)?/\d{7}"
    r")(?P<version>v\d+)?$",
    re.IGNORECASE,
)
_ARXIV_PREFIX_RE = re.compile(r"^arxiv:", re.IGNORECASE)
_ARXIV_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?arxiv\.org/(?:abs|pdf|html)/([^?#]+?)(?:\.pdf)?/?$",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# DOI
# --------------------------------------------------------------------------

_DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
_DOI_URL_RE = re.compile(
    r"^(?:https?://)?(?:dx\.)?doi\.org/(10\.[^\s]+)$", re.IGNORECASE
)
_DOI_PREFIX_RE = re.compile(r"^doi:\s*", re.IGNORECASE)

# --------------------------------------------------------------------------
# PubMed
# --------------------------------------------------------------------------

_PMID_RE = re.compile(r"^pmid:\s*(\d{1,9})$", re.IGNORECASE)
_PMID_BARE_RE = re.compile(r"^(\d{1,9})$")
_PMCID_RE = re.compile(r"^(?:pmcid:\s*)?(PMC\d{1,9})$", re.IGNORECASE)
_PUBMED_URL_RE = re.compile(
    r"^(?:https?://)?pubmed\.ncbi\.nlm\.nih\.gov/(\d{1,9})/?(?:[?#].*)?$", re.IGNORECASE
)
_PMC_URL_RE = re.compile(
    r"^(?:https?://)?(?:(?:www\.)?ncbi\.nlm\.nih\.gov/pmc|pmc\.ncbi\.nlm\.nih\.gov)"
    r"/articles/(PMC\d{1,9})(?:[/?#]|$)",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# OpenAlex
# --------------------------------------------------------------------------

_OPENALEX_RE = re.compile(r"^(?:openalex:\s*)?(W\d{4,12})$", re.IGNORECASE)
_OPENALEX_URL_RE = re.compile(
    r"^(?:https?://)?(?:api\.)?openalex\.org/(?:works/)?(W\d{4,12})/?$",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# OpenReview
# --------------------------------------------------------------------------

_OPENREVIEW_PREFIX_RE = re.compile(
    r"^openreview:\s*([A-Za-z0-9_-]{4,128})$", re.IGNORECASE
)
_OPENREVIEW_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?openreview\.net/(?:forum|pdf)\?(?:[^#]*&)?id=([A-Za-z0-9_-]{4,128})(?:[&#].*)?$",
    re.IGNORECASE,
)

# DataCite assigns every arXiv record a DOI of this form. It identifies the
# preprint rather than a published conference/journal version.
_ARXIV_DATACITE_DOI_RE = re.compile(
    r"^10\.48550/arxiv\.(.+)$",
    re.IGNORECASE,
)

# Preprint DOI patterns (strictly scoped so Cold Spring Harbor *published*
# journals under 10.1101/gad.* or 10.1101/gr.* are NOT misclassified).
_PREPRINT_DOI_RES = (
    re.compile(r"^10\.48550/arxiv\.", re.IGNORECASE),
    re.compile(r"^10\.1101/(?:\d{4}\.\d{2}\.\d{2}\.\d+|\d{5,})$", re.IGNORECASE),
    re.compile(r"^10\.2139/ssrn\.", re.IGNORECASE),
    re.compile(r"^10\.21203/rs\.3\.", re.IGNORECASE),
    re.compile(r"^10\.31219/osf\.io/", re.IGNORECASE),
    re.compile(r"^10\.31234/osf\.io/", re.IGNORECASE),
    re.compile(r"^10\.26434/chemrxiv", re.IGNORECASE),
    re.compile(r"^10\.20944/preprints", re.IGNORECASE),
)

_ZENODO_DOI_PREFIX_RE = re.compile(r"^10\.5281/zenodo\.", re.IGNORECASE)
_ZENODO_DOI_RE = re.compile(r"^10\.5281/zenodo\.(\d+)$", re.IGNORECASE)
_ZENODO_PREFIX_RE = re.compile(r"^zenodo:\s*(\d{1,15})$", re.IGNORECASE)
_ZENODO_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?zenodo\.org/records?/(\d{1,15})(?:[/?#].*)?$",
    re.IGNORECASE,
)

_CORE_PREFIX_RE = re.compile(r"^core:\s*(\d{1,15})$", re.IGNORECASE)
_CORE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|api\.)?core\.ac\.uk/(?:v3/)?(?:works|outputs|reader|display)/(\d{1,15})(?:[/?#].*)?$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class PaperId:
    """A parsed identifier.

    Attributes:
        kind: One of the module-level kind constants.
        value: Canonical, provider-ready form (bare arXiv stem, bare DOI,
            bare numeric PMID, 'PMC123', or 'W123').
        version: arXiv version suffix as 'v3' (lowercase), else None.
        raw: The caller's original string, whitespace-stripped.

    'value' never carries a version suffix; 'version' holds it separately so
    that discovery can group revisions while the cache can distinguish them.
    """

    kind: str
    value: str
    version: Optional[str] = None
    raw: str = ""

    @property
    def is_known(self) -> bool:
        return self.kind != UNKNOWN

    @property
    def versioned(self) -> str:
        """Value with the version suffix re-attached (arXiv only)."""
        return f"{self.value}{self.version}" if self.version else self.value

    @property
    def cache_identity(self) -> tuple[str, str, str | None]:
        """Exact binding identity. DOI case is insignificant, OpenReview case is significant."""
        value = self.value.casefold() if self.kind == DOI else self.value
        return self.kind, value, self.version

    @property
    def filesystem_stem(self) -> str:
        """Flat on-disk stem, safe for every kind.

        Legacy arXiv IDs contain '/', which would create an uncreated parent
        directory; 'arxiv_ids.filesystem_arxiv_stem' solved this with '__' and
        the LaTeX cache already used the same convention, so it is kept.
        """
        return self.value.replace("/", "__")

    def __str__(self) -> str:  # pragma: no cover - convenience only
        return f"{self.kind}:{self.versioned}"


def parse_arxiv(raw: str) -> Optional[PaperId]:
    """Parse an arXiv id or arXiv abs/pdf/html URL. Returns None if invalid."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    # Drop query/fragment BEFORE URL matching: the URL pattern is anchored with
    # '$', so a trailing '?context=cs' made the whole match fail and the string
    # fell through to UNKNOWN.
    text = text.split("?", 1)[0].split("#", 1)[0].strip()

    url = _ARXIV_URL_RE.match(text)
    if url:
        text = url.group(1).strip()
    text = _ARXIV_PREFIX_RE.sub("", text).strip()
    text = text[:-4] if text.lower().endswith(".pdf") else text

    match = _ARXIV_RE.match(text.strip("/"))
    if not match:
        return None
    version = match.group("version")
    return PaperId(
        kind=ARXIV,
        value=match.group("stem"),
        version=version.lower() if version else None,
        raw=raw.strip(),
    )


def _trim_doi(value: str) -> str:
    """Strip prose punctuation and unmatched closing parentheses only."""
    value = value.rstrip(".,;")
    extra = value.count(")") - value.count("(")
    while extra > 0 and value.endswith(")"):
        value = value[:-1].rstrip(".,;")
        extra -= 1
    return value


def parse_doi(raw: str) -> Optional[PaperId]:
    """Parse a DOI, doi: URI, or doi.org URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    url = _DOI_URL_RE.match(text)
    if url:
        text = url.group(1)
    text = _DOI_PREFIX_RE.sub("", text).strip()

    match = _DOI_RE.search(text)
    if not match:
        return None
    # Sentence punctuation commonly trails a DOI pasted from prose.
    value = _trim_doi(match.group(0))
    return PaperId(kind=DOI, value=value, raw=raw.strip())


def parse_pmid(raw: str) -> Optional[PaperId]:
    """Parse 'pmid:123', a bare integer, or a PMC article URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None

    pmc = _PMC_URL_RE.match(text)
    if pmc:
        return PaperId(kind=PMCID, value=pmc.group(1).upper(), raw=raw.strip())

    prefixed = _PMID_RE.match(text) or _PUBMED_URL_RE.match(text)
    if prefixed:
        return PaperId(kind=PMID, value=prefixed.group(1), raw=raw.strip())
    if _PMID_BARE_RE.match(text):
        return PaperId(kind=PMID, value=text, raw=raw.strip())
    return None


def parse_pmcid(raw: str) -> Optional[PaperId]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    url = _PMC_URL_RE.match(text)
    if url:
        text = url.group(1)
    match = _PMCID_RE.match(text)
    if not match:
        return None
    return PaperId(kind=PMCID, value=match.group(1).upper(), raw=raw.strip())


def parse_openalex(raw: str) -> Optional[PaperId]:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    url = _OPENALEX_URL_RE.match(text)
    if url:
        return PaperId(kind=OPENALEX, value=url.group(1).upper(), raw=raw.strip())
    match = _OPENALEX_RE.match(text)
    if not match:
        return None
    return PaperId(kind=OPENALEX, value=match.group(1).upper(), raw=raw.strip())


def parse_openreview(raw: str) -> Optional[PaperId]:
    """Parse 'openreview:<id>' or an openreview.net forum/pdf URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    url = _OPENREVIEW_URL_RE.match(text)
    if url:
        return PaperId(kind=OPENREVIEW, value=url.group(1), raw=raw.strip())
    match = _OPENREVIEW_PREFIX_RE.match(text)
    if not match:
        return None
    return PaperId(kind=OPENREVIEW, value=match.group(1), raw=raw.strip())


def parse_zenodo(raw: str) -> Optional[PaperId]:
    """Parse 'zenodo:<id>' or a zenodo.org record URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    url = _ZENODO_URL_RE.match(text)
    if url:
        return PaperId(kind=ZENODO, value=url.group(1), raw=text)
    match = _ZENODO_PREFIX_RE.match(text)
    if not match:
        return None
    return PaperId(kind=ZENODO, value=match.group(1), raw=text)


def parse_zenodo_doi(doi: str) -> Optional[PaperId]:
    """Return a ZENODO PaperId when ``doi`` is a 10.5281/zenodo.<id> DOI."""
    if not isinstance(doi, str):
        return None
    text = doi.strip()
    if not text:
        return None
    parsed_doi = parse_doi(text)
    bare = parsed_doi.value if parsed_doi is not None else text
    match = _ZENODO_DOI_RE.match(bare)
    if not match:
        return None
    return PaperId(kind=ZENODO, value=match.group(1), raw=text)


def parse_core(raw: str) -> Optional[PaperId]:
    """Parse 'core:<id>' or a core.ac.uk works/outputs/reader URL."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    url = _CORE_URL_RE.match(text)
    if url:
        return PaperId(kind=CORE, value=url.group(1), raw=text)
    match = _CORE_PREFIX_RE.match(text)
    if not match:
        return None
    return PaperId(kind=CORE, value=match.group(1), raw=text)


def parse_arxiv_doi(doi: str) -> Optional[PaperId]:
    """Return the arXiv PaperId when 'doi' is an arXiv DataCite DOI (10.48550/arXiv.*)."""
    if not isinstance(doi, str):
        return None
    text = doi.strip()
    if not text:
        return None
    parsed_doi = parse_doi(text)
    bare = parsed_doi.value if parsed_doi is not None else text
    match = _ARXIV_DATACITE_DOI_RE.match(bare)
    if not match:
        return None
    return parse_arxiv(match.group(1))


def normalise_bare_doi(raw: str) -> str:
    """Return a bare lower-cased DOI without URL/prefix/trailing punctuation."""
    text = (raw or "").strip()
    if not text:
        return ""
    parsed = parse_doi(text)
    return (parsed.value if parsed is not None else text).strip().lower()


def is_preprint_doi(doi: str) -> bool:
    """True when ``doi`` belongs to a preprint server rather than a formal venue."""
    cleaned = normalise_bare_doi(doi)
    if not cleaned:
        return False
    return any(pattern.match(cleaned) for pattern in _PREPRINT_DOI_RES)


def is_repository_doi(doi: str) -> bool:
    """True when ``doi`` belongs to a general data/code repository (e.g. Zenodo)."""
    cleaned = normalise_bare_doi(doi)
    return bool(cleaned and _ZENODO_DOI_PREFIX_RE.match(cleaned))


def is_arxiv_doi(doi: str) -> bool:
    """True when 'doi' is arXiv's own DataCite preprint DOI rather than a publisher DOI."""
    return parse_arxiv_doi(doi) is not None


def canonicalize_arxiv_alias(identifier: PaperId) -> PaperId:
    """Convert an arXiv DataCite DOI (10.48550/arXiv.*) to its canonical ARXIV PaperId."""
    if identifier.kind == DOI:
        from_doi = parse_arxiv_doi(identifier.value)
        if from_doi is not None:
            return PaperId(
                kind=ARXIV,
                value=from_doi.value,
                version=from_doi.version,
                raw=identifier.raw or from_doi.raw,
            )
    return identifier


def parse_id(raw: str) -> PaperId:
    """Parse any supported identifier.

    Precedence is deliberate: URL/DOI forms are unambiguous, an arXiv id is
    checked before a bare integer (which could be a PMID) because arXiv ids
    contain a dot and can never be confused with one.

    Anything unrecognised comes back as kind=UNKNOWN with the stripped raw
    string as its value, so callers can still use it as a free-text query.
    """
    if not isinstance(raw, str):
        raise TypeError("identifier must be a string")

    for parser in (
        parse_doi,
        parse_arxiv,
        parse_openreview,
        parse_pmcid,
        parse_openalex,
        parse_zenodo,
        parse_core,
        parse_pmid,
    ):
        parsed = parser(raw)
        if parsed is not None:
            return parsed

    return PaperId(kind=UNKNOWN, value=raw.strip(), raw=raw.strip())


def mentioned_dois(text: str) -> tuple[str, ...]:
    """DOIs in free text are mentions only. They do not identify the enclosing work."""
    return tuple(dict.fromkeys(_trim_doi(m.group(0)) for m in _DOI_RE.finditer(text or "")))


def extract_doi(text: str) -> str:
    """Return the first DOI found anywhere in arbitrary text, or ''.

    Callers assigning a work identity must use a declared DOI field or link.
    Mentions in unrelated text should be kept separately via mentioned_dois().
    """
    if not text:
        return ""
    match = _DOI_RE.search(text)
    return _trim_doi(match.group(0)) if match else ""
