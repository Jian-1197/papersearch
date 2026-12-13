"""Zotero schema mapping, authoritative ID dual-tracking, and creator splitting."""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Optional

from ..core.ids import (
    is_repository_doi,
    normalise_bare_doi,
    parse_core,
    parse_openalex,
    parse_openreview,
    parse_pmcid,
    parse_pmid,
    parse_zenodo,
    parse_zenodo_doi,
)
from ..core.model import NAME_SUFFIXES, Paper, clean_markup_text
from .rules import clean_venue_name, display_venue, extract_year, is_any_preprint_doi

_PAGE_RANGE_RE = re.compile(r"^([A-Za-z]?\d+)\s*[-–—]+\s*([A-Za-z]?\d+)$")


def normalize_pages(raw: str) -> str:
    """Collapse whitespace and normalize page-range dashes for Zotero metadata."""
    text = " ".join(str(raw or "").split())
    if not text:
        return ""
    match = _PAGE_RANGE_RE.match(text)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return text

_SURNAME_PARTICLES = frozenset(
    {
        "al",
        "bin",
        "da",
        "das",
        "de",
        "del",
        "della",
        "den",
        "der",
        "di",
        "dos",
        "du",
        "el",
        "la",
        "le",
        "st",
        "ter",
        "van",
        "von",
    }
)

ZOTERO_ALLOWED_FIELDS: dict[str, frozenset[str]] = {
    "journalArticle": frozenset(
        {
            "title",
            "abstractNote",
            "publicationTitle",
            "publisher",
            "place",
            "date",
            "volume",
            "issue",
            "section",
            "partNumber",
            "partTitle",
            "pages",
            "series",
            "seriesTitle",
            "seriesText",
            "journalAbbreviation",
            "DOI",
            "citationKey",
            "url",
            "accessDate",
            "PMID",
            "PMCID",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "conferencePaper": frozenset(
        {
            "title",
            "abstractNote",
            "proceedingsTitle",
            "conferenceName",
            "publisher",
            "place",
            "date",
            "eventPlace",
            "volume",
            "issue",
            "numberOfVolumes",
            "pages",
            "series",
            "seriesNumber",
            "DOI",
            "ISBN",
            "citationKey",
            "url",
            "accessDate",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "preprint": frozenset(
        {
            "title",
            "abstractNote",
            "genre",
            "repository",
            "archiveID",
            "place",
            "date",
            "series",
            "seriesNumber",
            "DOI",
            "citationKey",
            "url",
            "accessDate",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "bookSection": frozenset(
        {
            "title",
            "abstractNote",
            "bookTitle",
            "series",
            "seriesNumber",
            "volume",
            "numberOfVolumes",
            "edition",
            "date",
            "publisher",
            "place",
            "originalDate",
            "originalPublisher",
            "originalPlace",
            "format",
            "pages",
            "ISBN",
            "DOI",
            "citationKey",
            "url",
            "accessDate",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "book": frozenset(
        {
            "title",
            "abstractNote",
            "series",
            "seriesNumber",
            "volume",
            "numberOfVolumes",
            "edition",
            "date",
            "publisher",
            "place",
            "originalDate",
            "originalPublisher",
            "originalPlace",
            "format",
            "numPages",
            "ISBN",
            "DOI",
            "citationKey",
            "url",
            "accessDate",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "report": frozenset(
        {
            "title",
            "abstractNote",
            "reportNumber",
            "reportType",
            "institution",
            "place",
            "date",
            "seriesTitle",
            "seriesNumber",
            "pages",
            "DOI",
            "ISBN",
            "citationKey",
            "url",
            "accessDate",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "thesis": frozenset(
        {
            "title",
            "abstractNote",
            "thesisType",
            "university",
            "place",
            "date",
            "series",
            "seriesNumber",
            "numPages",
            "DOI",
            "ISBN",
            "citationKey",
            "url",
            "accessDate",
            "ISSN",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
    "dataset": frozenset(
        {
            "title",
            "abstractNote",
            "identifier",
            "type",
            "versionNumber",
            "date",
            "repository",
            "repositoryLocation",
            "format",
            "DOI",
            "citationKey",
            "url",
            "accessDate",
            "archive",
            "archiveLocation",
            "shortTitle",
            "language",
            "libraryCatalog",
            "callNumber",
            "rights",
            "extra",
        }
    ),
}

_ENTRY_TO_ZOTERO_TYPE: dict[str, str] = {
    "article": "journalArticle",
    "inproceedings": "conferencePaper",
    "incollection": "bookSection",
    "book": "book",
    "techreport": "report",
    "phdthesis": "thesis",
    "misc": "preprint",
    "dataset": "dataset",
}


def determine_publication_status(paper: Paper, entry_type: str) -> str:
    pub_type = paper.biblio.pub_type.lower()
    crossref_type = paper.biblio.crossref_type.lower()

    if entry_type == "dataset" or is_repository_doi(paper.doi):
        return "repository_item"
    if paper.source == "zenodo":
        has_formal_pub_doi = bool(
            paper.doi and not is_any_preprint_doi(paper.doi) and not is_repository_doi(paper.doi)
        )
        if not (has_formal_pub_doi and entry_type in {"inproceedings", "article", "incollection", "book", "techreport", "phdthesis"}):
            return "repository_item"
    if entry_type == "misc" or pub_type == "preprint" or crossref_type == "posted-content" or paper.source == "arxiv":
        return "preprint"
    if paper.doi and is_any_preprint_doi(paper.doi):
        return "preprint"
    has_pub_doi = bool(paper.doi and not is_any_preprint_doi(paper.doi) and not is_repository_doi(paper.doi))
    if has_pub_doi or paper.source == "europepmc":
        return "published"
    if paper.biblio.venue_status.lower() == "accepted" or display_venue(paper, entry_type):
        return "accepted_no_doi"
    if paper.source == "core":
        if paper.arxiv_id() is not None:
            return "preprint"
        return "repository_item"
    return "preprint"


def _extract_pmid(paper: Paper) -> str:
    parsed = parse_pmid(paper.external_ids.pmid) if paper.external_ids.pmid else None
    if parsed is not None:
        return parsed.value
    if paper.source == "europepmc" or paper.paper_id.lower().startswith("pmid:"):
        parsed_pid = parse_pmid(paper.paper_id)
        if parsed_pid is not None and parsed_pid.kind == "pmid":
            return parsed_pid.value
    return ""


def _extract_pmcid(paper: Paper) -> str:
    for candidate in (paper.external_ids.pmcid, paper.paper_id if paper.source == "europepmc" else ""):
        parsed = parse_pmcid(candidate) if candidate else None
        if parsed is not None:
            return parsed.value
    return ""


def _extract_openalex_id(paper: Paper, preprint: Optional[Paper]) -> str:
    for candidate in (
        paper.external_ids.openalex_id,
        preprint.external_ids.openalex_id if preprint is not None else "",
        paper.paper_id if paper.source == "openalex" else "",
    ):
        parsed = parse_openalex(candidate) if candidate else None
        if parsed is not None:
            return parsed.value
    return ""


def _extract_openreview_id(paper: Paper, preprint: Optional[Paper]) -> str:
    for candidate in (
        paper.external_ids.openreview_id,
        preprint.external_ids.openreview_id if preprint is not None else "",
    ):
        if candidate:
            parsed = parse_openreview(candidate)
            return parsed.value if parsed is not None else candidate
    if paper.source == "openreview" and paper.paper_id:
        parsed = parse_openreview(paper.paper_id)
        return parsed.value if parsed is not None else paper.paper_id
    return ""


def _extract_zenodo_id(paper: Paper, preprint: Optional[Paper]) -> str:
    for candidate in (
        paper.external_ids.zenodo_id,
        preprint.external_ids.zenodo_id if preprint is not None else "",
    ):
        if candidate:
            if candidate.isdigit():
                return candidate
            parsed = parse_zenodo(candidate)
            if parsed is not None:
                return parsed.value
    for candidate in (paper.paper_id, paper.url):
        parsed = parse_zenodo(candidate) if candidate else None
        if parsed is not None:
            return parsed.value
    if paper.doi:
        from_doi = parse_zenodo_doi(paper.doi)
        if from_doi is not None:
            return from_doi.value
    if paper.source == "zenodo" and paper.paper_id.isdigit():
        return paper.paper_id
    return ""


def _extract_core_id(paper: Paper, preprint: Optional[Paper]) -> str:
    for candidate in (
        paper.external_ids.core_id,
        preprint.external_ids.core_id if preprint is not None else "",
    ):
        if candidate:
            if candidate.isdigit():
                return candidate
            parsed = parse_core(candidate)
            if parsed is not None:
                return parsed.value
    parsed = parse_core(paper.paper_id) if paper.paper_id else None
    if parsed is not None:
        return parsed.value
    if paper.source == "core" and paper.paper_id.isdigit():
        return paper.paper_id
    return ""


def build_identifiers_payload(
    paper: Paper,
    preprint: Optional[Paper],
    pub_status: str,
) -> dict[str, str]:
    published_doi = ""
    preprint_doi = paper.preprint.preprint_doi or (
        preprint.preprint.preprint_doi if preprint is not None else ""
    )

    raw_doi = (paper.doi or "").strip()
    if raw_doi:
        if is_any_preprint_doi(raw_doi):
            if not preprint_doi:
                preprint_doi = raw_doi
        elif pub_status in {"published", "repository_item"}:
            published_doi = raw_doi

    if not preprint_doi and preprint is not None and preprint.doi and is_any_preprint_doi(preprint.doi):
        preprint_doi = preprint.doi.strip()

    arx = paper.arxiv_id() or (preprint.arxiv_id() if preprint is not None else None)
    arxiv_id = arx.value if arx is not None else paper.external_ids.arxiv_id

    pmid = _extract_pmid(paper)
    pmcid = _extract_pmcid(paper)
    openalex_id = _extract_openalex_id(paper, preprint)
    openreview_id = _extract_openreview_id(paper, preprint)
    zenodo_id = _extract_zenodo_id(paper, preprint)
    core_id = _extract_core_id(paper, preprint)

    magic_wand_id = ""
    magic_wand_kind = ""
    if pub_status == "published":
        if published_doi:
            magic_wand_id = published_doi
            magic_wand_kind = "doi"
        elif pmid:
            magic_wand_id = pmid
            magic_wand_kind = "pmid"
    elif pub_status == "repository_item":
        if published_doi:
            magic_wand_id = published_doi
            magic_wand_kind = "doi"
    elif pub_status == "preprint":
        if arxiv_id:
            magic_wand_id = arxiv_id
            magic_wand_kind = "arxiv"
        elif preprint_doi:
            magic_wand_id = preprint_doi
            magic_wand_kind = "doi"
        elif pmid:
            magic_wand_id = pmid
            magic_wand_kind = "pmid"

    out = {
        "magic_wand_id": magic_wand_id,
        "magic_wand_kind": magic_wand_kind,
        "published_doi": published_doi,
        "preprint_doi": preprint_doi,
        "arxiv_id": arxiv_id,
        "pmid": pmid,
        "pmcid": pmcid,
        "openalex_id": openalex_id,
        "openreview_id": openreview_id,
        "zenodo_id": zenodo_id,
        "core_id": core_id,
    }
    return {k: v for k, v in out.items() if v or k in {"magic_wand_id", "magic_wand_kind"}}


_MAGIC_WAND_SUPPRESS_CODES = frozenset(
    {
        "CROSS_SOURCE_TITLE_MISMATCH",
        "CROSS_SOURCE_AUTHOR_MISMATCH",
        "MULTIPLE_PUBLISHED_CANDIDATES",
        "PUBLICATION_IDENTITY_CONFLICT",
        "UNCORROBORATED_TITLE_UPGRADE",
        "INSTITUTIONAL_AUTHOR_ANOMALY",
        "SUSPICIOUS_DOI_PROVENANCE",
    }
)


def apply_magic_wand_guard(
    identifiers: dict[str, str],
    verification: dict[str, Any],
) -> bool:
    """Suppress ``magic_wand_id`` when high-risk identity or authenticity conflicts exist.

    Keeps ``published_doi`` and ``verification_urls`` intact so users can still
    verify the candidate via Chrome DevTools MCP before manual import.
    """
    if not identifiers.get("magic_wand_id"):
        return False
    codes = {str(w.get("code") or "") for w in (verification.get("warnings") or [])}
    if not (codes & _MAGIC_WAND_SUPPRESS_CODES):
        return False
    identifiers["magic_wand_id"] = ""
    identifiers["magic_wand_kind"] = ""
    checks = verification.setdefault("checks", {})
    if isinstance(checks, dict):
        checks["magic_wand_suppressed"] = True
    return True


def _is_latin_letter(ch: str) -> bool:
    if "A" <= ch <= "Z" or "a" <= ch <= "z":
        return True
    return unicodedata.name(ch, "").startswith("LATIN ")


def _is_middle_initial(token: str) -> bool:
    core = token.rstrip(".")
    if not core:
        return False
    return len(core) == 1 and core.isalpha() and _is_latin_letter(core)


def split_flat_author(raw: str) -> tuple[dict[str, str], bool]:
    """Split a flat author string into Zotero creator dict + ambiguity flag."""
    text = unicodedata.normalize("NFC", " ".join((raw or "").split()).strip())
    if not text:
        return {"creatorType": "author", "name": ""}, True

    if "," in text:
        family, given = [part.strip() for part in text.split(",", 1)]
        if family and given:
            return {"creatorType": "author", "firstName": given, "lastName": family}, False
        return {"creatorType": "author", "name": text}, True

    tokens = text.split()
    if len(tokens) == 1:
        return {"creatorType": "author", "name": text}, True

    work = list(tokens)
    suffix = ""
    while len(work) > 1 and (
        (work[-1].isdigit() and len(work[-1]) == 4)
        or re.sub(r"[^a-z]", "", work[-1].lower()) in NAME_SUFFIXES
    ):
        tok = work.pop()
        if not tok.isdigit():
            suffix = f"{tok} {suffix}".strip()

    if len(work) == 1:
        return {"creatorType": "author", "name": text}, True

    split_idx = len(work) - 1
    while split_idx > 1 and work[split_idx - 1].lower().rstrip(".") in _SURNAME_PARTICLES:
        split_idx -= 1

    first = " ".join(work[:split_idx]).strip()
    last = " ".join(work[split_idx:]).strip()
    if suffix:
        last = f"{last} {suffix}".strip()

    has_non_latin = any(ch.isalpha() and not _is_latin_letter(ch) for ch in text)
    has_particle = any(tok.lower().rstrip(".") in _SURNAME_PARTICLES for tok in work[1:-1])
    non_initial_words = [work[0], *[tok for tok in work[1:-1] if not _is_middle_initial(tok)], work[-1]]
    ambiguous = has_non_latin or has_particle or len(non_initial_words) >= 4
    return {"creatorType": "author", "firstName": first, "lastName": last}, ambiguous


def build_zotero_creators(paper: Paper) -> tuple[list[dict[str, str]], dict[str, Any]]:
    if paper.structured_authors:
        creators = [author.to_zotero_dict() for author in paper.structured_authors]
        if creators:
            return creators, {"mode": "native", "ambiguous_authors": []}

    creators = []
    ambiguous: list[str] = []
    for raw in paper.authors:
        creator, is_ambig = split_flat_author(raw)
        creators.append(creator)
        if is_ambig:
            ambiguous.append(raw)
    mode = "none" if not creators else "heuristic"
    return creators, {"mode": mode, "ambiguous_authors": ambiguous}


def extract_zotero_date(paper: Paper) -> str:
    if paper.biblio.published_date_str:
        return paper.biblio.published_date_str
    if paper.biblio.bibtex_year.isdigit():
        return paper.biblio.bibtex_year
    if paper.published_date is not None:
        if hasattr(paper.published_date, "strftime"):
            return paper.published_date.strftime("%Y-%m-%d")  # type: ignore[union-attr]
        return str(paper.published_date)[:10]
    year = extract_year(paper)
    return str(year) if year else ""


def infer_preprint_repository(paper: Paper, identifiers: dict[str, str]) -> str:
    if paper.repository:
        return paper.repository
    if identifiers.get("arxiv_id") or paper.source == "arxiv":
        return "arXiv"
    doi = normalise_bare_doi(identifiers.get("preprint_doi") or paper.doi)
    if doi.startswith("10.1101/"):
        return "bioRxiv / medRxiv"
    if doi.startswith("10.2139/ssrn"):
        return "SSRN"
    if doi.startswith("10.21203/rs.3."):
        return "Research Square"
    if doi.startswith("10.26434/chemrxiv"):
        return "ChemRxiv"
    if paper.source == "openreview":
        return "OpenReview"
    return ""


def _add_pages_or_article_number(
    raw_fields: dict[str, Any],
    pages: str,
    article_number: str,
    *,
    article_hint: str,
    field_warnings: list[dict[str, str]],
) -> None:
    if pages:
        raw_fields["pages"] = pages
    elif article_number:
        raw_fields["pages"] = article_number
        field_warnings.append(
            {
                "code": "ARTICLE_NUMBER_AS_PAGES",
                "severity": "medium",
                "message": article_hint.format(article_number=article_number),
                "hint": "Confirm whether your citation style expects the article number in 'pages'.",
            }
        )


def build_zotero_payload(
    paper: Paper,
    entry_type: str,
    pub_status: str,
    identifiers: dict[str, str],
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, str]]]:
    field_warnings: list[dict[str, str]] = []

    if pub_status == "repository_item":
        zot_type = (
            "dataset"
            if paper.resource_type in {"dataset", "software"} or is_repository_doi(paper.doi)
            else "report"
        )
    elif pub_status == "preprint":
        zot_type = "preprint"
    else:
        zot_type = _ENTRY_TO_ZOTERO_TYPE.get(entry_type, "journalArticle")

    creators, creator_meta = build_zotero_creators(paper)
    venue = display_venue(paper, entry_type)
    date_str = extract_zotero_date(paper)
    pages = normalize_pages(paper.biblio.pages)
    issn = paper.biblio.issn[0] if paper.biblio.issn else ""
    isbn = paper.biblio.isbn[0] if paper.biblio.isbn else ""

    raw_fields: dict[str, Any] = {
        "title": clean_markup_text(paper.title),
        "abstractNote": clean_markup_text(paper.abstract),
        "date": date_str,
        "url": paper.url.strip(),
    }

    if zot_type == "journalArticle":
        raw_fields["publicationTitle"] = venue
        raw_fields["publisher"] = paper.biblio.publisher
        if paper.biblio.volume:
            raw_fields["volume"] = paper.biblio.volume
        if paper.biblio.issue:
            raw_fields["issue"] = paper.biblio.issue
        _add_pages_or_article_number(
            raw_fields,
            pages,
            paper.biblio.article_number,
            article_hint="Journal uses article-number {article_number!r} with no traditional page range; placed into Zotero 'pages'.",
            field_warnings=field_warnings,
        )
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
        if identifiers.get("pmid"):
            raw_fields["PMID"] = identifiers["pmid"]
        if identifiers.get("pmcid"):
            raw_fields["PMCID"] = identifiers["pmcid"]
    elif zot_type == "conferencePaper":
        raw_fields["proceedingsTitle"] = venue
        conf_short = paper.biblio.event or clean_venue_name(paper.biblio.raw_venue)
        if conf_short and conf_short.lower() != venue.lower():
            raw_fields["conferenceName"] = conf_short
        raw_fields["publisher"] = paper.biblio.publisher
        if paper.biblio.volume and not (date_str[:4].isdigit() and paper.biblio.volume == date_str[:4]):
            raw_fields["volume"] = paper.biblio.volume
        if paper.biblio.issue:
            raw_fields["issue"] = paper.biblio.issue
        _add_pages_or_article_number(
            raw_fields,
            pages,
            paper.biblio.article_number,
            article_hint="Proceedings uses article-number {article_number!r} with no page range; placed into Zotero 'pages'.",
            field_warnings=field_warnings,
        )
        if isbn:
            raw_fields["ISBN"] = isbn
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
    elif zot_type == "bookSection":
        raw_fields["bookTitle"] = venue
        raw_fields["publisher"] = paper.biblio.publisher
        if paper.biblio.volume:
            raw_fields["volume"] = paper.biblio.volume
        if pages:
            raw_fields["pages"] = pages
        if isbn:
            raw_fields["ISBN"] = isbn
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
    elif zot_type == "book":
        raw_fields["publisher"] = paper.biblio.publisher
        if paper.biblio.volume:
            raw_fields["volume"] = paper.biblio.volume
        if isbn:
            raw_fields["ISBN"] = isbn
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
    elif zot_type == "preprint":
        repo = infer_preprint_repository(paper, identifiers)
        if repo:
            raw_fields["repository"] = repo
        if identifiers.get("arxiv_id"):
            raw_fields["archiveID"] = f"arXiv:{identifiers['arxiv_id']}"
            raw_fields["url"] = f"https://arxiv.org/abs/{identifiers['arxiv_id']}"
        elif identifiers.get("openreview_id"):
            raw_fields["archiveID"] = f"OpenReview:{identifiers['openreview_id']}"
        if identifiers.get("preprint_doi"):
            raw_fields["DOI"] = identifiers["preprint_doi"]
    elif zot_type == "report":
        if paper.biblio.publisher:
            raw_fields["institution"] = paper.biblio.publisher
        if paper.source == "core":
            raw_fields["libraryCatalog"] = "CORE"
        if pages:
            raw_fields["pages"] = pages
        if isbn:
            raw_fields["ISBN"] = isbn
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
    elif zot_type == "thesis":
        if paper.biblio.publisher:
            raw_fields["university"] = paper.biblio.publisher
        if isbn:
            raw_fields["ISBN"] = isbn
        if issn:
            raw_fields["ISSN"] = issn
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]
    elif zot_type == "dataset":
        if paper.source == "zenodo" or identifiers.get("zenodo_id"):
            raw_fields["repository"] = "Zenodo"
        if identifiers.get("zenodo_id"):
            raw_fields["identifier"] = f"zenodo:{identifiers['zenodo_id']}"
        if identifiers.get("published_doi"):
            raw_fields["DOI"] = identifiers["published_doi"]

    allowed = ZOTERO_ALLOWED_FIELDS[zot_type]
    filtered_fields = {
        k: v for k, v in raw_fields.items() if k in allowed and v not in (None, "", [])
    }
    return {
        "itemType": zot_type,
        "creators": creators,
        **filtered_fields,
    }, creator_meta, field_warnings


def choose_pdf_lookup_id(identifiers: dict[str, str], paper: Paper) -> str:
    if identifiers.get("arxiv_id"):
        return identifiers["arxiv_id"]
    if identifiers.get("pmcid"):
        return identifiers["pmcid"]
    if identifiers.get("published_doi"):
        return identifiers["published_doi"]
    if identifiers.get("preprint_doi"):
        return identifiers["preprint_doi"]
    if identifiers.get("pmid"):
        return f"pmid:{identifiers['pmid']}"
    if identifiers.get("openreview_id"):
        return f"openreview:{identifiers['openreview_id']}"
    return paper.paper_id
