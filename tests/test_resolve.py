"""Offline tests for identifier resolution, Zotero mapping, and verification audits."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import pytest
import requests

from paperx.cli import app
from paperx.cli.output import EXIT_NOT_FOUND, EXIT_OK
from paperx.core.ids import parse_id
from paperx.core.model import AuthorName, BiblioMeta, ExternalIds, Paper, PreprintInfo
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.core.store import META, Store
from paperx.resolve import (
    META_SCHEMA_VERSION,
    ResolveResult,
    is_preprint_doi,
    resolve_many,
)
from paperx.sources.arxiv import ArxivSearcher
from paperx.sources.core import CORESearcher
from paperx.sources.crossref import CrossRefSearcher
from paperx.sources.europepmc import EuropePMCSearcher
from paperx.sources.zenodo import ZenodoSearcher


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


class _StubSources:
    def __init__(self, mapping: dict[str, Any]) -> None:
        self._mapping = mapping

    def __call__(self, name: str) -> Any:
        return self._mapping[name]


class TestConnectorStructuredMetadata:
    def test_arxiv_extracts_journal_ref_comment_doi_and_date_precision(self):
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
        assert paper.preprint.journal_ref == "NeurIPS 2023"
        assert paper.preprint.comment == "Accepted at NeurIPS 2023 (Oral)"
        assert paper.biblio.published_date_str == "2023-05-29"

    def test_crossref_preserves_structured_authors_date_precision_and_cleans_jats(self):
        payload = {
            "message": {
                "items": [
                    {
                        "DOI": "10.1145/3600006.3613142",
                        "type": "proceedings-article",
                        "title": ["<i>vLLM</i>: Easy, Fast, and Cheap LLM Serving"],
                        "abstract": "<jats:title>Abstract</jats:title><jats:p>We propose PagedAttention &amp; vLLM.</jats:p>",
                        "author": [
                            {"given": "Woosuk", "family": "Kwon"},
                            {"given": "Laurens", "family": "van der Maaten"},
                            {"name": "vLLM Team"},
                        ],
                        "published": {"date-parts": [[2023, 10]]},
                        "container-title": ["Proceedings of the 29th Symposium on Operating Systems Principles"],
                        "event": {"name": "SOSP '23"},
                        "article-number": "42",
                        "page": "611-626",
                        "publisher": "ACM",
                        "reference-count": 49,
                    }
                ]
            }
        }
        session = _FakeSession(_FakeResponse(200, json_data=payload))
        cr = CrossRefSearcher(registry=_zero_registry(), session=session)
        papers = cr.search("vllm", limit=5, filter="prefix:10.1145", year=2023)
        assert (
            session.calls[0]["params"]["filter"]
            == "prefix:10.1145,from-pub-date:2023-01-01,until-pub-date:2023-12-31"
        )
        p = papers[0]
        assert p.title == "vLLM: Easy, Fast, and Cheap LLM Serving"
        assert p.abstract == "We propose PagedAttention & vLLM."
        assert p.reference_count == 49
        assert p.biblio.published_date_str == "2023-10"
        assert p.structured_authors == [
            AuthorName(first_name="Woosuk", last_name="Kwon"),
            AuthorName(first_name="Laurens", last_name="van der Maaten"),
            AuthorName(name="vLLM Team"),
        ]

    def test_europepmc_preserves_structured_authors_and_detects_preprint(self):
        payload = {
            "resultList": {
                "result": [
                    {
                        "source": "PPR",
                        "id": "PPR700001",
                        "title": "A BioRxiv Preprint",
                        "authorList": {
                            "author": [
                                {"fullName": "Jane Doe", "firstName": "Jane", "lastName": "Doe"}
                            ]
                        },
                        "pubYear": "2024",
                        "pubTypeList": {"pubType": ["preprint"]},
                        "bookOrReportDetails": {"publisher": "bioRxiv"},
                        "doi": "10.1101/2024.01.01.573800",
                    }
                ]
            }
        }
        session = _FakeSession(_FakeResponse(200, json_data=payload))
        src = EuropePMCSearcher(registry=_zero_registry(), session=session)
        p = src.search("preprint", limit=1)[0]
        assert p.biblio.pub_type == "preprint"
        assert p.repository == "bioRxiv"
        assert p.biblio.published_date_str == "2024"
        assert p.structured_authors == [AuthorName(first_name="Jane", last_name="Doe")]


class TestPreprintDoiClassification:
    def test_biorxiv_numeric_vs_cshl_published_journal_doi(self):
        assert is_preprint_doi("10.48550/arXiv.2406.13155") is True
        assert is_preprint_doi("10.1101/2024.01.01.573800") is True
        assert is_preprint_doi("10.1101/123456") is True
        assert is_preprint_doi("10.2139/ssrn.4123456") is True
        # Cold Spring Harbor *published* journals under 10.1101 must NOT be flagged as preprints.
        assert is_preprint_doi("10.1101/gad.351234.123") is False
        assert is_preprint_doi("10.1101/gr.277001.122") is False
        assert is_preprint_doi("10.1038/nature12373") is False


class TestResolveZoteroAndValidation:
    def _make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "store")

    def test_arxiv_upgrades_to_verified_zotero_conference_item(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="arxiv",
            paper_id="1512.03385v1",
            authors=["Kaiming He", "Xiangyu Zhang"],
            abstract="ResNet abstract.",
            published_date=datetime(2015, 12, 10),
            categories=["cs.CV"],
            biblio=BiblioMeta(pub_type="preprint", published_date_str="2015-12-10"),
            external_ids=ExternalIds(arxiv_id="1512.03385"),
        )
        oa_work = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="openalex",
            paper_id="W2194775991",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="CVPR 2016",
            published_date=datetime(2016, 6, 1),
            biblio=BiblioMeta(pub_type="inproceedings", published_doi="10.1109/CVPR.2016.90"),
        )
        cr_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/CVPR.2016.90",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)",
            published_date=datetime(2016, 6, 27),
            biblio=BiblioMeta(
                pub_type="inproceedings",
                crossref_type="proceedings-article",
                pages="770-778",
                publisher="IEEE",
                published_date_str="2016-06",
            ),
            structured_authors=[
                AuthorName(first_name="Kaiming", last_name="He"),
                AuthorName(first_name="Xiangyu", last_name="Zhang"),
            ],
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
        res = resolve_many(["1512.03385"], store=store, source_factory=factory)
        entry = res[0]
        assert entry.upgraded is True
        assert entry.publication_status == "published"
        assert entry.identifiers["magic_wand_id"] == "10.1109/CVPR.2016.90"
        assert entry.identifiers["magic_wand_kind"] == "doi"
        assert entry.identifiers["published_doi"] == "10.1109/CVPR.2016.90"
        assert entry.identifiers["arxiv_id"] == "1512.03385"
        assert entry.pdf_lookup_id == "1512.03385"

        zot = entry.zotero
        assert zot["itemType"] == "conferencePaper"
        assert zot["proceedingsTitle"] == "2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)"
        assert zot["date"] == "2016-06"
        assert zot["pages"] == "770-778"
        assert zot["publisher"] == "IEEE"
        assert zot["DOI"] == "10.1109/CVPR.2016.90"
        assert zot["abstractNote"] == "ResNet abstract."
        assert zot["creators"] == [
            {"creatorType": "author", "firstName": "Kaiming", "lastName": "He"},
            {"creatorType": "author", "firstName": "Xiangyu", "lastName": "Zhang"},
        ]
        assert entry.verification["status"] == "verified"
        assert entry.verification["confidence"] == "high"
        assert entry.verification["needs_verification"] is False

        # --preprint hits META cache without touching sources and returns Zotero preprint.
        def _boom(_):
            raise AssertionError("should have served preprint from META cache")

        pre = resolve_many(["1512.03385"], store=store, prefer_published=False, source_factory=_boom)
        assert pre[0].cached is True
        assert pre[0].publication_status == "preprint"
        assert pre[0].identifiers["magic_wand_id"] == "1512.03385"
        assert pre[0].identifiers["magic_wand_kind"] == "arxiv"
        assert pre[0].zotero["itemType"] == "preprint"
        assert pre[0].zotero["repository"] == "arXiv"
        assert pre[0].zotero["archiveID"] == "arXiv:1512.03385"

    def test_openreview_accepted_no_doi_suppresses_magic_wand_id_and_warns(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="LoRA: Low-Rank Adaptation of Large Language Models",
            source="arxiv",
            paper_id="2106.09685v2",
            authors=["Edward J. Hu", "Yelong Shen"],
            abstract="LoRA abstract.",
            published_date=datetime(2021, 6, 17),
            categories=["cs.CL"],
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="2106.09685"),
        )
        or_paper = Paper(
            title="LoRA: Low-Rank Adaptation of Large Language Models",
            source="openreview",
            paper_id="nZeVKeeFYf9",
            authors=["Edward J. Hu", "Yelong Shen"],
            published_date=datetime(2022, 1, 28),
            venue="ICLR 2022 poster",
            url="https://openreview.net/forum?id=nZeVKeeFYf9",
            biblio=BiblioMeta(
                raw_venue="ICLR 2022 poster",
                venue_status="accepted",
                pub_type="inproceedings",
                published_date_str="2022-01-28",
                bibtex=(
                    "@inproceedings{hu2022lora,\n"
                    "title={LoRA: Low-Rank Adaptation of Large Language Models},\n"
                    "booktitle={International Conference on Learning Representations},\n"
                    "year={2022}\n}"
                ),
            ),
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx_paper

        class _Empty:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return []

        class _OR:
            def search(self, query, **kw):
                return [or_paper]

        factory = _StubSources({"arxiv": _Arx(), "openalex": _Empty(), "crossref": _Empty(), "openreview": _OR()})
        res = resolve_many(["2106.09685"], store=store, source_factory=factory)
        entry = res[0]
        assert entry.upgraded is True
        assert entry.publication_status == "accepted_no_doi"
        # Must NOT expose arxiv_id as magic_wand_id for an accepted conference paper!
        assert entry.identifiers["magic_wand_id"] == ""
        assert entry.identifiers["arxiv_id"] == "2106.09685"
        assert entry.zotero["itemType"] == "conferencePaper"
        assert entry.zotero["proceedingsTitle"] == "International Conference on Learning Representations"
        assert entry.zotero["conferenceName"] == "ICLR 2022"
        assert "DOI" not in entry.zotero
        codes = {w["code"] for w in entry.verification["warnings"]}
        assert "NO_DOI_MAGIC_WAND_UNAVAILABLE" in codes
        assert entry.verification["needs_verification"] is True

    def test_biorxiv_posted_content_doi_upgrades_to_formal_journal(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        bio_preprint = Paper(
            title="A BioRxiv Study",
            source="crossref",
            paper_id="10.1101/2024.01.01.573800",
            authors=["Jane Doe"],
            doi="10.1101/2024.01.01.573800",
            published_date=datetime(2024, 1, 2),
            biblio=BiblioMeta(crossref_type="posted-content", pub_type="preprint"),
            preprint=PreprintInfo(
                relations={"is-preprint-of": ["10.1038/s41592-024-00001-1"]}
            ),
        )
        journal_paper = Paper(
            title="A BioRxiv Study",
            source="crossref",
            paper_id="10.1038/s41592-024-00001-1",
            authors=["Jane Doe"],
            doi="10.1038/s41592-024-00001-1",
            venue="Nature Methods",
            published_date=datetime(2024, 9, 15),
            biblio=BiblioMeta(
                crossref_type="journal-article",
                pub_type="article",
                volume="21",
                issue="9",
                pages="100-112",
                issn=("1548-7091",),
                published_date_str="2024-09-15",
            ),
            structured_authors=[AuthorName(first_name="Jane", last_name="Doe")],
        )

        class _CR:
            def get_paper_by_doi(self, doi):
                if doi == "10.1101/2024.01.01.573800":
                    return bio_preprint
                if doi == "10.1038/s41592-024-00001-1":
                    return journal_paper
                return None

        class _OA:
            def get_paper_by_id(self, _):
                return None

        res = resolve_many(
            ["10.1101/2024.01.01.573800"],
            store=store,
            source_factory=_StubSources({"crossref": _CR(), "openalex": _OA()}),
        )
        entry = res[0]
        assert entry.upgraded is True
        assert entry.publication_status == "published"
        assert entry.identifiers["published_doi"] == "10.1038/s41592-024-00001-1"
        assert entry.identifiers["preprint_doi"] == "10.1101/2024.01.01.573800"
        assert entry.identifiers["magic_wand_id"] == "10.1038/s41592-024-00001-1"
        assert entry.zotero["itemType"] == "journalArticle"
        assert entry.zotero["publicationTitle"] == "Nature Methods"
        assert entry.zotero["ISSN"] == "1548-7091"

    def test_suspicious_cases_trigger_explicit_warnings_and_verification_urls(self, tmp_path: Path):
        store = self._make_store(tmp_path)

        # Case 1: Preprint with unresolved journal_ref + comment publication hint.
        hint_arx = Paper(
            title="New Transformer Architecture",
            source="arxiv",
            paper_id="2501.12345v1",
            authors=["Laurens van der Maaten"],
            published_date=datetime(2025, 1, 15),
            biblio=BiblioMeta(pub_type="preprint", published_date_str="2025-01-15"),
            external_ids=ExternalIds(arxiv_id="2501.12345"),
            preprint=PreprintInfo(
                journal_ref="ICLR 2025",
                comment="Accepted to ICLR 2025 Spotlight",
            ),
        )

        class _Arx1:
            def get_paper_by_id(self, _):
                return hint_arx

        class _Empty:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return []

        r1 = resolve_many(
            ["2501.12345"],
            store=store,
            source_factory=_StubSources({"arxiv": _Arx1(), "openalex": _Empty(), "crossref": _Empty(), "openreview": _Empty()}),
        )[0]
        codes1 = {w["code"] for w in r1.verification["warnings"]}
        assert "JOURNAL_REF_OR_COMMENT_UNRESOLVED" in codes1
        assert "HEURISTIC_AUTHOR_SPLIT" in codes1
        assert r1.verification["needs_verification"] is True
        assert r1.verification["confidence"] == "low"
        assert "https://arxiv.org/abs/2501.12345" in r1.verification["verification_urls"]
        # Heuristic particle handling kept 'van der Maaten' intact as lastName!
        assert r1.zotero["creators"] == [
            {"creatorType": "author", "firstName": "Laurens", "lastName": "van der Maaten"}
        ]

        # Case 2: Multiple published candidates (conference vs journal extension).
        arx2 = Paper(
            title="Fast Index Structures",
            source="arxiv",
            paper_id="2301.00001",
            authors=["Wei Zhang"],
            published_date=datetime(2023, 1, 1),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="2301.00001"),
        )
        conf_cand = Paper(
            title="Fast Index Structures",
            source="crossref",
            paper_id="10.1145/111",
            authors=["Wei Zhang"],
            doi="10.1145/111",
            venue="SIGMOD 2023",
            published_date=datetime(2023, 6, 1),
            biblio=BiblioMeta(pub_type="inproceedings", crossref_type="proceedings-article"),
        )
        journal_cand = Paper(
            title="Fast Index Structures",
            source="crossref",
            paper_id="10.1109/222",
            authors=["Wei Zhang"],
            doi="10.1109/222",
            venue="IEEE TKDE",
            published_date=datetime(2024, 5, 1),
            biblio=BiblioMeta(pub_type="article", crossref_type="journal-article"),
        )

        class _Arx2:
            def get_paper_by_id(self, _):
                return arx2

        class _CR2:
            def search(self, *a, **kw):
                return [conf_cand, journal_cand]

            def get_paper_by_doi(self, _):
                return None

        r2 = resolve_many(
            ["2301.00001"],
            store=self._make_store(tmp_path / "s2"),
            source_factory=_StubSources({"arxiv": _Arx2(), "openalex": _Empty(), "crossref": _CR2(), "openreview": _Empty()}),
        )[0]
        codes2 = {w["code"] for w in r2.verification["warnings"]}
        assert "MULTIPLE_PUBLISHED_CANDIDATES" in codes2
        assert r2.verification["needs_verification"] is True
        assert any("10.1109/222" in w["message"] for w in r2.verification["warnings"])

    def test_crossref_book_chapter_lncs_and_all_caps_and_article_number_warn(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        cr_lncs = Paper(
            title="DEEP VISION IN PRACTICE",
            source="crossref",
            paper_id="10.1007/978-3-031-12345-6_10",
            authors=["ALICE SMITH"],
            doi="10.1007/978-3-031-12345-6_10",
            venue="Lecture Notes in Computer Science",
            published_date=datetime(2024, 9, 1),
            biblio=BiblioMeta(
                crossref_type="book-chapter",
                pub_type="incollection",
                article_number="e1042",
                published_date_str="2024",
            ),
            structured_authors=[AuthorName(first_name="ALICE", last_name="SMITH")],
        )
        oa_mismatch = Paper(
            title="Completely Different Title Over Here",
            source="openalex",
            paper_id="W555",
            authors=["Bob Jones"],
            published_date=datetime(2020, 1, 1),
            abstract="Recovered abstract from OpenAlex.",
        )

        class _CR:
            def get_paper_by_doi(self, _):
                return cr_lncs

        class _OA:
            def get_paper_by_id(self, _):
                return oa_mismatch

        res = resolve_many(
            ["10.1007/978-3-031-12345-6_10"],
            store=store,
            source_factory=_StubSources({"crossref": _CR(), "openalex": _OA()}),
        )[0]
        codes = {w["code"] for w in res.verification["warnings"]}
        assert "TYPE_AMBIGUITY_BOOK_CHAPTER_VS_CONF" in codes
        assert "ALL_CAPS_METADATA" in codes
        assert "CROSS_SOURCE_TITLE_MISMATCH" in codes
        assert "CROSS_SOURCE_AUTHOR_MISMATCH" in codes
        assert "CROSS_SOURCE_YEAR_MISMATCH" in codes
        assert res.zotero["itemType"] == "bookSection"
        assert res.zotero["date"] == "2024"
        # A conflicting record must never supply missing fields to Zotero.
        assert "abstractNote" not in res.zotero
        assert res.verification["checks"]["cross_check_status"] == "conflict"
        assert res.identifiers["magic_wand_id"] == ""

        # Old cache entries should retain the conflict but use today's verification guidance.
        ident = parse_id(cr_lncs.doi)
        record = json.loads(store.lookup(ident, META).read_text(encoding="utf-8"))
        for warning in record["cross_check_warnings"]:
            if warning["code"] in {"CROSS_SOURCE_TITLE_MISMATCH", "CROSS_SOURCE_AUTHOR_MISMATCH"}:
                warning["hint"] = "Obsolete tool-specific instructions"
        artifact = store.put_bytes(json.dumps(record).encode("utf-8"), kind=META)
        store.bind(ident, META, artifact, source=cr_lncs.source, title=cr_lncs.title, upgraded=False)
        cached = resolve_many([cr_lncs.doi], store=store, source_factory=_StubSources({}))[0]
        assert cached.cached
        assert cached.verification == res.verification
        assert cached.identifiers["magic_wand_id"] == ""

    @pytest.mark.parametrize("old_schema", [2, 6, 7])
    def test_stale_meta_cache_is_invalidated(self, tmp_path: Path, old_schema):
        store = self._make_store(tmp_path)
        ident = parse_id("1706.03762")
        stale_paper = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762",
            authors=["Ashish Vaswani"],
        )
        stale_payload = {
            "schema_version": old_schema,
            "id_kind": ident.kind,
            "id_value": ident.value,
            "checked_published": True,
            "upgraded": False,
            "paper": stale_paper.to_dict(),
        }
        artifact = store.put_bytes(json.dumps(stale_payload).encode("utf-8"), kind=META)
        store.bind(ident, META, artifact, source="arxiv", title=stale_paper.title, upgraded=False)

        fresh_arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani"],
            published_date=datetime(2017, 6, 12),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return fresh_arx

        class _Empty:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return []

        assert META_SCHEMA_VERSION > old_schema
        res = resolve_many(
            ["1706.03762"],
            store=store,
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _Empty(), "crossref": _Empty(), "openreview": _Empty()}),
        )
        assert res[0].cached is False

    def test_transient_upstream_error_does_not_poison_cache(self, tmp_path: Path):
        store = self._make_store(tmp_path)
        arx_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="arxiv",
            paper_id="1512.03385v1",
            authors=["Kaiming He"],
            published_date=datetime(2015, 12, 10),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="1512.03385"),
        )
        cr_paper = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/cvpr.2016.90",
            authors=["Kaiming He"],
            doi="10.1109/cvpr.2016.90",
            venue="CVPR 2016",
            published_date=datetime(2016, 6, 27),
            biblio=BiblioMeta(pub_type="inproceedings"),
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

        failing_factory = _StubSources({"arxiv": _Arx(), "openalex": _Failing(), "crossref": _Failing(), "openreview": _EmptyOR()})
        r1 = resolve_many(["1512.03385"], store=store, source_factory=failing_factory)
        assert r1[0].upgraded is False
        assert any(w["code"] == "UPGRADE_CHECK_INCOMPLETE" for w in r1[0].verification["warnings"])

        class _CRRescues:
            def search(self, *a, **kw):
                return [cr_paper]

        r2 = resolve_many(
            ["1512.03385"],
            store=store,
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _Failing(), "crossref": _CRRescues(), "openreview": _EmptyOR()}),
        )
        assert r2[0].upgraded is True
        assert r2[0].identifiers["published_doi"] == "10.1109/cvpr.2016.90"

    def test_openreview_challenge_fallback_sets_warning_and_error_verify_url(self, tmp_path: Path):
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
            biblio=BiblioMeta(pub_type="inproceedings"),
        )

        class _ChallengedOR:
            def get_paper_by_id(self, _):
                raise OpenReviewError("OpenReview requires interactive challenge verification on this endpoint")

        class _OA:
            def search(self, query, **kw):
                return [oa_lora]

        res = resolve_many(
            ["https://openreview.net/forum?id=nZeVKeeFYf9"],
            store=store,
            source_factory=_StubSources({"openreview": _ChallengedOR(), "openalex": _OA()}),
        )
        assert res[0].error == ""
        codes = {w["code"] for w in res[0].verification["warnings"]}
        assert "OPENREVIEW_VIA_OPENALEX_FALLBACK" in codes
        assert "NO_DOI_MAGIC_WAND_UNAVAILABLE" in codes

        class _EmptyOA:
            def search(self, *a, **kw):
                return []

        res2 = resolve_many(
            ["openreview:unknownId123"],
            store=store,
            source_factory=_StubSources({"openreview": _ChallengedOR(), "openalex": _EmptyOA()}),
        )
        assert "challenge" in res2[0].error.lower()
        assert "https://openreview.net/forum?id=unknownId123" in res2[0].verification["verification_urls"]

    def test_upstream_outage_vs_not_found_and_cli_resolve(self, tmp_path: Path, monkeypatch, capsys):
        class _TimeoutSource:
            def get_paper_by_id(self, _):
                raise requests.Timeout("timed out")

            def get_paper_by_doi(self, _):
                raise requests.ConnectionError("connection reset")

            def search(self, *a, **kw):
                raise requests.Timeout("search timed out")

        class _NotFoundSource:
            def get_paper_by_id(self, _):
                return None

            def get_paper_by_doi(self, _):
                return None

            def search(self, *a, **kw):
                return []

        res = resolve_many(
            ["10.1145/12345", "PMID:42238349", "W4387966251", "1706.03762"],
            store=self._make_store(tmp_path / "outage"),
            source_factory=_StubSources(
                {
                    "crossref": _TimeoutSource(),
                    "openalex": _TimeoutSource(),
                    "europepmc": _TimeoutSource(),
                    "arxiv": _TimeoutSource(),
                }
            ),
        )
        assert [r.error_kind for r in res] == ["network", "timeout", "timeout", "timeout"]

        missing = resolve_many(
            ["10.9999/does-not-exist", "PMID:999999999", "W9999999999"],
            store=self._make_store(tmp_path / "missing"),
            source_factory=_StubSources(
                {"crossref": _NotFoundSource(), "openalex": _NotFoundSource(), "europepmc": _NotFoundSource()}
            ),
        )
        assert [r.error_kind for r in missing] == ["not_found"] * 3

        monkeypatch.setenv("PAPERX_HOME", str(tmp_path))
        code = app.main(["resolve", "not a valid id", "--json"])
        assert code == EXIT_NOT_FOUND
        payload = json.loads(capsys.readouterr().out)
        assert "error" in payload["entries"][0]

        from paperx import resolve as resolve_mod

        fake_entry = ResolveResult(
            identifier="arxiv:1706.03762",
            publication_status="accepted_no_doi",
            source="openalex",
            venue="Neural Information Processing Systems",
            pub_type="inproceedings",
            upgraded=True,
            identifiers={"magic_wand_id": "", "magic_wand_kind": "", "arxiv_id": "1706.03762"},
            zotero={"itemType": "conferencePaper", "title": "Attention Is All You Need", "creators": []},
            verification={"status": "needs_verification", "confidence": "medium", "needs_verification": True, "warnings": [], "verification_urls": []},
            pdf_lookup_id="1706.03762",
        )
        monkeypatch.setattr(resolve_mod, "resolve_many", lambda *a, **kw: [fake_entry])
        code = app.main(["resolve", "1706.03762", "--json"])
        assert code == EXIT_OK
        out_json = json.loads(capsys.readouterr().out)
        assert out_json["entries"][0]["upgraded"] is True
        assert out_json["entries"][0]["zotero"]["itemType"] == "conferencePaper"

        # Table summary rendering also works cleanly.
        assert app.main(["resolve", "1706.03762"]) == EXIT_OK
        txt = capsys.readouterr().out
        assert "accepted_no_doi" in txt
        assert "conferencePaper" in txt

    def test_pmcid_crosscheck_pubmed_abbreviated_authors_and_pages(self, tmp_path: Path):
        epmc_paper = Paper(
            title="Clinical TNM Staging System for Retinoblastoma",
            source="europepmc",
            paper_id="PMC8373642",
            authors=["Yousef YA", "Mohammad M"],
            doi="10.1097/mph.0000000000002144",
            venue="Journal of Pediatric Hematology/Oncology",
            biblio=BiblioMeta(pub_type="article"),
            external_ids=ExternalIds(pmid="33769386", pmcid="PMC8373642"),
            authors_abbreviated=True,
        )
        cr_paper = Paper(
            title="Clinical TNM Staging System for Retinoblastoma",
            source="crossref",
            paper_id="10.1097/mph.0000000000002144",
            authors=["Yacoub A. Yousef", "Mona Mohammad"],
            abstract="Retinoblastoma outcomes.",
            doi="10.1097/mph.0000000000002144",
            venue="Journal of Pediatric Hematology/Oncology",
            published_date=datetime(2021, 3, 23),
            biblio=BiblioMeta(
                pub_type="article",
                published_date_str="2021-03-23",
                pages="e841-e847",
            ),
            structured_authors=[
                AuthorName(first_name="Yacoub A.", last_name="Yousef"),
                AuthorName(first_name="Mona", last_name="Mohammad"),
            ],
        )

        class _EPMC:
            def get_paper_by_id(self, _):
                return epmc_paper

        class _CR:
            def get_paper_by_doi(self, _):
                return cr_paper

        res = resolve_many(
            ["PMC8373642"],
            store=self._make_store(tmp_path / "pmc_ok"),
            source_factory=_StubSources({"europepmc": _EPMC(), "crossref": _CR()}),
        )
        entry = res[0]
        codes = {w["code"] for w in entry.verification["warnings"]}
        assert "CROSS_SOURCE_AUTHOR_MISMATCH" not in codes
        assert entry.verification["status"] == "verified"
        assert entry.zotero["pages"] == "e841-e847"
        assert "https://europepmc.org/article/PMC/PMC8373642" in entry.verification["verification_urls"]

        # Conflicting first initial ('Smith J' vs 'Alice Smith') must still warn.
        cr_conflict = Paper(
            title="Clinical TNM Staging System for Retinoblastoma",
            source="crossref",
            paper_id="10.1097/mph.0000000000009999",
            authors=["Alice Smith"],
            abstract="Text.",
            doi="10.1097/mph.0000000000009999",
            venue="JPHO",
            biblio=BiblioMeta(pub_type="article"),
            structured_authors=[AuthorName(first_name="Alice", last_name="Smith")],
        )
        epmc_conflict = Paper(
            title="Clinical TNM Staging System for Retinoblastoma",
            source="europepmc",
            paper_id="PMC9999999",
            authors=["Smith J"],
            doi="10.1097/mph.0000000000009999",
            venue="JPHO",
            biblio=BiblioMeta(pub_type="article"),
            external_ids=ExternalIds(pmcid="PMC9999999"),
            authors_abbreviated=True,
        )
        res_bad = resolve_many(
            ["PMC9999999"],
            store=self._make_store(tmp_path / "pmc_bad"),
            source_factory=_StubSources(
                {
                    "europepmc": type("_E", (), {"get_paper_by_id": lambda self, _: epmc_conflict})(),
                    "crossref": type("_C", (), {"get_paper_by_doi": lambda self, _: cr_conflict})(),
                }
            ),
        )
        bad_codes = {w["code"] for w in res_bad[0].verification["warnings"]}
        assert "CROSS_SOURCE_AUTHOR_MISMATCH" in bad_codes

    def test_arxiv_403_falls_back_to_openalex_and_crossref(self, tmp_path: Path):
        resp403 = requests.Response()
        resp403.status_code = 403

        class _BlockedArxiv:
            def get_paper_by_id(self, _):
                raise requests.HTTPError("403 Forbidden", response=resp403)

        oa_work = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="openalex",
            paper_id="W2194775991",
            authors=["Kaiming He", "Xiangyu Zhang"],
            abstract="ResNet abstract.",
            doi="10.1109/CVPR.2016.90",
            venue="CVPR 2016",
            biblio=BiblioMeta(pub_type="inproceedings", published_doi="10.1109/CVPR.2016.90"),
        )
        cr_work = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/CVPR.2016.90",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="2016 IEEE Conference on Computer Vision and Pattern Recognition (CVPR)",
            published_date=datetime(2016, 6, 27),
            biblio=BiblioMeta(pub_type="inproceedings", published_date_str="2016-06"),
            structured_authors=[
                AuthorName(first_name="Kaiming", last_name="He"),
                AuthorName(first_name="Xiangyu", last_name="Zhang"),
            ],
        )

        class _OA:
            def get_paper_by_id(self, _):
                return oa_work

        class _CR:
            def get_paper_by_doi(self, _):
                return cr_work

        res = resolve_many(
            ["1512.03385"],
            store=self._make_store(tmp_path / "arx_403"),
            source_factory=_StubSources({"arxiv": _BlockedArxiv(), "openalex": _OA(), "crossref": _CR()}),
        )
        entry = res[0]
        assert entry.error == ""
        assert entry.upgraded is True
        assert entry.identifiers["magic_wand_id"] == "10.1109/CVPR.2016.90"
        assert entry.identifiers["arxiv_id"] == "1512.03385"
        assert entry.zotero["itemType"] == "conferencePaper"


class TestRound8ResolveContracts:
    def _make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "store")

    def test_tier2_upgrade_blocks_fake_reprints_year_lag_empty_authors_and_venue_conflicts(
        self, tmp_path: Path
    ):
        from paperx.resolve.matching import is_same_paper_for_upgrade

        gpt3_preprint = Paper(
            title="Language Models are Few-Shot Learners",
            source="arxiv",
            paper_id="2005.14165v4",
            authors=["Tom B. Brown", "Benjamin Mann", "Nick Ryder", "Melanie Subbiah"],
            published_date=datetime(2020, 5, 28),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="2005.14165"),
            preprint=PreprintInfo(journal_ref="NeurIPS 2020"),
        )
        # Real fake book-chapter reprint pattern: 10.65525/svup.9788199778009.2026.224-230
        fake_reprint = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.65525/svup.9788199778009.2026.224-230",
            authors=["Tom B. Brown", "Benjamin Mann", "Nick Ryder", "Melanie Subbiah"],
            doi="10.65525/svup.9788199778009.2026.224-230",
            venue="Neural Horizons The Uncharted Future of Deep Learning",
            published_date=datetime(2026, 1, 1),
            biblio=BiblioMeta(
                crossref_type="book-chapter",
                pub_type="incollection",
                container_title="Neural Horizons The Uncharted Future of Deep Learning",
                publisher="Swami Vivekananda University",
            ),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, fake_reprint) is False

        # Same authors + exact title, but stale 2025 proceedings/journal >3y lag -> rejected.
        stale_hijack = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.65215/fake2025",
            authors=["Tom B. Brown", "Benjamin Mann", "Nick Ryder", "Melanie Subbiah"],
            doi="10.65215/fake2025",
            venue="Advances in Neural Information Processing Systems",
            published_date=datetime(2025, 11, 13),
            biblio=BiblioMeta(crossref_type="proceedings-article", pub_type="inproceedings"),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, stale_hijack) is False

        # Candidate missing authors when preprint has authors -> rejected.
        no_authors = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.5555/empty-authors",
            authors=[],
            doi="10.5555/empty-authors",
            venue="Advances in Neural Information Processing Systems",
            published_date=datetime(2020, 12, 1),
            biblio=BiblioMeta(crossref_type="proceedings-article", pub_type="inproceedings"),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, no_authors) is False

        # 1-author commentary matching 1 of 4 authors -> rejected.
        one_author_commentary = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.5555/commentary",
            authors=["Tom B. Brown"],
            doi="10.5555/commentary",
            venue="Advances in Neural Information Processing Systems",
            published_date=datetime(2020, 12, 1),
            biblio=BiblioMeta(crossref_type="proceedings-article", pub_type="inproceedings"),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, one_author_commentary) is False

        # Venue conflict against journal_ref ("NeurIPS 2020" vs "IEEE Access") -> rejected.
        wrong_venue = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.1109/access.2021.1",
            authors=["Tom B. Brown", "Benjamin Mann", "Nick Ryder", "Melanie Subbiah"],
            doi="10.1109/access.2021.1",
            venue="IEEE Access",
            published_date=datetime(2021, 1, 1),
            biblio=BiblioMeta(crossref_type="journal-article", pub_type="article"),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, wrong_venue) is False

        # Canonical NeurIPS equivalence ("NeurIPS 2020" vs "Advances in Neural Information Processing Systems") -> accepted!
        real_neurips = Paper(
            title="Language Models are Few-Shot Learners",
            source="crossref",
            paper_id="10.5555/3495724.3495883",
            authors=["Tom B. Brown", "Benjamin Mann", "Nick Ryder", "Melanie Subbiah"],
            doi="10.5555/3495724.3495883",
            venue="Advances in Neural Information Processing Systems",
            published_date=datetime(2020, 12, 1),
            biblio=BiblioMeta(crossref_type="proceedings-article", pub_type="inproceedings"),
        )
        assert is_same_paper_for_upgrade(gpt3_preprint, real_neurips) is True

        # Legitimate LNCS book-chapter within 3 years -> accepted!
        lncs_pre = Paper(
            title="Modular Neural Compression",
            source="arxiv",
            paper_id="2401.11111",
            authors=["Alice Smith", "Bob Jones"],
            published_date=datetime(2024, 1, 10),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="2401.11111"),
        )
        lncs_pub = Paper(
            title="Modular Neural Compression",
            source="crossref",
            paper_id="10.1007/978-3-031-12345-6_10",
            authors=["Alice Smith", "Bob Jones"],
            doi="10.1007/978-3-031-12345-6_10",
            venue="Lecture Notes in Computer Science",
            published_date=datetime(2024, 9, 1),
            biblio=BiblioMeta(
                crossref_type="book-chapter",
                pub_type="incollection",
                container_title="Lecture Notes in Computer Science",
            ),
        )
        assert is_same_paper_for_upgrade(lncs_pre, lncs_pub) is True

        # End-to-end: fake Crossref hit is rejected and preprint is preserved.
        class _Arx:
            def get_paper_by_id(self, _):
                return gpt3_preprint

        class _OA:
            def get_paper_by_id(self, _):
                return None

            def search(self, *a, **kw):
                return []

        class _CRFakeOnly:
            def search(self, *a, **kw):
                return [fake_reprint]

            def get_paper_by_doi(self, _):
                return None

        class _OR:
            def search(self, *a, **kw):
                return []

        res = resolve_many(
            ["2005.14165"],
            store=self._make_store(tmp_path / "fake_doi"),
            source_factory=_StubSources(
                {"arxiv": _Arx(), "openalex": _OA(), "crossref": _CRFakeOnly(), "openreview": _OR()}
            ),
        )[0]
        assert res.upgraded is False
        assert res.publication_status == "preprint"
        assert res.identifiers["magic_wand_id"] == "2005.14165"

    def test_uncorroborated_tier2_upgrade_and_unavailable_crosscheck_degrade_confidence(
        self, tmp_path: Path
    ):
        arx = Paper(
            title="Compact Attention Kernels",
            source="arxiv",
            paper_id="2401.00002",
            authors=["Ada Lovelace"],
            published_date=datetime(2024, 1, 1),
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="2401.00002"),
        )
        cr_pub = Paper(
            title="Compact Attention Kernels",
            source="crossref",
            paper_id="10.18653/v1/2024.acl-long.1",
            authors=["Ada Lovelace"],
            abstract="ACL abstract.",
            doi="10.18653/v1/2024.acl-long.1",
            venue="Proceedings of ACL 2024",
            published_date=datetime(2024, 8, 1),
            biblio=BiblioMeta(
                crossref_type="proceedings-article",
                pub_type="inproceedings",
                published_date_str="2024-08",
            ),
            structured_authors=[AuthorName(first_name="Ada", last_name="Lovelace")],
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx

        class _RateLimitedOA:
            def get_paper_by_id(self, _):
                raise RuntimeError("HTTP 429 quota exhausted")

            def search(self, *a, **kw):
                raise RuntimeError("HTTP 429 quota exhausted")

        class _CR:
            def search(self, *a, **kw):
                return [cr_pub]

            def get_paper_by_doi(self, doi):
                return cr_pub if doi == "10.18653/v1/2024.acl-long.1" else None

        class _OR:
            def search(self, *a, **kw):
                return []

        res_unavail = resolve_many(
            ["2401.00002"],
            store=self._make_store(tmp_path / "t2_unavail"),
            source_factory=_StubSources(
                {"arxiv": _Arx(), "openalex": _RateLimitedOA(), "crossref": _CR(), "openreview": _OR()}
            ),
        )[0]
        assert res_unavail.upgraded is True
        assert res_unavail.verification["needs_verification"] is True
        assert res_unavail.verification["confidence"] == "low"
        assert res_unavail.verification["checks"]["cross_check_status"] == "unavailable"
        codes_u = {w["code"] for w in res_unavail.verification["warnings"]}
        assert "UNCORROBORATED_TITLE_UPGRADE" in codes_u
        assert "CROSS_CHECK_UNAVAILABLE" in codes_u

        # Direct DOI resolve when secondary OpenAlex returns 404 (not_found) -> SINGLE_SOURCE_UNVERIFIED.
        class _EmptyOA:
            def get_paper_by_id(self, _):
                return None

        res_single = resolve_many(
            ["10.18653/v1/2024.acl-long.1"],
            store=self._make_store(tmp_path / "doi_single"),
            source_factory=_StubSources({"crossref": _CR(), "openalex": _EmptyOA()}),
        )[0]
        assert res_single.verification["checks"]["cross_check_status"] == "not_found"
        assert res_single.verification["needs_verification"] is True
        assert res_single.verification["confidence"] == "medium"
        assert any(w["code"] == "SINGLE_SOURCE_UNVERIFIED" for w in res_single.verification["warnings"])

    def test_heuristic_author_split_avoids_middle_initial_and_latin_accent_false_positives(self):
        from paperx.resolve.zotero import split_flat_author

        for clean_name, exp_first, exp_last in [
            ("Aidan N. Gomez", "Aidan N.", "Gomez"),
            ("Tom B. Brown", "Tom B.", "Brown"),
            ("Mary Jane Watson", "Mary Jane", "Watson"),
            ("José García", "José", "García"),
            ("Łukasz Kaiser", "Łukasz", "Kaiser"),
            ("Prekodravac Filipović, Jovana", "Jovana", "Prekodravac Filipović"),
        ]:
            creator, ambiguous = split_flat_author(clean_name)
            assert ambiguous is False, f"unexpected ambiguous flag for {clean_name!r}"
            assert creator["firstName"] == exp_first
            assert creator["lastName"] == exp_last

        for ambig_name in [
            "Laurens van der Maaten",
            "张 三",
            "Cher",
            "Juan Carlos Garcia Lopez",
        ]:
            _creator, ambiguous = split_flat_author(ambig_name)
            assert ambiguous is True, f"expected ambiguous=True for {ambig_name!r}"

    def test_core_and_zenodo_ids_and_formal_zenodo_book_resolution(self, tmp_path: Path):
        # Identifier parsing keeps bare integers as PMID while supporting core:/zenodo: and URLs.
        assert parse_id("42").kind == "pmid"
        assert parse_id("core:42").kind == "core"
        assert parse_id("https://core.ac.uk/works/42").kind == "core"
        assert parse_id("zenodo:19108062").kind == "zenodo"
        assert parse_id("https://zenodo.org/records/19108062").kind == "zenodo"

        # ZenodoSearcher.get_paper_by_id parses formal publication subtype + comma-separated creator names.
        zenodo_book_json = {
            "id": 19108062,
            "doi": "10.1016/C2023-0-52630-8",
            "metadata": {
                "title": "Modern Energy Economics",
                "creators": [{"name": "Prekodravac Filipović, Jovana"}],
                "description": "<p>Book overview.</p>",
                "publication_date": "2025-02-01",
                "resource_type": {"type": "publication", "subtype": "book"},
                "imprint": {"publisher": "Elsevier", "isbn": "9780443219999"},
            },
            "links": {"html": "https://zenodo.org/records/19108062"},
        }
        zen_session = _FakeSession(_FakeResponse(200, json_data=zenodo_book_json))
        zen_src = ZenodoSearcher(registry=_zero_registry(), session=zen_session)
        z_book = zen_src.get_paper_by_id("zenodo:19108062")
        assert z_book is not None
        assert z_book.paper_id == "zenodo:19108062"
        assert z_book.resource_type == "book"
        assert z_book.biblio.pub_type == "book"
        assert z_book.structured_authors == [
            AuthorName(first_name="Jovana", last_name="Prekodravac Filipović")
        ]

        cr_book = Paper(
            title="Modern Energy Economics",
            source="crossref",
            paper_id="10.1016/C2023-0-52630-8",
            authors=["Jovana Prekodravac Filipović"],
            doi="10.1016/C2023-0-52630-8",
            url="https://doi.org/10.1016/C2023-0-52630-8",
            published_date=datetime(2025, 2, 1),
            biblio=BiblioMeta(
                crossref_type="book",
                pub_type="book",
                publisher="Elsevier",
                isbn=("9780443219999",),
                published_date_str="2025-02",
            ),
            structured_authors=[AuthorName(first_name="Jovana", last_name="Prekodravac Filipović")],
        )

        # Zenodo dataset record via 10.5281/zenodo.1234567
        zen_dataset = Paper(
            title="Benchmark Dataset v1",
            source="zenodo",
            paper_id="zenodo:1234567",
            authors=["Ada Lovelace"],
            doi="10.5281/zenodo.1234567",
            published_date=datetime(2024, 5, 1),
            resource_type="dataset",
            biblio=BiblioMeta(pub_type="dataset", published_date_str="2024-05-01"),
            external_ids=ExternalIds(zenodo_id="1234567"),
            structured_authors=[AuthorName(first_name="Ada", last_name="Lovelace")],
        )

        # CORESearcher.get_paper_by_id with 401 -> anonymous fallback and core:<id>
        core_json = {
            "id": 42,
            "title": "Repository Manuscript",
            "authors": [{"name": "Ada Lovelace"}],
            "abstract": "Core abstract.",
            "publishedDate": "2023-04-01",
            "repository": {"name": "Institutional Repo"},
        }
        core_session = _FakeSession(
            _FakeResponse(401, content=b""),
            _FakeResponse(200, json_data=core_json),
        )
        core_src = CORESearcher(api_key="stale", registry=_zero_registry(), session=core_session)
        core_paper = core_src.get_paper_by_id("core:42")
        assert core_paper is not None
        assert core_paper.paper_id == "core:42"
        assert core_paper.external_ids.core_id == "42"

        class _ZenStub:
            def get_paper_by_id(self, ident):
                if ident == "19108062":
                    return z_book
                if ident == "1234567":
                    return zen_dataset
                return None

        class _CRStub:
            def get_paper_by_doi(self, doi):
                return cr_book if doi == "10.1016/C2023-0-52630-8" else None

        class _CoreStub:
            def get_paper_by_id(self, ident):
                return core_paper if ident == "42" else None

        class _EmptyOA:
            def get_paper_by_id(self, _):
                return None

        results = resolve_many(
            ["zenodo:19108062", "10.5281/zenodo.1234567", "core:42"],
            store=self._make_store(tmp_path / "zen_core"),
            source_factory=_StubSources(
                {"zenodo": _ZenStub(), "crossref": _CRStub(), "core": _CoreStub(), "openalex": _EmptyOA()}
            ),
        )
        res_book, res_ds, res_core = results

        assert res_book.publication_status == "published"
        assert res_book.zotero["itemType"] == "book"
        assert res_book.identifiers["magic_wand_id"] == "10.1016/C2023-0-52630-8"
        assert res_book.identifiers["zenodo_id"] == "19108062"

        assert res_ds.publication_status == "repository_item"
        assert res_ds.zotero["itemType"] == "dataset"
        assert res_ds.identifiers["zenodo_id"] == "1234567"

        assert res_core.identifiers["core_id"] == "42"
        assert res_core.publication_status == "repository_item"
        assert res_core.zotero["itemType"] == "report"


class TestFakeDoiDetectionAndMagicWandGuard:
    def _make_store(self, tmp_path: Path) -> Store:
        return Store(tmp_path / "store")

    def test_fake_doi_indexed_in_openalex_requires_verification_and_suppresses_magic_wand(
        self, tmp_path: Path
    ):
        # Tier-2 title upgrade hits a clone journal-article within 3y matching authors,
        # which OpenAlex also indexes (mirroring Crossref). Must flag SUSPICIOUS_DOI_PROVENANCE!
        arx = Paper(
            title="Momentum Contrast for Unsupervised Visual Representation Learning",
            source="arxiv",
            paper_id="2211.05722",
            authors=["Kaiming He", "Haoqi Fan"],
            abstract="MoCo abstract.",
            published_date=datetime(2022, 11, 10),
            biblio=BiblioMeta(pub_type="preprint", published_date_str="2022-11-10"),
            external_ids=ExternalIds(arxiv_id="2211.05722"),
        )
        fake_cr = Paper(
            title="Momentum Contrast for Unsupervised Visual Representation Learning",
            source="crossref",
            paper_id="10.64030/3067-2457.02.01.02",
            authors=["Kaiming He", "Haoqi Fan"],
            abstract="Copied abstract.",
            doi="10.64030/3067-2457.02.01.02",
            venue="Journal of Advances in Civil and Mechanical Engineering",
            published_date=datetime(2025, 2, 10),
            citations=3,
            reference_count=0,
            biblio=BiblioMeta(
                crossref_type="journal-article",
                pub_type="article",
                publisher="WeCMELive Inc",
                published_date_str="2025-02-10",
            ),
            structured_authors=[
                AuthorName(first_name="Kaiming", last_name="He"),
                AuthorName(first_name="Haoqi", last_name="Fan"),
            ],
        )
        mirrored_oa = Paper(
            title="Momentum Contrast for Unsupervised Visual Representation Learning",
            source="openalex",
            paper_id="W999000111",
            authors=["Kaiming He", "Haoqi Fan"],
            doi="10.64030/3067-2457.02.01.02",
            venue="Journal of Advances in Civil and Mechanical Engineering",
            published_date=datetime(2025, 2, 10),
            citations=8,
            reference_count=0,
            references=[],
            biblio=BiblioMeta(
                crossref_type="journal-article",
                pub_type="article",
                published_doi="10.64030/3067-2457.02.01.02",
            ),
        )

        class _Arx:
            def get_paper_by_id(self, _):
                return arx

        class _OA:
            def get_paper_by_id(self, ident):
                return mirrored_oa if ident == "doi:10.64030/3067-2457.02.01.02" else None

            def search(self, *a, **kw):
                return [mirrored_oa]

        class _CR:
            def get_paper_by_doi(self, doi):
                return fake_cr if doi == "10.64030/3067-2457.02.01.02" else None

            def search(self, *a, **kw):
                return [fake_cr]

        class _OR:
            def search(self, *a, **kw):
                return []

        res = resolve_many(
            ["2211.05722"],
            store=self._make_store(tmp_path / "mirrored_fake"),
            source_factory=_StubSources({"arxiv": _Arx(), "openalex": _OA(), "crossref": _CR(), "openreview": _OR()}),
        )[0]
        assert res.verification["needs_verification"] is True
        assert res.verification["confidence"] == "low"
        assert res.verification["verification_reason"] == "data_issue"
        hints = {w["code"]: w["hint"] for w in res.verification["warnings"]}
        hint = hints["SUSPICIOUS_DOI_PROVENANCE"]
        assert "built-in browser" in hint and "CDP" in hint
        assert res.identifiers["magic_wand_id"] == ""
        assert res.identifiers["published_doi"] == "10.64030/3067-2457.02.01.02"
        assert res.verification["checks"]["magic_wand_suppressed"] is True
        assert "https://doi.org/10.64030/3067-2457.02.01.02" in res.verification["verification_urls"]

    def test_direct_fake_doi_and_reprint_chapter_warn_and_suppress_magic_wand(self, tmp_path: Path):
        # Real WeCMELive fake MoCo pattern: institutional author + ref=0 + cited=3
        fake_direct = Paper(
            title="Momentum Contrast for Unsupervised Visual Representation Learning",
            source="crossref",
            paper_id="10.64030/3067-2457.02.01.02",
            authors=[
                "School of Computer Science and Artificial Intelligence, Wuhan University of Technology, Wuhan, Hubei, 430070, China",
                "Ebou A Sowe",
            ],
            abstract="Copied abstract.",
            doi="10.64030/3067-2457.02.01.02",
            venue="Journal of Advances in Civil and Mechanical Engineering",
            published_date=datetime(2025, 2, 10),
            citations=3,
            reference_count=0,
            biblio=BiblioMeta(
                crossref_type="journal-article",
                pub_type="article",
                publisher="WeCMELive Inc",
                published_date_str="2025-02-10",
            ),
            structured_authors=[
                AuthorName(
                    name="School of Computer Science and Artificial Intelligence, Wuhan University of Technology, Wuhan, Hubei, 430070, China"
                ),
                AuthorName(first_name="Ebou", last_name="A Sowe"),
            ],
        )
        fake_direct_oa = Paper(
            title="Momentum Contrast for Unsupervised Visual Representation Learning",
            source="openalex",
            paper_id="W999000112",
            authors=list(fake_direct.authors),
            doi="10.64030/3067-2457.02.01.02",
            published_date=datetime(2025, 2, 10),
            citations=8,
            reference_count=0,
        )
        reprint_chapter = Paper(
            title="Attention Is All You Need",
            source="crossref",
            paper_id="10.1201/9781003561460-19",
            authors=["Ashish Vaswani"],
            abstract="Reprint.",
            doi="10.1201/9781003561460-19",
            venue="Driving Intelligence: The Green Book",
            published_date=datetime(2025, 10, 31),
            citations=7,
            reference_count=0,
            biblio=BiblioMeta(
                crossref_type="book-chapter",
                pub_type="incollection",
                publisher="Routledge",
                published_date_str="2025-10-31",
            ),
            structured_authors=[AuthorName(first_name="Ashish", last_name="Vaswani")],
        )

        class _CR:
            def get_paper_by_doi(self, doi):
                if doi == "10.64030/3067-2457.02.01.02":
                    return fake_direct
                if doi == "10.1201/9781003561460-19":
                    return reprint_chapter
                return None

        class _OA:
            def get_paper_by_id(self, ident):
                if ident == "doi:10.64030/3067-2457.02.01.02":
                    return fake_direct_oa
                return None

        res1, res2 = resolve_many(
            ["10.64030/3067-2457.02.01.02", "10.1201/9781003561460-19"],
            store=self._make_store(tmp_path / "direct_fake"),
            source_factory=_StubSources({"crossref": _CR(), "openalex": _OA()}),
        )
        codes1 = {w["code"] for w in res1.verification["warnings"]}
        assert "INSTITUTIONAL_AUTHOR_ANOMALY" in codes1
        assert "SUSPICIOUS_DOI_PROVENANCE" in codes1
        assert res1.verification["confidence"] == "low"
        assert res1.identifiers["magic_wand_id"] == ""

        codes2 = {w["code"] for w in res2.verification["warnings"]}
        assert "SUSPICIOUS_DOI_PROVENANCE" in codes2
        assert res2.verification["confidence"] == "low"
        assert res2.identifiers["magic_wand_id"] == ""

    def test_legitimate_zero_ref_acl_paper_with_openalex_refs_does_not_false_alarm_and_upstream_preserves_magic_wand(
        self, tmp_path: Path
    ):
        acl_cr = Paper(
            title="Real ACL Paper",
            source="crossref",
            paper_id="10.18653/v1/2024.acl-long.1",
            authors=["Jane Doe"],
            abstract="Real abstract.",
            doi="10.18653/v1/2024.acl-long.1",
            venue="Proceedings of ACL 2024",
            published_date=datetime(2024, 8, 1),
            citations=18,
            reference_count=0,
            biblio=BiblioMeta(
                crossref_type="proceedings-article",
                pub_type="inproceedings",
                publisher="Association for Computational Linguistics",
                published_date_str="2024-08",
            ),
            structured_authors=[AuthorName(first_name="Jane", last_name="Doe")],
        )
        acl_oa = Paper(
            title="Real ACL Paper",
            source="openalex",
            paper_id="W111",
            authors=["Jane Doe"],
            doi="10.18653/v1/2024.acl-long.1",
            published_date=datetime(2024, 8, 1),
            citations=18,
            reference_count=32,
            references=["W1", "W2"],
        )
        nature_cr = Paper(
            title="Deep learning",
            source="crossref",
            paper_id="10.1038/nature14539",
            authors=["Yann LeCun"],
            abstract="Nature abstract.",
            doi="10.1038/nature14539",
            venue="Nature",
            published_date=datetime(2015, 5, 27),
            citations=80051,
            reference_count=103,
            biblio=BiblioMeta(
                crossref_type="journal-article",
                pub_type="article",
                publisher="Springer Science and Business Media LLC",
                published_date_str="2015-05-27",
            ),
            structured_authors=[AuthorName(first_name="Yann", last_name="LeCun")],
        )

        class _CR:
            def get_paper_by_doi(self, doi):
                if doi == "10.18653/v1/2024.acl-long.1":
                    return acl_cr
                if doi == "10.1038/nature14539":
                    return nature_cr
                return None

        class _OA:
            def get_paper_by_id(self, ident):
                if ident == "doi:10.18653/v1/2024.acl-long.1":
                    return acl_oa
                raise RuntimeError("HTTP 429 quota exhausted")

        r_acl, r_nature = resolve_many(
            ["10.18653/v1/2024.acl-long.1", "10.1038/nature14539"],
            store=self._make_store(tmp_path / "acl_nature"),
            source_factory=_StubSources({"crossref": _CR(), "openalex": _OA()}),
        )
        assert r_acl.verification["status"] == "verified"
        assert r_acl.verification["confidence"] == "high"
        assert r_acl.verification["verification_reason"] == "verified"

        assert r_nature.verification["needs_verification"] is True
        assert r_nature.verification["confidence"] == "medium"
        assert r_nature.verification["verification_reason"] == "upstream_unavailable"
        assert r_nature.verification["checks"]["upstream_degraded"] is True
        assert r_nature.verification["checks"]["data_warnings"] == 0
        assert r_nature.identifiers["magic_wand_id"] == "10.1038/nature14539"

    def test_score_and_pick_match_prefers_referenced_edition_over_zero_ref_clone(self):
        from paperx.resolve.matching import score_and_pick_match

        pre = Paper(title="Sample Paper", source="arxiv", paper_id="2301.00001", authors=["Ada Lovelace"])
        clone = Paper(
            title="Sample Paper",
            source="crossref",
            paper_id="10.64030/clone",
            doi="10.64030/clone",
            venue="Fake Journal",
            citations=2,
            reference_count=0,
            biblio=BiblioMeta(pages="1-5"),
        )
        real = Paper(
            title="Sample Paper",
            source="crossref",
            paper_id="10.1109/real",
            doi="10.1109/real",
            venue="IEEE CVPR",
            citations=450,
            reference_count=38,
            biblio=BiblioMeta(pages="100-110"),
        )
        assert score_and_pick_match(pre, [clone, real]) is real

    def test_title_mismatch_suppresses_magic_wand_id(self, tmp_path: Path):
        cr = Paper(
            title="Electromagnetic Interference Shielding Materials",
            source="crossref",
            paper_id="10.1016/c2023-0-52630-8",
            authors=["Jovana Prekodravac Filipović"],
            abstract="Book.",
            doi="10.1016/c2023-0-52630-8",
            published_date=datetime(2026, 1, 1),
            biblio=BiblioMeta(crossref_type="edited-book", pub_type="book"),
            structured_authors=[AuthorName(first_name="Jovana", last_name="Prekodravac Filipović")],
        )
        oa = Paper(
            title="Completely Unrelated Monograph Volume Two",
            source="openalex",
            paper_id="W777",
            authors=["Jovana Prekodravac Filipović"],
            published_date=datetime(2026, 1, 1),
        )
        res = resolve_many(
            ["10.1016/c2023-0-52630-8"],
            store=self._make_store(tmp_path / "mismatch_mw"),
            source_factory=_StubSources(
                {
                    "crossref": type("_C", (), {"get_paper_by_doi": lambda self, _: cr})(),
                    "openalex": type("_O", (), {"get_paper_by_id": lambda self, _: oa})(),
                }
            ),
        )[0]
        assert any(w["code"] == "CROSS_SOURCE_TITLE_MISMATCH" for w in res.verification["warnings"])
        assert res.identifiers["magic_wand_id"] == ""
        assert res.identifiers["published_doi"] == "10.1016/c2023-0-52630-8"
        assert res.verification["checks"]["magic_wand_suppressed"] is True
