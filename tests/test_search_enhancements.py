"""Offline regression tests for D8 (sort/min-citations), D16 (year ranges), and D17 (single-source filter)."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import requests

from paperx.cli import app, commands
from paperx.cli.output import EXIT_OK, EXIT_USAGE
from paperx.cli.search_batch import BatchInputError, load_queries, run_batch
from paperx.core.config import Settings
from paperx.core.health import SourceHealth
from paperx.core.http import extract_error_detail
from paperx.core.model import BiblioMeta, ExternalIds, Paper, dedupe, postprocess_papers
from paperx.core.ratelimit import RateLimiterRegistry
from paperx.sources import SearchResult, parse_year_range, search_all_sync, validate_source_filter
from paperx.sources.arxiv import ArxivSearcher
from paperx.sources.core import CORESearcher
from paperx.sources.crossref import CrossRefSearcher
from paperx.sources.europepmc import EuropePMCSearcher
from paperx.sources.openalex import OpenAlexSearcher
from paperx.sources.openreview import OpenReviewSearcher
from paperx.sources.zenodo import ZenodoSearcher


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        *,
        content: bytes | str = b"",
        json_data: Any = None,
        text: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.content = content.encode("utf-8") if isinstance(content, str) else content
        self._json_data = json_data
        self.text = text if text is not None else self.content.decode("utf-8", "replace")
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("no json body")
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
            return _FakeResponse(200, json_data={})
        return self._responses.pop(0)


def _zero_registry() -> RateLimiterRegistry:
    settings = Settings.resolve(".")
    settings.host_intervals = {k: 0.0 for k in settings.host_intervals}
    return RateLimiterRegistry(settings)


def _stub_source(name: str, papers: list[Paper]):
    class _Stub:
        def __init__(self) -> None:
            self.name = name
            self.calls: list[dict[str, Any]] = []

        def search(self, query: str, *, limit: int = 10, **kwargs: Any) -> list[Paper]:
            self.calls.append({"query": query, "limit": limit, **kwargs})
            return list(papers)

    return _Stub()


# ---------------------------------------------------------------- D8: sort & min-citations


class TestPostprocessSortAndCitations:
    def test_postprocess_sort_citations_preserves_ties_and_relevance(self):
        p1 = Paper(title="Low", source="arxiv", citations=10)
        p2 = Paper(title="High First", source="openalex", citations=200)
        p3 = Paper(title="High Second", source="crossref", citations=200)
        p4 = Paper(title="Zero", source="zenodo", citations=0)

        rel = postprocess_papers([p1, p2, p3, p4], sort="relevance")
        assert [p.title for p in rel] == ["Low", "High First", "High Second", "Zero"]

        by_cit = postprocess_papers([p1, p2, p3, p4], sort="citations")
        assert [p.title for p in by_cit] == ["High First", "High Second", "Low", "Zero"]

        filtered = postprocess_papers([p1, p2, p3, p4], sort="citations", min_citations=100)
        assert [p.title for p in filtered] == ["High First", "High Second"]

    def test_postprocess_sort_date_handles_aware_naive_date_str_and_none(self):
        p_none = Paper(title="Undated", source="crossref", published_date=None)
        p_old = Paper(title="Old", source="arxiv", published_date=datetime(2020, 5, 1))
        p_aware = Paper(
            title="Aware",
            source="openreview",
            published_date=datetime(2024, 6, 1, 12, 0, tzinfo=timezone.utc),
        )
        p_str = Paper(title="StrNewest", source="core", published_date="2025-02-10")
        p_date = Paper(title="DateMid", source="zenodo", published_date=date(2023, 12, 31))

        ordered = postprocess_papers([p_none, p_old, p_aware, p_str, p_date], sort="date")
        assert [p.title for p in ordered] == [
            "StrNewest",
            "Aware",
            "DateMid",
            "Old",
            "Undated",
        ]

    def test_sort_and_min_citations_happen_after_dedupe_and_keep_first_wins(self):
        # Low-citation first paper vs arXiv paper enriched with 500 citations from OpenAlex.
        other = Paper(
            title="Other Paper",
            source="openalex",
            paper_id="W1",
            doi="10.1000/other",
            citations=50,
            published_date=datetime(2025, 1, 1),
        )
        arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani"],
            pdf_url="https://arxiv.org/pdf/1706.03762v7.pdf",
            published_date=datetime(2017, 6, 12),
            citations=0,
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )
        oa_dup = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani"],
            doi="10.1145/123456",
            pdf_url="https://other.invalid/paper.pdf",
            citations=500,
            biblio=BiblioMeta(pub_type="inproceedings"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )
        src_arx = _stub_source("arxiv", [arx])
        src_oa = _stub_source("openalex", [other, oa_dup])

        result = search_all_sync(
            "attention",
            [src_arx, src_oa],
            sort="citations",
            min_citations=100,
        )
        # Connector kwargs must NOT receive CLI post-processing 'sort'/'min_citations'.
        assert "sort" not in src_arx.calls[0]
        assert "min_citations" not in src_arx.calls[0]
        assert len(result.papers) == 1
        winner = result.papers[0]
        assert winner.source == "arxiv"
        assert winner.paper_id == "1706.03762v7"
        assert winner.pdf_url == "https://arxiv.org/pdf/1706.03762v7.pdf"
        assert winner.citations == 500

    def test_cli_search_sort_and_min_citations_json_and_table(self, monkeypatch, capsys):
        papers = [
            Paper(
                title="Older Cited",
                source="arxiv",
                paper_id="1706.03762",
                authors=["Ada Lovelace"],
                published_date=datetime(2017, 6, 12),
                citations=900,
            ),
            Paper(
                title="Newer Uncited",
                source="crossref",
                paper_id="10.1/new",
                authors=["Alan Turing"],
                published_date=datetime(2025, 3, 1),
                citations=5,
            ),
        ]

        def fake_search(query, sources=None, **kwargs):
            return SearchResult(
                papers=list(papers),
                health={"arxiv": SourceHealth.ok("arxiv", 1), "crossref": SourceHealth.ok("crossref", 1)},
                query=query,
            )

        monkeypatch.setattr(commands, "search_all_sync", fake_search)

        code = app.main(["search", "q", "--sort", "citations", "--min-citations", "100", "--json"])
        assert code == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["count"] == 1
        assert [p["title"] for p in payload["papers"]] == ["Older Cited"]
        assert "_show_citations" not in payload

        code = app.main(["search", "q", "--sort", "date", "--json"])
        assert code == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert [p["title"] for p in payload["papers"]] == ["Newer Uncited", "Older Cited"]

        code = app.main(["search", "q", "--sort", "citations"])
        assert code == EXIT_OK
        table_out = capsys.readouterr().out
        assert "cited" in table_out
        assert "900" in table_out

    def test_cli_invalid_sort_and_min_citations_exit_usage(self, capsys):
        assert app.main(["search", "q", "--sort", "bogus"]) == EXIT_USAGE
        assert app.main(["search", "q", "--min-citations", "-5"]) == EXIT_USAGE
        capsys.readouterr()


# ---------------------------------------------------------------- D16: year ranges


class TestYearRanges:
    @pytest.mark.parametrize(
        "raw, expected_start, expected_end, expected_canonical",
        [
            (2024, 2024, 2024, 2024),
            ("2024", 2024, 2024, 2024),
            (" 2024-2024 ", 2024, 2024, 2024),
            ("2020-2025", 2020, 2025, "2020-2025"),
            ("2022-", 2022, None, "2022-"),
            ("-2024", None, 2024, "-2024"),
        ],
    )
    def test_parse_year_range_valid(self, raw, expected_start, expected_end, expected_canonical):
        yr = parse_year_range(raw)
        assert yr is not None
        assert yr.start == expected_start
        assert yr.end == expected_end
        assert yr.canonical == expected_canonical

    @pytest.mark.parametrize(
        "bad",
        ["", "   ", "-", "2025-2020", "2020-2022-2024", "202", "abcd", "0999", True, 2024.5],
    )
    def test_parse_year_range_invalid(self, bad):
        with pytest.raises(ValueError):
            parse_year_range(bad)

    def test_cli_year_range_validation_and_forwarding(self, monkeypatch, capsys):
        seen_kwargs: list[dict[str, Any]] = []

        def fake_search(query, sources=None, **kwargs):
            seen_kwargs.append(kwargs)
            return SearchResult(papers=[], health={}, query=query)

        monkeypatch.setattr(commands, "search_all_sync", fake_search)

        assert app.main(["search", "q", "--year", "2020-2025", "--json"]) == EXIT_OK
        assert app.main(["search", "q", "--year", "2022-", "--json"]) == EXIT_OK
        assert app.main(["search", "q", "--year=-2024", "--json"]) == EXIT_OK
        assert app.main(["search", "q", "--year", "-2024", "--json"]) == EXIT_OK
        assert app.main(["search", "q", "--year", "2024", "--json"]) == EXIT_OK
        assert [kw["year"] for kw in seen_kwargs] == ["2020-2025", "2022-", "-2024", "-2024", 2024]

        assert app.main(["search", "q", "--year", "2025-2020"]) == EXIT_USAGE
        assert app.main(["search", "q", "--year", "notayear"]) == EXIT_USAGE
        capsys.readouterr()

    def test_arxiv_year_ranges_and_pre_1990_short_circuit(self):
        empty_xml = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        for year_spec, expected_clause in [
            ("2020-2022", "submittedDate:[202001010000 TO 202212312359]"),
            ("2022-", "submittedDate:[202201010000 TO 999912312359]"),
            ("-2024", "submittedDate:[199001010000 TO 202412312359]"),
            (2024, "submittedDate:[202401010000 TO 202412312359]"),
        ]:
            session = _FakeSession(_FakeResponse(200, content=empty_xml))
            src = ArxivSearcher(registry=_zero_registry(), session=session)
            src.search("transformer", limit=3, year=year_spec)
            assert expected_clause in session.calls[0]["params"]["search_query"]

        # Pre-1990 upper bound short-circuits without hitting the network.
        session = _FakeSession()
        src = ArxivSearcher(registry=_zero_registry(), session=session)
        assert src.search("transformer", limit=3, year="-1985") == []
        assert session.calls == []

    def test_crossref_year_ranges(self):
        for year_spec, expected_sub in [
            ("2020-2022", "from-pub-date:2020-01-01,until-pub-date:2022-12-31"),
            ("2022-", "from-pub-date:2022-01-01"),
            ("-2024", "until-pub-date:2024-12-31"),
        ]:
            session = _FakeSession(_FakeResponse(200, json_data={"message": {"items": []}}))
            src = CrossRefSearcher(registry=_zero_registry(), session=session)
            src.search("transformer", limit=3, year=year_spec)
            assert session.calls[0]["params"]["filter"] == expected_sub

    def test_openalex_year_ranges(self):
        for year_spec, expected_filter in [
            (2024, "publication_year:2024"),
            ("2020-2022", "publication_year:2020-2022"),
            ("2022-", "publication_year:2022-"),
            ("-2024", "publication_year:-2024"),
        ]:
            session = _FakeSession(_FakeResponse(200, json_data={"results": []}))
            src = OpenAlexSearcher(registry=_zero_registry(), session=session)
            src.search("transformer", limit=3, year=year_spec)
            assert session.calls[0]["params"]["filter"] == expected_filter

    def test_europepmc_year_ranges(self):
        for year_spec, expected_q in [
            (2024, "(transformer) AND (PUB_YEAR:2024)"),
            ("2020-2022", "(transformer) AND (PUB_YEAR:[2020 TO 2022])"),
            ("2022-", "(transformer) AND (PUB_YEAR:[2022 TO *])"),
            ("-2024", "(transformer) AND (PUB_YEAR:[* TO 2024])"),
        ]:
            session = _FakeSession(_FakeResponse(200, json_data={"resultList": {"result": []}}))
            src = EuropePMCSearcher(registry=_zero_registry(), session=session)
            src.search("transformer", limit=3, year=year_spec)
            params = session.calls[0]["params"]
            assert params["query"] == expected_q
            assert "year" not in params

    def test_core_year_ranges_and_year_published_fallback(self):
        for year_spec, expected_q in [
            (2024, "(transformer) AND yearPublished:2024"),
            ("2020-2022", "(transformer) AND yearPublished>=2020 AND yearPublished<=2022"),
            ("2022-", "(transformer) AND yearPublished>=2022"),
            ("-2024", "(transformer) AND yearPublished<=2024"),
        ]:
            session = _FakeSession(_FakeResponse(200, json_data={"results": []}))
            src = CORESearcher(registry=_zero_registry(), session=session)
            src.search("transformer", limit=3, year=year_spec)
            params = session.calls[0]["params"]
            assert params["q"] == expected_q
            assert "year" not in params

        # Fallback to yearPublished when publishedDate is missing.
        session = _FakeSession(
            _FakeResponse(
                200,
                json_data={"results": [{"id": 7, "title": "CORE Item", "yearPublished": 2021}]},
            )
        )
        src = CORESearcher(registry=_zero_registry(), session=session)
        papers = src.search("transformer", limit=1)
        assert len(papers) == 1
        assert papers[0].published_date == datetime(2021, 1, 1)

    def test_zenodo_year_ranges(self):
        for year_spec, expected_clause in [
            (2024, "publication_date:[2024-01-01 TO 2024-12-31]"),
            ("2020-2022", "publication_date:[2020-01-01 TO 2022-12-31]"),
            ("2022-", "publication_date:[2022-01-01 TO *]"),
            ("-2024", "publication_date:[* TO 2024-12-31]"),
        ]:
            session = _FakeSession(_FakeResponse(200, json_data={"hits": {"hits": []}}))
            src = ZenodoSearcher(registry=_zero_registry(), session=session)
            src.search("attention transformer", limit=3, year=year_spec)
            assert session.calls[0]["params"]["q"] == f"(attention AND transformer) AND {expected_clause}"

    def test_openreview_year_ranges(self):
        notes = [
            {
                "id": "n2019",
                "forum": "n2019",
                "readers": ["everyone"],
                "content": {"title": {"value": "Old"}, "authors": {"value": ["A"]}, "venue": {"value": "ICLR 2019"}},
            },
            {
                "id": "n2021",
                "forum": "n2021",
                "readers": ["everyone"],
                "content": {"title": {"value": "Mid"}, "authors": {"value": ["A"]}, "venue": {"value": "ICLR 2021"}},
            },
            {
                "id": "n2024",
                "forum": "n2024",
                "readers": ["everyone"],
                "content": {"title": {"value": "New"}, "authors": {"value": ["A"]}, "venue": {"value": "ICLR 2024"}},
            },
        ]
        session = _FakeSession(_FakeResponse(200, json_data={"notes": notes}))
        src = OpenReviewSearcher(registry=_zero_registry(), session=session)
        assert [p.paper_id for p in src.search("q", limit=5, year="2020-2022")] == ["n2021"]

        session2 = _FakeSession(_FakeResponse(200, json_data={"notes": notes}))
        src2 = OpenReviewSearcher(registry=_zero_registry(), session=session2)
        assert [p.paper_id for p in src2.search("q", limit=5, year="2021-")] == ["n2021", "n2024"]

        session3 = _FakeSession(_FakeResponse(200, json_data={"notes": notes}))
        src3 = OpenReviewSearcher(registry=_zero_registry(), session=session3)
        assert [p.paper_id for p in src3.search("q", limit=5, year="-2021")] == ["n2019", "n2021"]


# ---------------------------------------------------------------- D17: --filter


class TestSingleSourceFilter:
    @pytest.mark.parametrize("source", ["openalex", "crossref"])
    def test_validate_source_filter_accepts_supported_single_sources(self, source):
        assert validate_source_filter([source], "  is_oa:true, ") == "is_oa:true"

    @pytest.mark.parametrize(
        "sources",
        [
            [],
            ["arxiv"],
            ["openreview"],
            ["europepmc"],
            ["core"],
            ["zenodo"],
            ["openalex", "crossref"],
            ["arxiv", "openalex"],
        ],
    )
    def test_validate_source_filter_rejects_multi_or_unsupported(self, sources):
        with pytest.raises(ValueError) as exc:
            validate_source_filter(sources, "is_oa:true")
        msg = str(exc.value)
        assert "openalex" in msg and "crossref" in msg

    def test_cli_filter_validation_and_forwarding(self, monkeypatch, capsys):
        calls: list[tuple[Any, dict[str, Any]]] = []

        def fake_search(query, sources=None, **kwargs):
            calls.append((sources, kwargs))
            return SearchResult(papers=[], health={}, query=query)

        monkeypatch.setattr(commands, "search_all_sync", fake_search)

        assert app.main(["search", "q", "-s", "openalex", "--filter", "is_oa:true", "--json"]) == EXIT_OK
        assert app.main(["search", "q", "-s", "crossref", "--filter", "has-abstract:true,prefix:10.1145", "--year", "2020-2022", "--json"]) == EXIT_OK
        assert calls == [
            (["openalex"], {"limit": 10, "timeout": 35.0, "filter": "is_oa:true"}),
            (["crossref"], {"limit": 10, "timeout": 35.0, "filter": "has-abstract:true,prefix:10.1145", "year": "2020-2022"}),
        ]

        # Multi-source, default all-sources, unsupported single source, and empty filter all fail with exit 1.
        for bad_argv in [
            ["search", "q", "--filter", "is_oa:true"],
            ["search", "q", "-s", "openalex,crossref", "--filter", "is_oa:true"],
            ["search", "q", "-s", "arxiv", "--filter", "ti:foo"],
            ["search", "q", "-s", "openalex", "--filter", "   "],
        ]:
            assert app.main(bad_argv) == EXIT_USAGE
            err = capsys.readouterr().err
            if "--filter" in bad_argv and "   " not in bad_argv:
                assert "openalex" in err and "crossref" in err

    def test_crossref_and_openalex_compose_filter_with_year(self):
        oa_sess = _FakeSession(_FakeResponse(200, json_data={"results": []}))
        oa = OpenAlexSearcher(registry=_zero_registry(), session=oa_sess)
        oa.search("q", limit=2, filter="is_oa:true,type:article", year="2020-2022")
        assert oa_sess.calls[0]["params"]["filter"] == "is_oa:true,type:article,publication_year:2020-2022"

        cr_sess = _FakeSession(_FakeResponse(200, json_data={"message": {"items": []}}))
        cr = CrossRefSearcher(registry=_zero_registry(), session=cr_sess)
        cr.search("q", limit=2, filter="prefix:10.1145,type:proceedings-article", year="2020-2022")
        assert cr_sess.calls[0]["params"]["filter"] == (
            "prefix:10.1145,type:proceedings-article,from-pub-date:2020-01-01,until-pub-date:2022-12-31"
        )

    def test_http_400_extracts_readable_upstream_error(self):
        oa_400 = _FakeResponse(
            400,
            json_data={"error": "Invalid query parameters error.", "message": "bogus_field is not a valid field."},
        )
        assert "bogus_field is not a valid field." in extract_error_detail(oa_400)

        cr_400 = _FakeResponse(
            400,
            json_data={
                "status": "failed",
                "message-type": "validation-failure",
                "message": [{"type": "filter-not-available", "message": "Filter 'bogus-field' specified but there is no such filter"}],
            },
        )
        assert "Filter 'bogus-field' specified" in extract_error_detail(cr_400)

        html_400 = _FakeResponse(400, text="<html><body>Bad Request</body></html>")
        assert extract_error_detail(html_400) == ""

        oa = OpenAlexSearcher(registry=_zero_registry(), session=_FakeSession(oa_400))
        with pytest.raises(requests.HTTPError, match="bogus_field is not a valid field"):
            oa.search("q", limit=1, filter="bogus_field:true")

        cr = CrossRefSearcher(registry=_zero_registry(), session=_FakeSession(cr_400))
        with pytest.raises(requests.HTTPError, match="bogus-field"):
            cr.search("q", limit=1, filter="bogus-field:true")


# ---------------------------------------------------------------- search-batch integration


class TestSearchBatchEnhancements:
    def test_year_normalization_and_cache_key_stability(self, tmp_path: Path):
        p1 = tmp_path / "q1.json"
        p1.write_text(
            json.dumps([
                {"id": "a", "query": "t", "year": 2024},
                {"id": "b", "query": "t", "year": "2024"},
                {"id": "c", "query": "t", "year": "2024-2024"},
                {"id": "d", "query": "t", "year": " 2020-2022 "},
                {"id": "e", "query": "t", "year": "2020-2022"},
            ]),
            encoding="utf-8",
        )
        items = load_queries(p1)
        assert items[0]["year"] == 2024
        assert items[0]["cache_key"] == items[1]["cache_key"] == items[2]["cache_key"]
        assert items[3]["year"] == "2020-2022"
        assert items[3]["cache_key"] == items[4]["cache_key"]
        assert items[0]["cache_key"] != items[3]["cache_key"]

    def test_batch_supports_sort_min_citations_filter_and_cache_invalidation(self, tmp_path: Path):
        in_path = tmp_path / "queries.json"
        out_path = tmp_path / "out.json"
        in_path.write_text(
            json.dumps([
                {
                    "id": "q1",
                    "query": "transformers",
                    "sources": "openalex",
                    "year": "2020-2022",
                    "sort": "citations",
                    "min_citations": 100,
                    "filter": "is_oa:true",
                }
            ]),
            encoding="utf-8",
        )
        calls: list[dict[str, Any]] = []

        def fake_search(query, sources, **kwargs):
            calls.append({"query": query, "sources": sources, **kwargs})
            return SearchResult(
                papers=[
                    Paper(title="Low", source="openalex", citations=20),
                    Paper(title="Mid", source="openalex", citations=120),
                    Paper(title="Top", source="openalex", citations=300),
                ],
                health={"openalex": SourceHealth.ok("openalex", 3)},
                query=query,
            )

        res1 = run_batch(in_path, out_path, search_fn=fake_search)
        assert calls[0] == {
            "query": "transformers",
            "sources": ["openalex"],
            "limit": 10,
            "timeout": 35.0,
            "year": "2020-2022",
            "filter": "is_oa:true",
            "sort": "citations",
            "min_citations": 100,
        }
        assert [p["title"] for p in res1["queries"][0]["papers"]] == ["Top", "Mid"]

        # Re-run with unchanged options uses cache.
        res2 = run_batch(in_path, out_path, search_fn=fake_search)
        assert len(calls) == 1
        assert res2["queries"][0]["status"] == "cached"

        # Changing min_citations invalidates cache.
        in_path.write_text(
            json.dumps([
                {
                    "id": "q1",
                    "query": "transformers",
                    "sources": "openalex",
                    "year": "2020-2022",
                    "sort": "citations",
                    "min_citations": 200,
                    "filter": "is_oa:true",
                }
            ]),
            encoding="utf-8",
        )
        res3 = run_batch(in_path, out_path, search_fn=fake_search)
        assert len(calls) == 2
        assert [p["title"] for p in res3["queries"][0]["papers"]] == ["Top"]

    def test_batch_rejects_invalid_filter_sort_and_year_range(self, tmp_path: Path):
        for bad_entry in [
            {"query": "a", "year": "2025-2020"},
            {"query": "a", "sort": "bogus"},
            {"query": "a", "min_citations": -1},
            {"query": "a", "sources": "arxiv", "filter": "is_oa:true"},
            {"query": "a", "sources": "openalex,crossref", "filter": "is_oa:true"},
        ]:
            path = tmp_path / "bad.json"
            path.write_text(json.dumps([bad_entry]), encoding="utf-8")
            with pytest.raises(BatchInputError):
                load_queries(path)

    def test_cli_search_batch_forwards_sort_and_min_citations(self, monkeypatch, tmp_path: Path):
        import importlib

        in_path = tmp_path / "queries.json"
        out_path = tmp_path / "out.json"
        in_path.write_text(json.dumps(["q"]), encoding="utf-8")

        live_batch = importlib.import_module("paperx.cli.search_batch")
        live_sources = importlib.import_module("paperx.sources")
        live_health = importlib.import_module("paperx.core.health")
        live_model = importlib.import_module("paperx.core.model")

        def fake_search(query, sources, **kwargs):
            return live_sources.SearchResult(
                papers=[
                    live_model.Paper(title="A", source="openalex", citations=10),
                    live_model.Paper(title="B", source="openalex", citations=50),
                ],
                health={"openalex": live_health.SourceHealth.ok("openalex", 2)},
                query=query,
            )

        monkeypatch.setattr(live_batch, "search_all_sync", fake_search)
        code = app.main([
            "search-batch",
            str(in_path),
            "-o",
            str(out_path),
            "--sort",
            "citations",
            "--min-citations",
            "20",
            "--json",
        ])
        assert code == EXIT_OK
        saved = json.loads(out_path.read_text(encoding="utf-8"))
        assert [p["title"] for p in saved["queries"][0]["papers"]] == ["B"]


class TestRound7Regressions:
    def test_crossref_overfetch_fills_limit_past_non_paper_types(self):
        items = [
            {"DOI": f"10.1000/comp.{i}", "type": "component", "title": [f"Figure {i}"]}
            for i in range(6)
        ] + [
            {"DOI": "10.1000/rev.1", "type": "peer-review", "title": ["Review of X"]},
            {"DOI": "10.1000/fig.1", "type": "figure", "title": ["Fig 1"]},
            {"DOI": "10.1145/1", "type": "proceedings-article", "title": ["Paper One"]},
            {"DOI": "10.1145/2", "type": "journal-article", "title": ["Paper Two"]},
            {"DOI": "10.1145/3", "type": "proceedings-article", "title": ["Paper Three"]},
            {"DOI": "10.1145/4", "type": "journal-article", "title": ["Paper Four"]},
        ]
        cr_session = _FakeSession(_FakeResponse(200, json_data={"message": {"items": items}}))
        cr = CrossRefSearcher(registry=_zero_registry(), session=cr_session)
        papers = cr.search("transformer attention", limit=3)
        assert cr_session.calls[0]["params"]["rows"] >= 12
        assert [p.title for p in papers] == ["Paper One", "Paper Two", "Paper Three"]

    def test_openreview_clamps_limit_above_1000_and_classifies_errors(self):
        from paperx.core.http import classify_source_error
        from paperx.sources.openreview import OpenReviewError

        session = _FakeSession(_FakeResponse(200, json_data={"notes": []}))
        src = OpenReviewSearcher(registry=_zero_registry(), session=session)
        assert src.search("transformer", limit=1001) == []
        assert session.calls[0]["params"]["limit"] == 100

        err = OpenReviewError("OpenReview API returned HTTP 406", kind="http_4xx")
        assert classify_source_error(err)["kind"] == "http_4xx"

    def test_search_table_prints_duplicate_title_hint_without_altering_json(self, monkeypatch, capsys):
        dup_a = Paper(
            title="SpikeZIP-TF: Spiking Transformer",
            source="openreview",
            paper_id="or1",
            authors=["Alice Smith"],
            venue="CoRR",
        )
        dup_b = Paper(
            title="SpikeZIP-TF: Spiking Transformer",
            source="openreview",
            paper_id="or2",
            authors=["Alice Smith"],
            venue="ICLR 2024",
        )

        def fake_search(query, sources=None, **kwargs):
            out = dedupe([dup_a, dup_b], merge_fuzzy=bool(kwargs.get("merge_fuzzy")))
            return SearchResult(papers=out, health={"openreview": SourceHealth.ok("openreview", 2)}, query=query)

        monkeypatch.setattr(commands, "search_all_sync", fake_search)

        assert app.main(["search", "spikezip"]) == EXIT_OK
        table_out = capsys.readouterr().out
        assert "1 duplicate-title record could be merged with --merge-fuzzy" in table_out

        assert app.main(["search", "spikezip", "--json"]) == EXIT_OK
        json_out = json.loads(capsys.readouterr().out)
        assert json_out["count"] == 2
        assert not any(k.startswith("_") for k in json_out)

        assert app.main(["search", "spikezip", "--merge-fuzzy"]) == EXIT_OK
        merged_out = capsys.readouterr().out
        assert "--merge-fuzzy" not in merged_out

    def test_python_m_paperx_entrypoint_runs(self, capsys):
        import runpy

        with pytest.raises(SystemExit) as exc:
            monkeypatch_argv = ["paperx", "--version"]
            import sys

            old_argv = sys.argv
            try:
                sys.argv = monkeypatch_argv
                runpy.run_module("paperx", run_name="__main__")
            finally:
                sys.argv = old_argv
        assert exc.value.code == 0
        assert "paperx " in capsys.readouterr().out


class TestRound8SearchDiagnostics:
    def test_min_citations_all_filtered_surfaces_counts_and_note(self, monkeypatch, capsys):
        def fake_search(query, sources=None, **kwargs):
            # Simulate real search_all_sync returning already-postprocessed empty list + counts.
            assert kwargs.get("min_citations") == 99999
            return SearchResult(
                papers=[],
                query=query,
                health={"openalex": SourceHealth.ok("openalex", 4)},
                deduped_count=4,
                filtered_out=4,
            )

        monkeypatch.setattr(commands, "search_all_sync", fake_search)

        assert app.main(["search", "attention", "--min-citations", "99999"]) == EXIT_OK
        table_out = capsys.readouterr().out
        assert "0 papers for 'attention'" in table_out
        assert "4 deduped paper(s) filtered out by --min-citations 99999" in table_out

        assert app.main(["search", "attention", "--min-citations", "99999", "--json"]) == EXIT_OK
        payload = json.loads(capsys.readouterr().out)
        assert payload["count"] == 0
        assert payload["deduped_count"] == 4
        assert payload["filtered_out"] == 4
        assert "_min_citations" not in payload

    def test_query_relevance_warnings_for_cjk_and_multiword_zero_overlap(self, monkeypatch, capsys):
        class _StubSource:
            name = "openalex"

            def __init__(self, papers: list[Paper]) -> None:
                self._papers = papers

            def search(self, query, limit=10, **kwargs):
                return list(self._papers)

        off_topic = [
            Paper(
                title="Quantum Dots in Photonic Cavities",
                source="openalex",
                paper_id="W1",
                abstract="Experimental optical cavity spectroscopy.",
            )
        ]

        # CJK zero-overlap triggers warning.
        cjk_res = search_all_sync("大语言模型综述", [_StubSource(off_topic)])
        assert any("CJK" in w for w in cjk_res.warnings)

        # Multi-word English query with zero term overlap triggers warning.
        en_res = search_all_sync("graph neural reasoning", [_StubSource(off_topic)])
        assert any("match query terms" in w for w in en_res.warnings)

        # Single-char unit test query 'q' does NOT emit spurious warning.
        single_res = search_all_sync("q", [_StubSource(off_topic)])
        assert single_res.warnings == []

        # Matching query does NOT emit warning.
        matched_res = search_all_sync(
            "quantum photonic cavities", [_StubSource(off_topic)]
        )
        assert matched_res.warnings == []

        # CLI surfaces SearchResult.warnings in JSON and stderr warning in table mode.
        monkeypatch.setattr(commands, "search_all_sync", lambda *a, **kw: en_res)
        assert app.main(["search", "graph neural reasoning", "--json"]) == EXIT_OK
        cli_json = json.loads(capsys.readouterr().out)
        assert cli_json["warnings"] == en_res.warnings

        assert app.main(["search", "graph neural reasoning"]) == EXIT_OK
        captured = capsys.readouterr()
        assert "warning:" in captured.err and "match query terms" in captured.err
