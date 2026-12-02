"""Paper model: identity, coercion, and lossless round-trip."""

from __future__ import annotations

import logging
from datetime import date, datetime

import pytest

from paperx.core.model import (
    AuthorName,
    BiblioMeta,
    ExternalIds,
    Paper,
    author_surname,
    dedupe,
    first_author_surname,
    normalize_title_key,
    to_doi,
)


class TestIdentity:
    def test_doi_wins(self):
        a = Paper(title="T", source="arxiv", doi="10.1/X")
        assert a.identity_keys(include_title=False) == ("doi:10.1/x",)

    def test_doi_normalised_case(self):
        a = Paper(title="A", source="s", doi="10.1038/NATURE12373")
        b = Paper(title="B", source="s", doi="10.1038/nature12373")
        assert a.identity_keys(include_title=False) == b.identity_keys(include_title=False)

    def test_title_plus_first_author(self):
        a = Paper(title="Deep  Learning", source="x", authors=["Smith, J", "Doe, A"])
        b = Paper(title="deep learning", source="y", authors=["Smith, J"])
        assert a.identity_keys() == b.identity_keys() == ("ntitle:deep learning|surname:smith",)

    def test_title_only(self):
        a = Paper(title="Solo Paper", source="x")
        assert a.identity_keys() == ("ntitle:solo paper|surname:",)

    def test_id_fallback(self):
        a = Paper(title="", source="zenodo", paper_id="ABC123")
        assert a.identity_keys() == ("id:zenodo:abc123",)

    def test_key_normalises_doi_url_and_prefix(self):
        url_doi = Paper(title="T", source="s", doi="https://doi.org/10.1000/ABC")
        prefixed_doi = Paper(title="T", source="s", doi="doi: 10.1000/ABC.")
        bare_doi = Paper(title="T", source="s", doi="10.1000/abc")
        assert url_doi.identity_keys(include_title=False) == ("doi:10.1000/abc",)
        assert prefixed_doi.identity_keys(include_title=False) == ("doi:10.1000/abc",)
        assert bare_doi.identity_keys(include_title=False) == ("doi:10.1000/abc",)


class TestCoercion:
    def test_author_string_split(self):
        a = Paper(title="T", source="s", authors="Alice; Bob and Carol & Dave")
        assert a.authors == ["Alice", "Bob", "Carol", "Dave"]

    def test_family_comma_author_stays_whole(self):
        """'Zhang, Wei' is one author, not two half-names.

        The comma branch used to fire on any uppercase-initial comma, so a
        single 'Family, Given' name was split in two and the author list
        doubled for sources handing back that format.
        """
        a = Paper(title="T", source="s", authors="Zhang, Wei")
        assert a.authors == ["Zhang, Wei"]

    def test_comma_list_with_semicolons_still_splits(self):
        a = Paper(title="T", source="s", authors="Zhang, Wei; Li, Ming")
        assert a.authors == ["Zhang, Wei", "Li, Ming"]

    def test_author_list_preserved(self):
        a = Paper(title="T", source="s", authors=["Alice", "Bob"])
        assert a.authors == ["Alice", "Bob"]

    def test_none_author(self):
        assert Paper(title="T", source="s", authors=None).authors == []  # type: ignore[arg-type]

    def test_citation_string_coerced(self):
        a = Paper(title="T", source="s", citations="42")  # type: ignore[arg-type]
        assert a.citations == 42

    def test_negative_citations_clamped(self):
        assert Paper(title="T", source="s", citations=-5).citations == 0

    def test_bad_citation_becomes_zero(self):
        assert Paper(title="T", source="s", citations="many").citations == 0  # type: ignore[arg-type]

    def test_bool_citation_not_int(self):
        assert Paper(title="T", source="s", citations=True).citations == 0  # type: ignore[arg-type]


class TestSerialisation:
    def test_round_trip_preserves_lists(self):
        original = Paper(
            title="T",
            source="arxiv",
            paper_id="2406.13155",
            authors=["A", "B"],
            categories=["cs.LG", "cs.AI"],
            citations=17,
            extra={"k": "v"},
            published_date=date(2024, 6, 19),
        )
        restored = Paper.from_dict(original.to_dict())
        assert restored.authors == ["A", "B"]
        assert restored.categories == ["cs.LG", "cs.AI"]
        assert restored.extra == {"k": "v"}
        assert restored.published_date == "2024-06-19"
        assert restored.reference_count is None

    def test_reference_count_round_trip_and_coercion(self):
        with_refs = Paper(title="T", source="crossref", reference_count=49)
        wire = with_refs.to_dict()
        assert wire["extra"]["reference_count"] == 49
        restored = Paper.from_dict(wire)
        assert restored.reference_count == 49
        assert restored.clone().reference_count == 49
        assert restored.extra == {}

        zero_refs = Paper(title="T", source="crossref", reference_count=0)
        assert zero_refs.to_dict()["extra"]["reference_count"] == 0
        assert Paper.from_dict(zero_refs.to_dict()).reference_count == 0
        assert Paper(title="T", source="s", reference_count=True).reference_count is None  # type: ignore[arg-type]
        assert Paper(title="T", source="s", reference_count=-3).reference_count == 0

    def test_to_dict_keeps_extra_as_mapping(self):
        """Upstream stringified 'extra', which killed round-tripping."""
        payload = Paper(title="T", source="s", extra={"a": 1}).to_dict()
        assert payload["extra"] == {"a": 1}

    def test_from_dict_ignores_unknown_fields(self):
        restored = Paper.from_dict({"title": "T", "source": "s", "bogus": 1})
        assert restored.title == "T"


class TestArxivId:
    def test_from_paper_id(self):
        a = Paper(title="T", source="arxiv", paper_id="2406.13155v2")
        parsed = a.arxiv_id()
        assert parsed is not None and parsed.value == "2406.13155"

    def test_from_url_fallback(self):
        a = Paper(title="T", source="openalex", url="https://arxiv.org/abs/2406.13155")
        parsed = a.arxiv_id()
        assert parsed is not None and parsed.value == "2406.13155"

    def test_non_arxiv_returns_none(self):
        a = Paper(title="T", source="pubmed", paper_id="12345678")
        assert a.arxiv_id() is None


class TestDedupe:
    def test_first_wins(self):
        a = Paper(title="T", source="arxiv", doi="10.1/x", pdf_url="https://arxiv")
        b = Paper(title="T", source="crossref", doi="10.1/X", pdf_url="https://random")
        result = dedupe([a, b])
        assert len(result) == 1
        assert result[0].pdf_url == "https://arxiv"

    def test_distinct_kept(self):
        a = Paper(title="A", source="s", doi="10.1/a")
        b = Paper(title="B", source="s", doi="10.1/b")
        assert len(dedupe([a, b])) == 2

    def test_to_doi_mines_url(self):
        a = Paper(title="T", source="s", url="https://doi.org/10.1038/nature12373")
        assert to_doi(a) == "10.1038/nature12373"

    def test_merge_enrich_arxiv_and_published_without_shared_doi(self):
        """arXiv lacks DOI while ACM has one; dedupe collapses and enriches."""
        arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            pdf_url="https://arxiv.org/pdf/1706.03762v7.pdf",
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )
        acm = Paper(
            title="Attention is all you need.",
            source="acm",
            paper_id="10.5555/3295222.3295349",
            authors=["Vaswani, Ashish", "Shazeer, Noam"],
            doi="10.5555/3295222.3295349",
            venue="NeurIPS 2017",
            citations=95000,
            references=["W1", "W2"],
            biblio=BiblioMeta(pub_type="inproceedings", pages="6000-6010"),
        )
        merged = dedupe([arx, acm], merge_fuzzy=True)
        assert len(merged) == 1
        winner = merged[0]
        assert winner.source == "arxiv"
        assert winner.pdf_url == "https://arxiv.org/pdf/1706.03762v7.pdf"
        assert winner.doi == "10.5555/3295222.3295349"
        assert winner.venue == "NeurIPS 2017"
        assert winner.citations == 95000
        assert winner.references == ["W1", "W2"]
        assert winner.biblio.pub_type == "inproceedings"
        assert winner.biblio.pages == "6000-6010"
        assert winner.external_ids.arxiv_id == "1706.03762"
        assert winner.sources == ["arxiv", "acm"]
        # Caller's original Paper must not be mutated.
        assert arx.doi == ""
        assert arx.venue == ""

    def test_merge_replaces_arxiv_datacite_doi_with_publisher_doi(self):
        oa_preprint = Paper(
            title="Some Paper",
            source="openalex",
            paper_id="W1",
            authors=["Ada Lovelace"],
            doi="10.48550/arXiv.2406.13155",
            biblio=BiblioMeta(pub_type="preprint"),
        )
        cr = Paper(
            title="Some Paper",
            source="crossref",
            paper_id="10.1145/12345",
            authors=["Ada Lovelace"],
            doi="10.1145/12345",
            venue="SIGMOD 2024",
            biblio=BiblioMeta(pub_type="inproceedings"),
        )
        merged = dedupe([oa_preprint, cr], merge_fuzzy=True)
        assert len(merged) == 1
        assert merged[0].doi == "10.1145/12345"
        assert merged[0].venue == "SIGMOD 2024"
        assert merged[0].external_ids.arxiv_id == "2406.13155"

    def test_distinct_publisher_dois_do_not_collapse_on_title(self):
        conf = Paper(
            title="Fast Index Structures",
            source="acm",
            authors=["Wei Zhang"],
            doi="10.1145/111111",
            venue="SIGMOD 2023",
        )
        journal = Paper(
            title="Fast Index Structures",
            source="crossref",
            authors=["Wei Zhang"],
            doi="10.1109/222222",
            venue="IEEE TKDE",
        )
        merged = dedupe([conf, journal])
        assert len(merged) == 2

    def test_name_and_title_normalisation_helpers(self):
        assert normalize_title_key("LoRA: Low-Rank Adaptation.") == "lora low rank adaptation"
        assert author_surname("Zhang, Wei") == "zhang"
        assert author_surname("Wei Zhang") == "zhang"
        assert author_surname("Wei Zhang 0001") == "zhang"
        assert author_surname("John Smith Jr.") == "smith"
        assert author_surname("José García") == "garcia"
        assert first_author_surname(["", "Ada Lovelace"]) == "lovelace"

    def test_venue_auto_populated_but_skips_rejected_openreview(self):
        ok = Paper(title="T", source="crossref", biblio=BiblioMeta(container_title="CVPR 2024"))
        assert ok.venue == "CVPR 2024"
        rej = Paper(
            title="T",
            source="openreview",
            biblio=BiblioMeta(raw_venue="ICLR 2024 Withdrawn", venue_status="withdrawn"),
        )
        assert rej.venue == ""

    def test_doi_normalisation_merges_url_prefix_and_case(self):
        a = Paper(title="Paper One", source="openreview", doi="https://doi.org/10.1000/ABC")
        b = Paper(title="Paper Two", source="crossref", doi="doi:10.1000/abc.")
        c = Paper(
            title="Paper Three",
            source="openalex",
            doi="10.1000/abc",
            biblio=BiblioMeta(published_doi="https://dx.doi.org/10.1000/ABC"),
        )
        assert "doi:10.1000/abc" in a.identity_keys()
        assert "doi:10.1000/abc" in b.identity_keys()
        assert "doi:10.1000/abc" in c.identity_keys()
        assert a.doi == "https://doi.org/10.1000/ABC"

        merged = dedupe([a, b, c])
        assert len(merged) == 1
        assert merged[0].doi == "https://doi.org/10.1000/ABC"
        assert merged[0].sources == ["openreview", "crossref", "openalex"]
        # Input records must not be mutated.
        assert a.sources == []
        assert a.extra == {}

    def test_cluster_bridging_folds_earlier_clusters(self):
        arx = Paper(
            title="A Novel Attention Mechanism",
            source="arxiv",
            paper_id="2406.13155",
            authors=["Ada Lovelace"],
        )
        cr = Paper(
            title="Novel Attention Mechanisms",
            source="crossref",
            paper_id="10.1145/999999",
            authors=["Ada Lovelace"],
            doi="10.1145/999999",
            venue="ICML 2024",
        )
        oa = Paper(
            title="Completely Reworded Title",
            source="openalex",
            paper_id="W42",
            authors=["Ada Lovelace"],
            doi="10.1145/999999",
            citations=77,
            external_ids=ExternalIds(arxiv_id="2406.13155"),
        )
        merged = dedupe([arx, cr, oa])
        assert len(merged) == 1
        winner = merged[0]
        assert winner.source == "arxiv"
        assert winner.doi == "10.1145/999999"
        assert winner.venue == "ICML 2024"
        assert winner.citations == 77
        assert winner.sources == ["arxiv", "crossref", "openalex"]

    def test_ambiguous_title_does_not_absorb_no_doi_copy(self):
        conf = Paper(
            title="Fast Index Structures",
            source="acm",
            authors=["Wei Zhang"],
            doi="10.1145/111111",
            venue="SIGMOD 2023",
            citations=12,
        )
        journal = Paper(
            title="Fast Index Structures",
            source="crossref",
            authors=["Wei Zhang"],
            doi="10.1109/222222",
            venue="IEEE TKDE",
            citations=45,
        )
        copy = Paper(
            title="Fast Index Structures",
            source="europepmc",
            authors=["Wei Zhang"],
            citations=99,
        )
        merged = dedupe([conf, journal, copy], merge_fuzzy=True)
        assert len(merged) == 3
        assert [p.source for p in merged] == ["acm", "crossref", "europepmc"]
        assert not merged[0].sources
        assert not merged[1].sources
        assert merged[0].citations == 12
        assert merged[1].citations == 45

    def test_ambiguous_title_still_merges_matching_dois_separately(self):
        conf = Paper(
            title="Fast Index Structures",
            source="acm",
            authors=["Wei Zhang"],
            doi="10.1145/111111",
        )
        journal = Paper(
            title="Fast Index Structures",
            source="crossref",
            authors=["Wei Zhang"],
            doi="10.1109/222222",
        )
        oa_conf = Paper(
            title="Fast Index Structures",
            source="openalex",
            authors=["Wei Zhang"],
            doi="https://doi.org/10.1145/111111",
            citations=20,
        )
        s2_journal = Paper(
            title="Fast Index Structures",
            source="semanticscholar",
            authors=["Wei Zhang"],
            doi="10.1109/222222",
            citations=80,
        )
        copy = Paper(
            title="Fast Index Structures",
            source="europepmc",
            authors=["Wei Zhang"],
        )
        merged = dedupe([conf, journal, oa_conf, s2_journal, copy], merge_fuzzy=True)
        assert len(merged) == 3
        by_source = {p.source: p for p in merged}
        assert by_source["acm"].sources == ["acm", "openalex"]
        assert by_source["acm"].citations == 20
        assert by_source["crossref"].sources == ["crossref", "semanticscholar"]
        assert by_source["crossref"].citations == 80
        assert not by_source["europepmc"].sources

    def test_dedupe_emits_debug_logs_on_merge_and_conflict(self, caplog):
        a = Paper(title="Same Title", source="acm", authors=["Wei Zhang"], doi="10.1145/111111")
        b = Paper(title="Same Title", source="crossref", authors=["Wei Zhang"], doi="10.1109/222222")
        c = Paper(title="Same Title", source="openalex", authors=["Wei Zhang"], doi="10.1145/111111")
        with caplog.at_level(logging.DEBUG, logger="paperx.core.model"):
            dedupe([a, b, c], merge_fuzzy=True)
        messages = [rec.getMessage() for rec in caplog.records]
        assert any("publisher DOI conflict" in msg for msg in messages)
        assert any("merged openalex" in msg for msg in messages)

    def test_posted_content_doi_does_not_overwrite_arxiv_or_openalex_doi(self):
        arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            biblio=BiblioMeta(pub_type="preprint"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )
        oa = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            doi="10.48550/arxiv.1706.03762",
            venue="neural information processing systems",
            biblio=BiblioMeta(pub_type="inproceedings"),
            external_ids=ExternalIds(arxiv_id="1706.03762"),
        )
        cr_posted = Paper(
            title="Attention Is All You Need",
            source="crossref",
            paper_id="10.65215/ysbyhc05",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            doi="10.65215/ysbyhc05",
            biblio=BiblioMeta(crossref_type="posted-content", pub_type="preprint"),
        )

        merged_with_oa = dedupe([arx, oa, cr_posted], merge_fuzzy=True)
        assert len(merged_with_oa) == 1
        assert merged_with_oa[0].doi == "10.48550/arxiv.1706.03762"

        merged_without_oa = dedupe([arx, cr_posted], merge_fuzzy=True)
        assert len(merged_without_oa) == 1
        assert merged_without_oa[0].doi == ""

    def test_non_arxiv_preprint_still_fills_missing_doi_from_posted_content(self):
        epmc = Paper(
            title="A BioRxiv Study",
            source="europepmc",
            paper_id="PPR12345",
            authors=["Jane Doe"],
            biblio=BiblioMeta(pub_type="preprint"),
        )
        cr_biorxiv = Paper(
            title="A BioRxiv Study",
            source="crossref",
            paper_id="10.1101/2024.01.01.123456",
            authors=["Jane Doe"],
            doi="10.1101/2024.01.01.123456",
            biblio=BiblioMeta(crossref_type="posted-content", pub_type="preprint"),
        )
        merged = dedupe([epmc, cr_biorxiv], merge_fuzzy=True)
        assert len(merged) == 1
        assert merged[0].doi == "10.1101/2024.01.01.123456"

    def test_default_dedupe_uses_hard_ids_only_and_avoids_core_pmid_collision(self):
        # Same title + author without a shared hard ID stays separate by default.
        or_rec = Paper(
            title="Attention Is All You Need",
            source="openreview",
            paper_id="or1",
            authors=["Ashish Vaswani"],
        )
        core_rec = Paper(
            title="Attention Is All You Need",
            source="core",
            paper_id="12345678",
            authors=["Ashish Vaswani"],
        )
        assert len(dedupe([or_rec, core_rec])) == 2
        assert len(dedupe([or_rec, core_rec], merge_fuzzy=True)) == 1

        # PMID, PMCID and OpenAlex W-ID merge cleanly across sources.
        epmc_med = Paper(
            title="Bio Paper",
            source="europepmc",
            paper_id="PMID:12345678",
            external_ids=ExternalIds(pmcid="PMC9999999"),
        )
        epmc_pmc = Paper(
            title="Bio Paper",
            source="europepmc",
            paper_id="PMC9999999",
            external_ids=ExternalIds(pmid="12345678"),
            citations=25,
        )
        # Bare numeric CORE ID must NOT collide with PMID:12345678.
        core_numeric = Paper(
            title="Unrelated Core Paper",
            source="core",
            paper_id="12345678",
        )
        merged_bio = dedupe([epmc_med, epmc_pmc, core_numeric])
        assert len(merged_bio) == 2
        assert merged_bio[0].citations == 25

        # OpenAlex W-ID merges with external_ids.openalex_id.
        oa_a = Paper(title="Graph Study", source="openalex", paper_id="W2741809807")
        oa_b = Paper(
            title="Graph Study (Extended)",
            source="crossref",
            paper_id="10.1/x",
            external_ids=ExternalIds(openalex_id="W2741809807"),
            citations=88,
        )
        merged_oa = dedupe([oa_a, oa_b])
        assert len(merged_oa) == 1
        assert merged_oa[0].citations == 88

    def test_merge_upgrades_published_date_title_and_authors_from_formal_record(self):
        arx = Paper(
            title="Deep Residual Learning Draft",
            source="arxiv",
            paper_id="1512.03385v1",
            authors=["Kaiming He"],
            doi="10.1109/CVPR.2016.90",
            published_date=datetime(2015, 12, 10),
            pdf_url="https://arxiv.org/pdf/1512.03385v1.pdf",
            biblio=BiblioMeta(pub_type="preprint", published_date_str="2015-12-10"),
            external_ids=ExternalIds(arxiv_id="1512.03385"),
        )
        cr = Paper(
            title="Deep Residual Learning for Image Recognition",
            source="crossref",
            paper_id="10.1109/CVPR.2016.90",
            authors=["Kaiming He", "Xiangyu Zhang"],
            doi="10.1109/CVPR.2016.90",
            venue="CVPR 2016",
            published_date=datetime(2016, 6, 27),
            biblio=BiblioMeta(pub_type="inproceedings", published_date_str="2016-06"),
            structured_authors=[
                AuthorName(first_name="Kaiming", last_name="He"),
                AuthorName(first_name="Xiangyu", last_name="Zhang"),
            ],
        )
        merged = dedupe([arx, cr], merge_fuzzy=True)
        assert len(merged) == 1
        winner = merged[0]
        assert winner.source == "arxiv"
        assert winner.pdf_url == "https://arxiv.org/pdf/1512.03385v1.pdf"
        assert winner.title == "Deep Residual Learning for Image Recognition"
        assert winner.preprint.preprint_title == "Deep Residual Learning Draft"
        assert winner.published_date == datetime(2016, 6, 27)
        assert winner.biblio.published_date_str == "2016-06"
        assert winner.authors == ["Kaiming He", "Xiangyu Zhang"]
        assert winner.structured_authors[0] == AuthorName(first_name="Kaiming", last_name="He")

    def test_merge_fuzzy_requires_non_empty_first_author_surname(self):
        a = Paper(title="Same Specific Title Here", source="openreview", authors=[])
        b = Paper(title="Same Specific Title Here", source="core", authors=["Jane Doe"])
        c = Paper(title="Same Specific Title Here", source="europepmc", authors=[])
        assert len(dedupe([a, b, c], merge_fuzzy=True)) == 3
