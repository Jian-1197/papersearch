"""Paper model: identity, coercion, and lossless round-trip."""

from __future__ import annotations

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
