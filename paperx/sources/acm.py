"""ACM Digital Library -- keyless, served through Crossref.

Since 1 January 2026 the whole ACM Digital Library is open access, and ACM
publishes no search API, so there is no key to ask for. Search is Crossref
restricted to ACM's DOI prefix (10.1145), which covers every ACM-published work
with full bibliographic metadata.

Two consequences of that inheritance, both deliberate:

* 'BASE_URL' and the rate limiter come from CrossRefSearcher. ACM and Crossref
  share api.crossref.org, so core's host-keyed registry hands them the *same*
  gate -- the case a per-connector limiter could not express.
* there is no PDF download here. dl.acm.org serves PDFs behind a Cloudflare
  browser challenge that rejects scripted clients; that belongs to the fetch
  layer's fallback chain, not to search.
"""

from __future__ import annotations

from typing import Any, Optional

from ..core.model import Paper
from .crossref import CrossRefSearcher

ACM_DOI_PREFIX = "10.1145"


class ACMSearcher(CrossRefSearcher):
    """ACM Digital Library search, via Crossref's ACM DOI prefix."""

    name = "acm"
    PDF_URL_TEMPLATE = "https://dl.acm.org/doi/pdf/{doi}"
    PAGE_URL_TEMPLATE = "https://dl.acm.org/doi/{doi}"

    def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
        """Search ACM works by delegating to Crossref with a prefix filter.

        Any caller-supplied 'filter' is preserved and ANDed with the prefix,
        so 'acm + year filter' keeps working.
        """
        extra_filter = (kwargs.pop("filter", "") or "").strip().strip(",").strip()
        prefix_filter = f"prefix:{ACM_DOI_PREFIX}"
        kwargs["filter"] = f"{prefix_filter},{extra_filter}" if extra_filter else prefix_filter

        papers = super().search(query, limit=limit, **kwargs)
        for paper in papers:
            self._to_acm(paper)
        return papers

    def get_paper_by_doi(self, doi: str) -> Optional[Paper]:
        """Look up one ACM work by DOI, rewriting it to ACM's own URLs."""
        paper = super().get_paper_by_doi(self._validate_acm_doi(doi))
        if paper is not None:
            self._to_acm(paper)
        return paper

    def _to_acm(self, paper: Paper) -> None:
        """Re-point a Crossref record at dl.acm.org."""
        paper.source = self.name
        if paper.doi:
            paper.url = self.PAGE_URL_TEMPLATE.format(doi=paper.doi)
            paper.pdf_url = self.PDF_URL_TEMPLATE.format(doi=paper.doi)

    @staticmethod
    def _validate_acm_doi(paper_id: str) -> str:
        doi = (paper_id or "").strip()
        for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
            if doi.lower().startswith(prefix):
                doi = doi[len(prefix):].strip()
                break
        if not doi.startswith(f"{ACM_DOI_PREFIX}/") or not doi[len(ACM_DOI_PREFIX) + 1:]:
            raise ValueError(f"Not an ACM DOI (expected {ACM_DOI_PREFIX}/...): {paper_id}")
        return doi
