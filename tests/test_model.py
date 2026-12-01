"""Paper model: identity, coercion, and lossless round-trip."""

from __future__ import annotations

import logging
from datetime import date

import pytest

from paperx.core.model import (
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
        assert a.key() == "doi:10.1/x"

    def test_doi_normalised_case(self):
        a = Paper(title="A", source="s", doi="10.1038/NATURE12373")
        b = Paper(title="B", source="s", doi="10.1038/nature12373")
        assert a.key() == b.key()

    def test_title_plus_first_author(self):
        a = Paper(title="Deep  Learning", source="x", authors=["Smith, J", "Doe, A"])
        b = Paper(title="deep learning", source="y", authors=["Smith, J"])
        assert a.key() == b.key(), "extra authors must not split the identity"

    def test_title_only(self):
        a = Paper(title="Solo Paper", source="x")
        assert a.key() == "title:solo paper|first:"

    def test_id_fallback(self):
        a = Paper(title="", source="zenodo", paper_id="ABC123")
        assert a.key() == "id:zenodo:abc123"

    def test_key_normalises_doi_url_and_prefix(self):
        url_doi = Paper(title="T", source="s", doi="https://doi.org/10.1000/ABC")
        prefixed_doi = Paper(title="T", source="s", doi="doi: 10.1000/ABC.")
        bare_doi = Paper(title="T", source="s", doi="10.1000/abc")
        assert url_doi.key() == "doi:10.1000/abc"
        assert prefixed_doi.key() == "doi:10.1000/abc"
        assert bare_doi.key() == "doi:10.1000/abc"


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
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint"},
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
            extra={"pub_type": "inproceedings", "pages": "6000-6010"},
        )
        merged = dedupe([arx, acm])
        assert len(merged) == 1
        winner = merged[0]
        assert winner.source == "arxiv"
        assert winner.pdf_url == "https://arxiv.org/pdf/1706.03762v7.pdf"
        assert winner.doi == "10.5555/3295222.3295349"
        assert winner.venue == "NeurIPS 2017"
        assert winner.citations == 95000
        assert winner.references == ["W1", "W2"]
        assert winner.extra["pub_type"] == "inproceedings"
        assert winner.extra["pages"] == "6000-6010"
        assert winner.extra["arxiv_id"] == "1706.03762"
        assert winner.extra["sources"] == ["arxiv", "acm"]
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
            extra={"pub_type": "preprint"},
        )
        cr = Paper(
            title="Some Paper",
            source="crossref",
            paper_id="10.1145/12345",
            authors=["Ada Lovelace"],
            doi="10.1145/12345",
            venue="SIGMOD 2024",
            extra={"pub_type": "inproceedings"},
        )
        merged = dedupe([oa_preprint, cr])
        assert len(merged) == 1
        assert merged[0].doi == "10.1145/12345"
        assert merged[0].venue == "SIGMOD 2024"
        assert merged[0].extra["arxiv_id"] == "2406.13155"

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
        ok = Paper(title="T", source="crossref", extra={"container_title": "CVPR 2024"})
        assert ok.venue == "CVPR 2024"
        rej = Paper(
            title="T",
            source="openreview",
            extra={"venue": "ICLR 2024 Withdrawn", "venue_status": "withdrawn"},
        )
        assert rej.venue == ""

    def test_doi_normalisation_merges_url_prefix_and_case(self):
        a = Paper(title="Paper One", source="openreview", doi="https://doi.org/10.1000/ABC")
        b = Paper(title="Paper Two", source="crossref", doi="doi:10.1000/abc.")
        c = Paper(
            title="Paper Three",
            source="openalex",
            doi="10.1000/abc",
            extra={"published_doi": "https://dx.doi.org/10.1000/ABC"},
        )
        assert "doi:10.1000/abc" in a.identity_keys()
        assert "doi:10.1000/abc" in b.identity_keys()
        assert "doi:10.1000/abc" in c.identity_keys()
        assert a.doi == "https://doi.org/10.1000/ABC"

        merged = dedupe([a, b, c])
        assert len(merged) == 1
        assert merged[0].doi == "https://doi.org/10.1000/ABC"
        assert merged[0].extra["sources"] == ["openreview", "crossref", "openalex"]
        # Input records must not be mutated.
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
            extra={"arxiv_id": "2406.13155"},
        )
        merged = dedupe([arx, cr, oa])
        assert len(merged) == 1
        winner = merged[0]
        assert winner.source == "arxiv"
        assert winner.doi == "10.1145/999999"
        assert winner.venue == "ICML 2024"
        assert winner.citations == 77
        assert winner.extra["sources"] == ["arxiv", "crossref", "openalex"]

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
        merged = dedupe([conf, journal, copy])
        assert len(merged) == 3
        assert [p.source for p in merged] == ["acm", "crossref", "europepmc"]
        assert "sources" not in merged[0].extra
        assert "sources" not in merged[1].extra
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
        merged = dedupe([conf, journal, oa_conf, s2_journal, copy])
        assert len(merged) == 3
        by_source = {p.source: p for p in merged}
        assert by_source["acm"].extra["sources"] == ["acm", "openalex"]
        assert by_source["acm"].citations == 20
        assert by_source["crossref"].extra["sources"] == ["crossref", "semanticscholar"]
        assert by_source["crossref"].citations == 80
        assert "sources" not in by_source["europepmc"].extra

    def test_dedupe_emits_debug_logs_on_merge_and_conflict(self, caplog):
        a = Paper(title="Same Title", source="acm", authors=["Wei Zhang"], doi="10.1145/111111")
        b = Paper(title="Same Title", source="crossref", authors=["Wei Zhang"], doi="10.1109/222222")
        c = Paper(title="Same Title", source="openalex", authors=["Wei Zhang"], doi="10.1145/111111")
        with caplog.at_level(logging.DEBUG, logger="paperx.core.model"):
            dedupe([a, b, c])
        messages = [rec.getMessage() for rec in caplog.records]
        assert any("publisher DOI conflict" in msg for msg in messages)
        assert any("merged openalex" in msg for msg in messages)

    def test_posted_content_doi_does_not_overwrite_arxiv_or_openalex_doi(self):
        arx = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762v7",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            extra={"arxiv_id": "1706.03762", "pub_type": "preprint"},
        )
        oa = Paper(
            title="Attention Is All You Need",
            source="openalex",
            paper_id="W2626778328",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            doi="10.48550/arxiv.1706.03762",
            venue="neural information processing systems",
            extra={"pub_type": "inproceedings", "arxiv_id": "1706.03762"},
        )
        cr_posted = Paper(
            title="Attention Is All You Need",
            source="crossref",
            paper_id="10.65215/ysbyhc05",
            authors=["Ashish Vaswani", "Noam Shazeer"],
            doi="10.65215/ysbyhc05",
            extra={"crossref_type": "posted-content", "pub_type": "preprint"},
        )

        merged_with_oa = dedupe([arx, oa, cr_posted])
        assert len(merged_with_oa) == 1
        assert merged_with_oa[0].doi == "10.48550/arxiv.1706.03762"

        merged_without_oa = dedupe([arx, cr_posted])
        assert len(merged_without_oa) == 1
        assert merged_without_oa[0].doi == ""

    def test_non_arxiv_preprint_still_fills_missing_doi_from_posted_content(self):
        epmc = Paper(
            title="A BioRxiv Study",
            source="europepmc",
            paper_id="PPR12345",
            authors=["Jane Doe"],
            extra={"pub_type": "preprint"},
        )
        cr_biorxiv = Paper(
            title="A BioRxiv Study",
            source="crossref",
            paper_id="10.1101/2024.01.01.123456",
            authors=["Jane Doe"],
            doi="10.1101/2024.01.01.123456",
            extra={"crossref_type": "posted-content", "pub_type": "preprint"},
        )
        merged = dedupe([epmc, cr_biorxiv])
        assert len(merged) == 1
        assert merged[0].doi == "10.1101/2024.01.01.123456"

    def test_reordered_authors_merge_on_same_title(self):
        openreview = Paper(
            title="Neighborhood Attention Transformer",
            source="openreview",
            paper_id="or123",
            authors=["Ali Hassani", "Steven Walton", "Humphrey Shi"],
            venue="CVPR 2023",
        )
        core = Paper(
            title="Neighborhood Attention Transformer",
            source="core",
            paper_id="core456",
            authors=["Humphrey Shi", "Ali Hassani"],
            citations=42,
        )
        merged = dedupe([openreview, core])
        assert len(merged) == 1
        assert merged[0].source == "openreview"
        assert merged[0].citations == 42
        assert merged[0].extra["sources"] == ["openreview", "core"]

    def test_specific_title_merges_when_one_side_lacks_authors_in_either_order(self):
        or_rec = Paper(
            title="A Transformer with Stack Attention",
            source="openreview",
            paper_id="or1",
            authors=["Jane Doe", "John Smith"],
            venue="ICLR 2024",
        )
        core_no_authors = Paper(
            title="A Transformer with Stack Attention",
            source="core",
            paper_id="core1",
            authors=[],
            citations=15,
        )
        merged_or_first = dedupe([or_rec, core_no_authors])
        assert len(merged_or_first) == 1
        assert merged_or_first[0].authors == ["Jane Doe", "John Smith"]
        assert merged_or_first[0].citations == 15

        merged_core_first = dedupe([core_no_authors, or_rec])
        assert len(merged_core_first) == 1
        assert merged_core_first[0].authors == ["Jane Doe", "John Smith"]
        assert merged_core_first[0].venue == "ICLR 2024"

    def test_short_generic_title_with_missing_authors_does_not_merge(self):
        a = Paper(title="Introduction", source="openreview", authors=["Alice Wang"])
        b = Paper(title="Introduction", source="core", authors=[])
        assert len(dedupe([a, b])) == 2

    def test_disjoint_authors_same_title_stay_separate_and_block_authorless_copy(self):
        a = Paper(title="Robust Optimization Methods", source="openreview", authors=["Alice Wang"])
        b = Paper(title="Robust Optimization Methods", source="core", authors=["Bob Miller"])
        c = Paper(title="Robust Optimization Methods", source="europepmc", authors=[])
        merged = dedupe([a, b, c])
        assert len(merged) == 3

        # Even if authorless came first, once two disjoint-authored papers appear,
        # the third disjoint one stays separate (and after ambiguity no further authorless merges).
        merged_rev = dedupe([c, a, b])
        assert len(merged_rev) == 2
        assert {p.source for p in merged_rev} == {"europepmc", "core"}

    def test_single_shared_non_first_surname_across_years_or_venues_does_not_merge(self):
        miccai = Paper(
            title="Self-Supervised Medical Image Registration",
            source="openreview",
            paper_id="or-2018",
            authors=["Alice Chen", "Ming Li", "Wei Zhang"],
            venue="MICCAI 2018",
            published_date=date(2018, 9, 1),
        )
        tmi = Paper(
            title="Self-Supervised Medical Image Registration",
            source="core",
            paper_id="core-2024",
            authors=["Bob Wang", "Ming Li", "Hong Liu"],
            venue="IEEE TMI 2024",
            published_date=date(2024, 3, 15),
        )
        authorless = Paper(
            title="Self-Supervised Medical Image Registration",
            source="europepmc",
            paper_id="epmc-1",
            authors=[],
        )
        assert len(dedupe([miccai, tmi, authorless])) == 3

        # Even without years and with only 2 authors each, 1 shared non-first
        # surname is insufficient to merge two papers with distinct first authors.
        two_a = Paper(
            title="Self-Supervised Medical Image Registration",
            source="openreview",
            authors=["Alice Chen", "Ming Li"],
        )
        two_b = Paper(
            title="Self-Supervised Medical Image Registration",
            source="core",
            authors=["Bob Wang", "Ming Li"],
        )
        assert len(dedupe([two_a, two_b])) == 2

    def test_short_generic_title_sharing_surname_does_not_merge(self):
        a = Paper(
            title="Deep Learning",
            source="openreview",
            authors=["Alice Chen", "Ming Li"],
        )
        b = Paper(
            title="Deep Learning",
            source="core",
            authors=["Bob Wang", "Ming Li"],
        )
        c = Paper(
            title="Deep Learning",
            source="zenodo",
            authors=["Ming Li", "Alice Chen"],
        )
        assert len(dedupe([a, b])) == 2
        assert len(dedupe([a, c])) == 2

    def test_reordered_authors_respect_year_proximity(self):
        preprint_2022 = Paper(
            title="Neighborhood Attention Transformer",
            source="openreview",
            paper_id="or-22",
            authors=["Ali Hassani", "Steven Walton", "Humphrey Shi"],
            published_date=date(2022, 4, 1),
        )
        journal_2023 = Paper(
            title="Neighborhood Attention Transformer",
            source="core",
            paper_id="core-23",
            authors=["Humphrey Shi", "Ali Hassani"],
            published_date=date(2023, 6, 1),
        )
        unrelated_2026 = Paper(
            title="Neighborhood Attention Transformer",
            source="core",
            paper_id="core-26",
            authors=["Humphrey Shi", "Ali Hassani"],
            published_date=date(2026, 1, 1),
        )
        assert len(dedupe([preprint_2022, journal_2023])) == 1
        assert len(dedupe([preprint_2022, unrelated_2026])) == 2

    def test_authorless_fallback_respects_year_proximity(self):
        old = Paper(
            title="A Transformer with Stack Attention",
            source="openreview",
            authors=["Jane Doe", "John Smith"],
            venue="ICLR 2018",
        )
        later_authorless = Paper(
            title="A Transformer with Stack Attention",
            source="core",
            authors=[],
            published_date=date(2024, 5, 1),
        )
        assert len(dedupe([old, later_authorless])) == 2
