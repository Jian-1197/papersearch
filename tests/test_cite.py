"""Offline tests for citation resolution, BibTeX/RIS formatting, and CS source enrichments."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from paperx.cite import (
    META_SCHEMA_VERSION,
    cite_many,
    format_bibtex,
    format_ris,
    infer_entry_type,
    make_citekey,
)
from paperx.cli import app
from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK
from paperx.core.ids import parse_id
from paperx.core.model import Paper
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.core.store import META, PDF, Store
from paperx.sources.acm import ACMSearcher
from paperx.sources.arxiv import ArxivSearcher
from paperx.sources.crossref import CrossRefSearcher
from paperx.sources.europepmc import EuropePMCSearcher
from paperx.sources.openalex import OpenAlexSearcher
from paperx.sources.openreview import OpenReviewSearcher


# ------------------------------------------------------------------ test doubles


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        content: bytes | str = b"",
        json_data: Any = None,
        text: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.content = content.encode("utf-8") if isinstance(content, str) else content
        self._json_data = json_data
        self.text = text if text is not None else self.content.decode("utf-8", "replace")

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no JSON")
        return self._json_data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import requests

            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class _FakeSession:
    def __init__(self, *responses: _FakeResponse) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.auth: Any = None

    def get(self, url: str, params: Any = None, headers: Any = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append({"url": url, "params": params, "headers": headers})
        if not self._responses:
            raise AssertionError(f"unexpected request to {url}")
        return self._responses.pop(0)


def _zero_registry() -> RateLimiterRegistry:
    from paperx.core.config import Settings

    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


# ------------------------------------------------------------------ connector enrichments


class TestConnectorEnrichments:
    def test_arxiv_extracts_journal_ref_comment_doi_and_uses_id_list(self):
        feed = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
          <entry>
            <id>http://arxiv.org/abs/2305.18290v2</id>
            <updated>2023-12-01T00:00:00Z</updated>
            <published>2023-05-29T00:00:00Z</published>
            <title>Direct Preference Optimization:\n Your Language Model is Secretly a Reward Model</title>
            <summary>An abstract.</summary>
            <author><name>Rafael Rafailov</name></author>
            <arxiv:doi>10.5555/3666122.3668460</arxiv:doi>
            <arxiv:journal_ref>NeurIPS 2023</arxiv:journal_ref>
            <arxiv:comment>Accepted at NeurIPS 2023 (Oral)</arxiv:comment>
            <arxiv:primary_category term="cs.LG" scheme="http://arxiv.org/schemas/atom"/>
            <category term="cs.LG" scheme="http://arxiv.org/schemas/atom"/>
            <link title="pdf" href="http://arxiv.org/pdf/2305.18290v2" rel="related" type="application/pdf"/>
          </entry>
        </feed>"""
        session = _FakeSession(_FakeResponse(200, content=feed))
        src = ArxivSearcher(registry=_zero_registry(), session=session)
        paper = src.get_paper_by_id("2305.18290v2")
        assert paper is not None
        assert session.calls[0]["params"] == {"id_list": "2305.18290v2"}
        assert paper.doi == "10.5555/3666122.3668460"
        assert paper.extra["journal_ref"] == "NeurIPS 2023"
        assert paper.extra["comment"] == "Accepted at NeurIPS 2023 (Oral)"
        assert paper.extra["primary_category"] == "cs.LG"
        assert paper.extra["arxiv_id"] == "2305.18290"
        assert "\n" not in paper.title

    def test_arxiv_year_filter(self):
        empty = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        session = _FakeSession(_FakeResponse(200, content=empty))
        src = ArxivSearcher(registry=_zero_registry(), session=session)
        src.search("diffusion", limit=5, year=2024)
        q = session.calls[0]["params"]["search_query"]
        assert "submittedDate:[202401010000 TO 202412312359]" in q

    def test_openreview_filters_rejected_and_extracts_bibtex_and_venueid(self):
        notes = [
            {
                "id": "acc123",
                "forum": "acc123",
                "readers": ["everyone"],
                "pdate": 1705363200000,
                "content": {
                    "title": {"value": "Accepted Paper"},
                    "authors": {"value": ["Alice Smith"]},
                    "abstract": {"value": "Good paper."},
                    "pdf": {"value": "/pdf/acc123.pdf"},
                    "venue": {"value": "ICLR 2024 oral"},
                    "venueid": {"value": "ICLR.cc/2024/Conference"},
                    "_bibtex": {
                        "value": "@inproceedings{smith2024accepted, title={Accepted Paper}, booktitle={The Twelfth International Conference on Learning Representations}, year={2024}}"
                    },
                },
            },
            {
                "id": "rej456",
                "forum": "rej456",
                "readers": ["everyone"],
                "content": {
                    "title": {"value": "Rejected Paper"},
                    "authors": {"value": ["Bob Jones"]},
                    "abstract": {"value": "Rejected."},
                    "venue": {"value": "Submitted to ICLR 2024"},
                    "venueid": {"value": "ICLR.cc/2024/Conference/Rejected_Submission"},
                },
            },
            {
                "id": "wdr789",
                "forum": "wdr789",
                "readers": ["everyone"],
                "content": {
                    "title": {"value": "Withdrawn Paper"},
                    "authors": {"value": ["Carol Lee"]},
                    "abstract": {"value": "Withdrawn."},
                    "venue": {"value": "ICLR 2024 Conference Withdrawn Submission"},
                    "venueid": {"value": "ICLR.cc/2024/Conference/Withdrawn_Submission"},
                },
            },
        ]
        session = _FakeSession(_FakeResponse(200, json_data={"notes": notes}))
        src = OpenReviewSearcher(registry=_zero_registry(), session=session)
        papers = src.search("paper", limit=10)
        assert [p.paper_id for p in papers] == ["acc123"]
        assert papers[0].venue == "ICLR 2024 oral"
        assert papers[0].extra["venue_status"] == "accepted"
        assert papers[0].extra["pub_type"] == "inproceedings"
        assert "The Twelfth International Conference" in papers[0].extra["bibtex"]

        # Opt-in include_rejected keeps all three.
        session2 = _FakeSession(_FakeResponse(200, json_data={"notes": notes}))
        src2 = OpenReviewSearcher(registry=_zero_registry(), session=session2)
        assert len(src2.search("paper", limit=10, include_rejected=True)) == 3

        # get_paper_by_id hits /notes?id=...
        session3 = _FakeSession(_FakeResponse(200, json_data={"notes": [notes[0]]}))
        src3 = OpenReviewSearcher(registry=_zero_registry(), session=session3)
        single = src3.get_paper_by_id("acc123")
        assert single is not None and single.paper_id == "acc123"
        assert session3.calls[0]["params"] == {"id": "acc123"}

    def test_openalex_extracts_venue_biblio_locations_and_year_filter(self):
        work = {
            "id": "https://openalex.org/W4200000001",
            "title": "Deep Residual Learning for Image Recognition",
            "doi": "https://doi.org/10.48550/arXiv.1512.03385",
            "publication_date": "2016-06-01",
            "type": "article",
            "type_crossref": "proceedings-article",
            "authorships": [{"author": {"display_name": "Kaiming He"}}],
            "biblio": {"volume": "1", "issue": "2", "first_page": "770", "last_page": "778"},
            "primary_location": {
                "source": {"display_name": "arXiv (Cornell University)", "type": "repository"},
                "landing_page_url": "https://arxiv.org/abs/1512.03385",
                "pdf_url": "https://arxiv.org/pdf/1512.03385",
                "version": "submittedVersion",
            },
            "locations": [
                {
                    "source": {
                        "display_name": "2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)",
                        "type": "conference",
                        "host_organization_name": "IEEE",
                    },
                    "doi": "https://doi.org/10.1109/CVPR.2016.90",
                    "version": "publishedVersion",
                },
                {
                    "source": {"display_name": "arXiv (Cornell University)", "type": "repository"},
                    "landing_page_url": "https://arxiv.org/abs/1512.03385",
                    "version": "submittedVersion",
                },
            ],
            "open_access": {"is_oa": True},
        }
        session = _FakeSession(_FakeResponse(200, json_data={"results": [work]}))
        src = OpenAlexSearcher(registry=_zero_registry(), session=session)
        papers = src.search("resnet", limit=5, year=2016)
        assert session.calls[0]["params"]["filter"] == "publication_year:2016"
        assert len(papers) == 1
        p = papers[0]
        assert p.doi == "10.1109/CVPR.2016.90"
        assert p.venue == "2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)"
        assert p.extra["pub_type"] == "inproceedings"
        assert p.extra["pages"] == "770--778"
        assert p.extra["arxiv_id"] == "1512.03385"
        assert p.extra["published_doi"] == "10.1109/CVPR.2016.90"

    def test_crossref_and_acm_year_filter_and_event_extraction(self):
        payload = {
            "message": {
                "items": [
                    {
                        "DOI": "10.1145/3600006.3613142",
                        "type": "proceedings-article",
                        "title": ["vLLM: Easy, Fast, and Cheap LLM Serving"],
                        "author": [{"given": "Woosuk", "family": "Kwon"}],
                        "published": {"date-parts": [[2023, 10, 23]]},
                        "container-title": ["Proceedings of the 29th Symposium on Operating Systems Principles"],
                        "event": {"name": "SOSP '23"},
                        "article-number": "42",
                        "page": "611-626",
                        "publisher": "ACM",
                    }
                ]
            }
        }
        session = _FakeSession(_FakeResponse(200, json_data=payload))
        acm = ACMSearcher(registry=_zero_registry(), session=session)
        papers = acm.search("vllm", limit=5, year=2023)
        assert (
            session.calls[0]["params"]["filter"]
            == "prefix:10.1145,from-pub-date:2023-01-01,until-pub-date:2023-12-31"
        )
        assert papers[0].extra["pub_type"] == "inproceedings"
        assert papers[0].extra["event"] == "SOSP '23"
        assert papers[0].extra["article_number"] == "42"

        # Crossref native BibTeX helper
        cr_session = _FakeSession(
            _FakeResponse(200, text="@inproceedings{kwon2023, title={vLLM}}")
        )
        cr = CrossRefSearcher(registry=_zero_registry(), session=cr_session)
        bib = cr.get_bibtex_by_doi("10.1145/3600006.3613142")
        assert bib is not None and bib.startswith("@inproceedings")

    def test_europepmc_get_paper_by_id(self):
        payload = {
            "resultList": {
                "result": [
                    {
                        "source": "MED",
                        "id": "12345678",
                        "title": "Biomedical Study",
                        "authorList": {"author": [{"fullName": "Jane Doe"}]},
                        "pubYear": "2023",
                        "journalTitle": "Nature Methods",
                        "journalVolume": "20",
                        "issue": "5",
                        "pageInfo": "100-110",
                        "doi": "10.1038/s41592-023-00001-x",
                    }
                ]
            }
        }
        session = _FakeSession(_FakeResponse(200, json_data=payload))
        src = EuropePMCSearcher(registry=_zero_registry(), session=session)
        p = src.get_paper_by_id("12345678")
        assert p is not None
        assert session.calls[0]["params"]["query"] == "EXT_ID:12345678"
        assert p.venue == "Nature Methods"
        assert p.extra["volume"] == "20"
        assert p.extra["pages"] == "100-110"


# ------------------------------------------------------------------ BibTeX / RIS formatting


class TestFormatting:
    def test_inproceedings_bibtex_formatting_and_case_protection(self):
        paper = Paper(
            title="LoRA: Low-Rank Adaptation of 3D LLMs & PyTorch Models ($O(n)$)",
            source="crossref",
            authors=["Edward J. Hu", "Shen, Yelong"],
            published_date=datetime(2022, 4, 25),
            doi="10.1145/3600006.3613142",
            venue="Proceedings of the 2022 Conference on ML",
            extra={
                "pub_type": "inproceedings",
                "pages": "101-120",
                "publisher": "ACM & IEEE",
            },
        )
        bib = format_bibtex(paper)
        assert bib.startswith("@inproceedings{hu2022lora,")
        assert "booktitle = {Proceedings of the 2022 Conference on ML}," in bib
        assert "{LoRA}:" in bib
        assert "Low-Rank" in bib and "{Low-Rank}" not in bib
        assert "{3D}" in bib
        assert "{LLMs}" in bib
        assert "{PyTorch}" in bib
        assert r"\&" in bib
        assert "($O(n)$)" in bib
        assert "pages = {101--120}," in bib
        assert r"publisher = {ACM \& IEEE}," in bib
        assert "doi = {10.1145/3600006.3613142}," in bib

    def test_lowercase_openalex_venue_is_title_cased_and_year_volume_dropped(self):
        paper = Paper(
            title="U-Net for Self-Supervised Learning",
            source="openalex",
            authors=["Olaf Ronneberger"],
            published_date=datetime(2016, 6, 1),
            venue="neural information processing systems",
            extra={"pub_type": "inproceedings", "volume": "2016"},
        )
        bib = format_bibtex(paper)
        assert "booktitle = {Neural Information Processing Systems}," in bib
        assert "volume =" not in bib
        assert "{U-Net}" in bib
        assert "Self-Supervised" in bib and "{Self-Supervised}" not in bib

    def test_preprint_arxiv_bibtex_uses_misc_with_eprint_fields(self):
        paper = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani"],
            published_date=datetime(2017, 6, 12),
            categories=["cs.CL", "cs.LG"],
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint", "primary_category": "cs.CL"},
        )
        assert infer_entry_type(paper) == "misc"
        bib = format_bibtex(paper)
        assert bib.startswith("@misc{vaswani2017attention,")
        assert "eprint = {1706.03762}," in bib
        assert "archivePrefix = {arXiv}," in bib
        assert "primaryClass = {cs.CL}," in bib
        assert "url = {https://arxiv.org/abs/1706.03762}," in bib

    def test_citekey_deduplicates_within_batch_and_handles_family_comma(self):
        p1 = Paper(title="The Deep Study", source="crossref", authors=["Zhang, Wei"], published_date=datetime(2024, 1, 1))
        p2 = Paper(title="A Deep Learning Paper", source="crossref", authors=["Wei Zhang"], published_date=datetime(2024, 2, 1))
        p3 = Paper(title="Deep Networks", source="crossref", authors=["Wei Zhang 0001"], published_date=datetime(2024, 3, 1))
        used: set[str] = set()
        assert make_citekey(p1, used_keys=used) == "zhang2024deep"
        assert make_citekey(p2, used_keys=used) == "zhang2024deepa"
        assert make_citekey(p3, used_keys=used) == "zhang2024deepb"

    def test_ris_type_and_biblio_fields(self):
        conf = Paper(
            title="vLLM Serving",
            source="acm",
            authors=["Woosuk Kwon"],
            published_date=datetime(2023, 10, 23),
            venue="SOSP 2023",
            doi="10.1145/1",
            extra={"pub_type": "inproceedings", "pages": "611-626", "publisher": "ACM"},
        )
        ris = format_ris(conf)
        assert "TY  - CONF" in ris
        assert "T2  - SOSP 2023" in ris
        assert "SP  - 611" in ris
        assert "EP  - 626" in ris
        assert "PB  - ACM" in ris


# ------------------------------------------------------------------ resolution & cache


class _StubSources:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping
        self.calls: list[tuple[str, str]] = []

    def __call__(self, name: str) -> Any:
        return self._mapping[name]


class TestCiteResolution:
    def _make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "store")

    def test_arxiv_upgrades_to_published_via_openalex_and_crossref(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="arxiv",
            paper_id="1512.03385v1",
            authors=["Kaiming He", "Xiangyu Zhang"],
            published_date=datetime(2015, 12, 10),
            categories=["cs.CV"],
            extra={"arxiv_id": "1512.03385", "pub_type": "preprint"},
        )
        oa_work = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="openalex",
            paper_id="W2194775991",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="CVPR 2016",
            published_date=datetime(2016, 6, 1),
            extra={"pub_type": "inproceedings", "published_doi": "10.1109/CVPR.2016.90"},
        )
        cr_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/CVPR.2016.90",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)",
            published_date=datetime(2016, 6, 27),
            extra={"pub_type": "inproceedings", "pages": "770-778", "publisher": "IEEE"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, ident):
                return oa_work if ident == "doi:10.48550/arXiv.1512.03385" else None

            def search(self, *a, **kw):
                return []

        class _CR:
            def get_paper_by_doi(self, doi):
                return cr_paper if doi == "10.1109/CVPR.2016.90" else None

        class _OR:
            def search(self, *a, **kw):
                return []

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR(), "openreview": _OR()})

        # Default (prefer_published=True): upgrades to CVPR 2016.
        res = cite_many(["1512.03385"], store=store, source_factory=factory)
        assert len(res) == 1
        entry = res[0]
        assert entry.upgraded is True
        assert entry.pub_type == "inproceedings"
        assert entry.doi == "10.1109/CVPR.2016.90"
        assert entry.bibtex.startswith("@inproceedings{he2016deep,")
        assert "pages = {770--778}," in entry.bibtex

        # Follow-up --preprint hits META cache without touching any source!
        def _boom(_):
            raise AssertionError("should have served preprint from META cache")

        pre = cite_many(["1512.03385"], store=store, prefer_published=False, source_factory=_boom)
        assert pre[0].cached is True
        assert pre[0].upgraded is False
        assert pre[0].pub_type == "misc"
        assert "eprint = {1512.03385}," in pre[0].bibtex

    def test_arxiv_upgrades_via_openreview_and_hydrates_official_booktitle(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="LoRA: Low-Rank Adaptation of Large Language Models",
            source="arxiv",
            paper_id="2106.09685v2",
            authors=["Edward J. Hu", "Yelong Shen"],
            published_date=datetime(2021, 6, 17),
            categories=["cs.CL"],
            extra={"arxiv_id": "2106.09685", "pub_type": "preprint"},
        )
        or_paper = Paper(
            title="LoRA: Low-Rank Adaptation of Large Language Models",
            source="openreview",
            paper_id="nZeVKeeFYf9",
            authors=["Edward J. Hu", "Yelong Shen"],
            published_date=datetime(2022, 1, 28),
            venue="ICLR 2022 poster",
            url="https://openreview.net/forum?id=nZeVKeeFYf9",
            extra={
                "venue": "ICLR 2022 poster",
                "venue_status": "accepted",
                "pub_type": "inproceedings",
                "bibtex": (
                    "@inproceedings{hu2022lora,\n"
                    "title={LoRA: Low-Rank Adaptation of Large Language Models},\n"
                    "booktitle={International Conference on Learning Representations},\n"
                    "year={2022}\n}"
                ),
            },
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return []

        class _CR:
            def get_paper_by_doi(self, _):
                return None

            def search(self, *a, **kw):
                return []

        class _OR:
            def search(self, query, **kw):
                assert kw.get("accepted_only") is True
                return [or_paper]

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR(), "openreview": _OR()})
        res = cite_many(["2106.09685"], store=store, source_factory=factory)
        assert res[0].upgraded is True
        assert res[0].pub_type == "inproceedings"
        assert "booktitle = {International Conference on Learning Representations}," in res[0].bibtex

    def test_title_match_rejects_wrong_author_or_wrong_year(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Sparse Attention for Long Contexts",
            source="arxiv",
            paper_id="2401.00001",
            authors=["Alice Smith"],
            published_date=datetime(2024, 1, 1),
            categories=["cs.CL"],
            extra={"arxiv_id": "2401.00001", "pub_type": "preprint"},
        )
        wrong_author = Paper(
            title="Sparse Attention for Long Contexts",
            source="openalex",
            paper_id="W1",
            authors=["Completely Different"],
            venue="NeurIPS 2024",
            published_date=datetime(2024, 12, 1),
            extra={"pub_type": "inproceedings"},
        )
        too_old = Paper(
            title="Sparse Attention for Long Contexts",
            source="openalex",
            paper_id="W2",
            authors=["Alice Smith"],
            venue="NeurIPS 2019",
            published_date=datetime(2019, 12, 1),
            extra={"pub_type": "inproceedings"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return [wrong_author, too_old]

        class _CR:
            def search(self, *a, **kw):
                return []

        class _OR:
            def search(self, *a, **kw):
                return []

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR(), "openreview": _OR()})
        res = cite_many(["2401.00001"], store=store, source_factory=factory)
        assert res[0].upgraded is False
        assert res[0].pub_type == "misc"

    def test_transient_upstream_error_does_not_poison_cache_and_crossref_fallback_works(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="arxiv",
            paper_id="1512.03385v1",
            authors=["Kaiming He"],
            published_date=datetime(2015, 12, 10),
            categories=["cs.CV"],
            extra={"arxiv_id": "1512.03385", "pub_type": "preprint"},
        )
        cr_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/cvpr.2016.90",
            authors=["Kaiming He"],
            doi="10.1109/cvpr.2016.90",
            venue="2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)",
            published_date=datetime(2016, 6, 27),
            extra={"pub_type": "inproceedings", "pages": "770-778", "publisher": "IEEE"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _Failing:
            def get_paper_by_id(self, _):
                raise RuntimeError("HTTP 429")

            def search(self, *a, **kw):
                raise RuntimeError("HTTP 429")

        class _EmptyOR:
            def search(self, *a, **kw):
                return []

        # 1. All upgrade sources fail -> emits preprint, does NOT cache checked_published=True.
        failing_factory = _StubSources(
            {"arxiv": _Arx(), "openalex": _Failing(), "crossref": _Failing(), "openreview": _EmptyOR()}
        )
        r1 = cite_many(["1512.03385"], store=store, source_factory=failing_factory)
        assert r1[0].upgraded is False
        assert "incomplete" in r1[0].resolution_note

        # 2. Next call (without -f) retries upgrade because cache was not poisoned; Crossref title match rescues even with OpenAlex failing.
        class _CRRescues:
            def search(self, *a, **kw):
                return [cr_paper]

        rescue_factory = _StubSources(
            {"arxiv": _Arx(), "openalex": _Failing(), "crossref": _CRRescues(), "openreview": _EmptyOR()}
        )
        r2 = cite_many(["1512.03385"], store=store, source_factory=rescue_factory)
        assert r2[0].upgraded is True
        assert r2[0].doi == "10.1109/cvpr.2016.90"

        # 3. A subsequent -f run that hits transient 429 must NOT overwrite the cached published version.
        r3 = cite_many(["1512.03385"], store=store, use_cache=False, source_factory=failing_factory)
        assert r3[0].upgraded is False
        r4 = cite_many(["1512.03385"], store=store, source_factory=failing_factory)
        assert r4[0].cached is True
        assert r4[0].upgraded is True
        assert r4[0].doi == "10.1109/cvpr.2016.90"

    def test_openreview_id_falls_back_to_openalex_on_challenge_403(self, tmp_path: Path):
        from paperx.sources.openreview import OpenReviewError

        store = self._make_store(tmp_path)
        oa_lora = Paper(
            title="LoRA: Low-Rank Adaptation of Large Language Models",
            source="openalex",
            paper_id="W3168867926",
            authors=["Edward J. Hu"],
            venue="International Conference on Learning Representations",
            published_date=datetime(2022, 1, 28),
            url="https://openreview.net/forum?id=nZeVKeeFYf9",
            extra={"pub_type": "inproceedings"},
        )

        class _ChallengedOR:
            def get_paper_by_id(self, _):
                raise OpenReviewError("OpenReview requires interactive challenge verification on this endpoint")

        class _OA:
            def search(self, query, **kw):
                assert "locations.landing_page_url:https://openreview.net/forum?id=nZeVKeeFYf9" in kw.get("filter", "")
                return [oa_lora]

        res = cite_many(
            ["https://openreview.net/forum?id=nZeVKeeFYf9"],
            store=store,
            source_factory=_StubSources({"openreview": _ChallengedOR(), "openalex": _OA()}),
        )
        assert res[0].error == ""
        assert res[0].venue == "International Conference on Learning Representations"
        assert res[0].bibtex.startswith("@inproceedings{hu2022lora,")

        # When OpenAlex also misses, surface a clear challenge explanation.
        class _EmptyOA:
            def search(self, *a, **kw):
                return []

        res2 = cite_many(
            ["openreview:unknownId123"],
            store=store,
            source_factory=_StubSources({"openreview": _ChallengedOR(), "openalex": _EmptyOA()}),
        )
        assert "challenge" in res2[0].error.lower()

    def test_openreview_year_filter_requests_larger_page_size(self):
        session = _FakeSession(_FakeResponse(200, json_data={"notes": []}))
        src = OpenReviewSearcher(registry=_zero_registry(), session=session)
        assert src.search("moe", limit=3, year=2024) == []
        assert session.calls[0]["params"]["limit"] == 50

    def test_partial_pdf_index_does_not_short_circuit_cite(self, tmp_path: Path):
        """Regression guard: old _paper_for returned authorless 'anonnd' from PDF index."""
        store = self._make_store(tmp_path)
        ident = parse_id("2406.13155")
        blob = store.put_bytes(b"%PDF-1.4 stub", kind=PDF)
        store.bind(ident, PDF, blob, title="Cached Title Only", source="arxiv")

        arx_paper = Paper(
            title="Cached Title Only",
            source="arxiv",
            paper_id="2406.13155",
            authors=["Ada Lovelace"],
            published_date=datetime(2024, 6, 13),
            categories=["cs.AI"],
            extra={"arxiv_id": "2406.13155", "pub_type": "preprint"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        factory = _StubSources({"arxiv": _Arx()})
        res = cite_many(["2406.13155"], store=store, prefer_published=False, source_factory=factory)
        assert "lovelace2024cached" in res[0].bibtex
        assert "Ada Lovelace" in res[0].bibtex

    def test_preprint_cache_does_not_block_later_published_lookup(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Cached Preprint",
            source="arxiv",
            paper_id="2401.99999",
            authors=["Ada Lovelace"],
            published_date=datetime(2024, 1, 1),
            extra={"arxiv_id": "2401.99999", "pub_type": "preprint"},
        )
        pub_paper = Paper(
            title="Cached Preprint",
            source="crossref",
            paper_id="10.1145/999",
            authors=["Ada Lovelace"],
            doi="10.1145/999",
            venue="SIGMOD 2024",
            published_date=datetime(2024, 6, 1),
            extra={"pub_type": "inproceedings"},
        )
        oa_work = Paper(
            title="Cached Preprint",
            source="openalex",
            paper_id="W9",
            authors=["Ada Lovelace"],
            doi="10.1145/999",
            venue="SIGMOD 2024",
            published_date=datetime(2024, 6, 1),
            extra={"pub_type": "inproceedings", "published_doi": "10.1145/999"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, _):
                return oa_work

        class _CR:
            def get_paper_by_doi(self, _):
                return pub_paper

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR()})

        # First call with --preprint does not check published status.
        r1 = cite_many(["2401.99999"], store=store, prefer_published=False, source_factory=factory)
        assert r1[0].upgraded is False

        # Second call with default (prefer_published=True) must NOT reuse unchecked preprint cache.
        r2 = cite_many(["2401.99999"], store=store, prefer_published=True, source_factory=factory)
        assert r2[0].upgraded is True
        assert r2[0].venue == "SIGMOD 2024"

    def test_cli_cite_json_and_unknown_exit_code(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        code = app.main(["cite", "not a valid id", "--json"])
        assert code == EXIT_NOT_FOUND
        payload = json.loads(capsys.readouterr().out)
        assert "error" in payload["entries"][0]

        from paperx import cite as cite_mod

        fake_entry = cite_mod.CitationResult(
            identifier="arxiv:1706.03762",
            bibtex="@inproceedings{vaswani2017attention,\n  title = {Attention},\n}",
            source="crossref",
            venue="NeurIPS 2017",
            pub_type="inproceedings",
            doi="10.5555/3295222.3295349",
            upgraded=True,
        )
        monkeypatch.setattr(cite_mod, "cite_many", lambda *a, **kw: [fake_entry])
        code = app.main(["cite", "1706.03762", "--json"])
        assert code == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["entries"][0]["upgraded"] is True
        assert payload["entries"][0]["venue"] == "NeurIPS 2017"

    def test_attention_posted_content_location_does_not_leak_doi(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            published_date=datetime(2017, 6, 12),
            categories=["cs.CL"],
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint"},
        )
        oa_payload = {
            "id": "https://openalex.org/W2626778328",
            "title": "Attention Is All You Need",
            "doi": "https://doi.org/10.48550/arxiv.1706.03762",
            "publication_date": "2017-06-12",
            "type": "conference-paper",
            "type_crossref": None,
            "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
            "biblio": {"volume": "30", "first_page": "5998", "last_page": "6008"},
            "primary_location": {
                "source": {
                    "display_name": "neural information processing systems",
                    "type": "conference",
                    "host_organization_name": "Neural Information Processing Systems Foundation",
                },
                "landing_page_url": "https://proceedings.neurips.cc/paper_files/paper/2017/hash/3f5ee243547dee91fbd053c1c4a845aa-Abstract.html",
                "doi": None,
                "is_published": True,
                "version": "publishedVersion",
                "raw_type": "info:eu-repo/semantics/conferenceObject",
            },
            "locations": [
                {
                    "source": None,
                    "doi": "https://doi.org/10.65215/r5bs2d54",
                    "is_published": False,
                    "version": "submittedVersion",
                    "raw_type": "posted-content",
                }
            ],
            "open_access": {"is_oa": True},
        }
        oa_work = OpenAlexSearcher(registry=_zero_registry())._parse_work(oa_payload)
        assert oa_work is not None

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, ident):
                return oa_work if ident == "doi:10.48550/arXiv.1706.03762" else None

            def search(self, *a, **kw):
                return []

        class _CR:
            def get_paper_by_doi(self, doi):
                raise AssertionError(f"should not query Crossref with rejected DOI {doi!r}")

            def search(self, *a, **kw):
                return []

        class _OR:
            def search(self, *a, **kw):
                return []

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR(), "openreview": _OR()})
        bib_res = cite_many(["1706.03762"], fmt="bibtex", store=store, source_factory=factory)
        ris_res = cite_many(["1706.03762"], fmt="ris", store=store, source_factory=factory)

        assert bib_res[0].upgraded is True
        assert bib_res[0].pub_type == "inproceedings"
        assert bib_res[0].venue == "Neural Information Processing Systems"
        assert bib_res[0].doi == ""
        assert "10.65215" not in bib_res[0].bibtex
        assert "doi =" not in bib_res[0].bibtex
        assert "10.65215" not in ris_res[0].ris
        assert "DO  -" not in ris_res[0].ris

    def test_promote_openalex_work_strips_crossref_posted_content_doi(self, tmp_path: Path):
        arx_paper = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani"],
            published_date=datetime(2017, 6, 12),
            categories=["cs.CL"],
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint"},
        )
        cr_posted = Paper(
            title="Attention Is All You Need",
            source="crossref",
            paper_id="10.65215/r5bs2d54",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            extra={"crossref_type": "posted-content", "pub_type": "preprint"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _CR:
            def get_paper_by_doi(self, doi):
                return cr_posted if doi == "10.65215/r5bs2d54" else None

            def search(self, *a, **kw):
                return []

        class _OR:
            def search(self, *a, **kw):
                return []

        # Case 1: OpenAlex work has a real NeurIPS venue -> keep @inproceedings but strip bad DOI.
        oa_with_venue = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            url="https://doi.org/10.65215/r5bs2d54",
            venue="neural information processing systems",
            published_date=datetime(2017, 6, 12),
            extra={"pub_type": "inproceedings", "published_doi": "10.65215/r5bs2d54"},
        )

        class _OAWithVenue:
            def get_paper_by_id(self, _):
                return oa_with_venue

            def search(self, *a, **kw):
                return []

        store1 = self._make_store(tmp_path / "with_venue")
        res1 = cite_many(
            ["1706.03762"],
            store=store1,
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _OAWithVenue(), "crossref": _CR(), "openreview": _OR()}),
        )
        assert res1[0].upgraded is True
        assert res1[0].pub_type == "inproceedings"
        assert res1[0].doi == ""
        assert "10.65215" not in res1[0].bibtex

        # Case 2: OpenAlex work has no formal venue -> disqualifying bad DOI blocks upgrade -> @misc preprint.
        oa_no_venue = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            published_date=datetime(2017, 6, 12),
            extra={"pub_type": "article", "published_doi": "10.65215/r5bs2d54"},
        )

        class _OANoVenue:
            def get_paper_by_id(self, _):
                return oa_no_venue

            def search(self, *a, **kw):
                return []

        store2 = self._make_store(tmp_path / "no_venue")
        res2 = cite_many(
            ["1706.03762"],
            store=store2,
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _OANoVenue(), "crossref": _CR(), "openreview": _OR()}),
        )
        assert res2[0].upgraded is False
        assert res2[0].pub_type == "misc"
        assert res2[0].doi == ""
        assert "eprint = {1706.03762}," in res2[0].bibtex
        assert "10.65215" not in res2[0].bibtex

    def test_entry_type_and_doi_semantic_consistency(self, tmp_path: Path):
        # 1. Upgraded @inproceedings with OpenAlex DataCite arXiv DOI (2005.14165 pattern):
        #    DOI is suppressed across CitationResult.doi, BibTeX (including url fallback), and RIS.
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Language Models are Few-Shot Learners",
            source="arxiv",
            paper_id="2005.14165v4",
            authors=["Tom B. Brown"],
            published_date=datetime(2020, 5, 28),
            categories=["cs.CL"],
            extra={"arxiv_id": "2005.14165", "pub_type": "preprint"},
        )
        oa_work = Paper(
            title="Language Models are Few-Shot Learners",
            source="openalex",
            paper_id="W3030163527",
            authors=["Tom B. Brown"],
            doi="10.48550/arxiv.2005.14165",
            venue="neural information processing systems",
            url="",
            published_date=datetime(2020, 5, 28),
            extra={"pub_type": "inproceedings", "arxiv_id": "2005.14165"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _OA:
            def get_paper_by_id(self, _):
                return oa_work

            def search(self, *a, **kw):
                return []

        class _Empty:
            def search(self, *a, **kw):
                return []

        factory = _StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _Empty(), "openreview": _Empty()})
        bib_res = cite_many(["2005.14165"], fmt="bibtex", store=store, source_factory=factory)
        ris_res = cite_many(["2005.14165"], fmt="ris", store=store, source_factory=factory)

        assert bib_res[0].pub_type == "inproceedings"
        assert bib_res[0].doi == ""
        assert "doi =" not in bib_res[0].bibtex
        assert "10.48550" not in bib_res[0].bibtex
        assert ris_res[0].doi == ""
        assert "DO  -" not in ris_res[0].ris
        assert "10.48550" not in ris_res[0].ris

        # 2. Direct OpenAlex preprint (@misc) preserves its arXiv DataCite DOI in doi and RIS.
        oa_preprint = Paper(
            title="Language Models are Few-Shot Learners",
            source="openalex",
            paper_id="W3030163527",
            authors=["Tom B. Brown"],
            doi="10.48550/arxiv.2005.14165",
            published_date=datetime(2020, 5, 28),
            extra={"pub_type": "preprint", "arxiv_id": "2005.14165"},
        )

        class _OAPreprint:
            def get_paper_by_id(self, _):
                return oa_preprint

        pre_ris = cite_many(
            ["W3030163527"],
            fmt="ris",
            prefer_published=False,
            store=self._make_store(tmp_path / "oa_pre"),
            source_factory=_StubSources({"openalex": _OAPreprint()}),
        )
        assert pre_ris[0].pub_type == "misc"
        assert pre_ris[0].doi == "10.48550/arxiv.2005.14165"
        assert "TY  - UNPB" in pre_ris[0].ris
        assert "DO  - 10.48550/arxiv.2005.14165" in pre_ris[0].ris

        # 3. Formal @inproceedings with genuine published DOI keeps it everywhere (2303.17580 pattern).
        pub_work = Paper(
            title="Valid Proceedings Paper",
            source="openalex",
            paper_id="W7133202489",
            authors=["Jane Doe"],
            doi="10.52202/075280-1657",
            venue="Test Conference",
            published_date=datetime(2023, 6, 1),
            extra={"pub_type": "inproceedings", "published_doi": "10.52202/075280-1657"},
        )
        assert infer_entry_type(pub_work) == "inproceedings"
        assert "doi = {10.52202/075280-1657}," in format_bibtex(pub_work)
        assert "DO  - 10.52202/075280-1657" in format_ris(pub_work)

    def test_resolve_openalex_wid_strips_crossref_posted_content_doi(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        oa_work = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            venue="neural information processing systems",
            published_date=datetime(2017, 6, 12),
            extra={"pub_type": "inproceedings"},
        )
        cr_posted = Paper(
            title="Attention Is All You Need",
            source="crossref",
            paper_id="10.65215/r5bs2d54",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            extra={"crossref_type": "posted-content", "pub_type": "preprint"},
        )

        class _OA:
            def get_paper_by_id(self, ident):
                return oa_work if ident == "W2626778328" else None

        class _CR:
            def get_paper_by_doi(self, doi):
                return cr_posted if doi == "10.65215/r5bs2d54" else None

        res = cite_many(
            ["W2626778328"],
            store=store,
            source_factory=_StubSources({"openalex": _OA(), "crossref": _CR()}),
        )
        assert res[0].pub_type == "inproceedings"
        assert res[0].doi == ""
        assert "10.65215" not in res[0].bibtex

    def test_stale_v1_meta_cache_with_polluted_doi_is_ignored(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        ident = parse_id("1706.03762")
        stale_paper = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.65215/r5bs2d54",
            venue="Neural Information Processing Systems",
            published_date=datetime(2017, 6, 12),
            extra={"pub_type": "inproceedings"},
        )
        stale_payload = {
            "schema_version": 1,
            "id_kind": ident.kind,
            "id_value": ident.value,
            "checked_published": True,
            "upgraded": True,
            "note": "stale v1 entry",
            "paper": stale_paper.to_dict(),
            "preprint": None,
        }
        artifact = store.put_bytes(json.dumps(stale_payload).encode("utf-8"), kind=META)
        store.bind(ident, META, artifact, source="openalex", title=stale_paper.title, upgraded=True)

        fresh_arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani"],
            published_date=datetime(2017, 6, 12),
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint"},
        )
        fresh_oa = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.48550/arxiv.1706.03762",
            venue="neural information processing systems",
            published_date=datetime(2017, 6, 12),
            extra={"pub_type": "inproceedings", "arxiv_id": "1706.03762"},
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return fresh_arx

        class _OA:
            def get_paper_by_id(self, _):
                return fresh_oa

        class _Empty:
            def search(self, *a, **kw):
                return []

        assert META_SCHEMA_VERSION == 2
        res = cite_many(
            ["1706.03762"],
            store=store,
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _Empty(), "openreview": _Empty()}),
        )
        assert res[0].cached is False
        assert res[0].doi == ""
        assert "10.65215" not in res[0].bibtex
