"""Where else might this paper live?

The upstream projects each hard-coded a retrieval chain inside a download
method, so the chain and the transfer were impossible to test separately and
each connector grew its own slightly different copy. Here the chain only builds
candidate URLs; 'download.py' is the single thing that moves bytes.

Order matters and is not arbitrary:

    identifier-native (arXiv/PMCID)  ->  paper.pdf_url  ->  openaire
    -> core  ->  europepmc  ->  pmc  ->  unpaywall(DOI)

Identifier-native links come first because they are derived from the identifier
itself and cannot be wrong about *which* paper they point at. Unpaywall is last
because it is the only one that needs a DOI-to-URL resolution step and returns
the widest variety of junk (landing pages, embargoed stubs).

Every candidate records where it came from. When a fetch fails, the report says
"tried arXiv, then CORE, then Europe PMC" rather than "no PDF" -- the difference
between "this is paywalled" and "our CORE key is missing" is exactly what a user
needs in order to act.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from urllib.parse import quote

from ..core.ids import ARXIV, DOI, PMCID, PaperId

logger = logging.getLogger(__name__)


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


def resolve_openaire(
    session, identifier: PaperId, *, timeout: float = 20.0, registry=None
) -> list[Candidate]:
    """Ask OpenAIRE for repository copies of a DOI.

    OpenAIRE indexes repository deposits, which is where the green OA copies
    live when the publisher copy is paywalled.
    """
    if identifier.kind != DOI:
        return []
    try:
        if registry is None:
            response = session.get(
                OPENAIRE_API,
                params={"doi": identifier.value, "format": "json"},
                timeout=timeout,
            )
        else:
            with registry.for_url(OPENAIRE_API).slot():
                response = session.get(
                    OPENAIRE_API,
                    params={"doi": identifier.value, "format": "json"},
                    timeout=timeout,
                )
    except Exception as exc:
        logger.debug("openaire lookup failed for %s: %s", identifier.value, exc)
        return []
    if response.status_code != 200:
        return []
    try:
        payload = response.json()
    except ValueError:
        return []
    return _urls_from_blob(payload, identifier, "openaire")


def resolve_unpaywall(
    session, identifier: PaperId, *, email: str = "", timeout: float = 20.0, registry=None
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
    try:
        if registry is None:
            response = session.get(
                url,
                params={"email": email},
                timeout=timeout,
            )
        else:
            with registry.for_url(url).slot():
                response = session.get(
                    url,
                    params={"email": email},
                    timeout=timeout,
                )
    except Exception as exc:
        logger.debug("unpaywall lookup failed for %s: %s", identifier.value, exc)
        return []
    if response.status_code != 200:
        return []
    try:
        payload = response.json()
    except ValueError:
        return []

    out: list[Candidate] = []
    for location in [payload.get("best_oa_location")] + list(payload.get("oa_locations") or []):
        if not isinstance(location, dict):
            continue
        pdf_url = location.get("url_for_pdf") or ""
        if pdf_url:
            out.append(Candidate(url=pdf_url, origin="unpaywall", identifier=identifier))
    return out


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
                if isinstance(value, str) and value.startswith("http"):
                    if key in {"url", "webresourceurl", "downloadurl", "fulltexturl"} and (
                        value.lower().endswith(".pdf") or "/pdf" in value.lower()
                    ):
                        found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str) and node.startswith("http") and node.lower().endswith(".pdf"):
            found.append(node)

    walk(payload)
    return [Candidate(url=url, origin=origin, identifier=identifier) for url in dict.fromkeys(found)]


def resolver_chain() -> tuple[str, ...]:
    """Names of the resolvers, in the order 'ensure' should consult them."""
    return ("openaire", "unpaywall")
