"""Identifier normalisation: the contract every layer depends on."""

from __future__ import annotations

import pytest

from paperx.core.ids import (
    ARXIV,
    DOI,
    OPENALEX,
    OPENREVIEW,
    PMCID,
    PMID,
    UNKNOWN,
    canonicalize_arxiv_alias,
    extract_doi,
    is_arxiv_doi,
    parse_arxiv_doi,
    parse_id,
)


class TestArxiv:
    @pytest.mark.parametrize(
        "raw,value,version",
        [
            ("2406.13155", "2406.13155", None),
            ("2406.13155v3", "2406.13155", "v3"),
            ("  2406.13155V7  ", "2406.13155", "v7"),
            ("arxiv:2406.13155", "2406.13155", None),
            ("arXiv:2406.13155v2", "2406.13155", "v2"),
            ("https://arxiv.org/abs/2406.13155", "2406.13155", None),
            ("https://arxiv.org/pdf/2406.13155v3.pdf", "2406.13155", "v3"),
            ("arxiv.org/html/2406.13155", "2406.13155", None),
            ("hep-th/9901001", "hep-th/9901001", None),
            ("hep-th/9901001v2", "hep-th/9901001", "v2"),
            ("cs.AI/0601001", "cs.AI/0601001", None),
        ],
    )
    def test_valid(self, raw, value, version):
        parsed = parse_id(raw)
        assert parsed.kind == ARXIV
        assert parsed.value == value
        assert parsed.version == version

    def test_version_separated_from_value(self):
        """A versioned and a bare request must resolve to one record."""
        versioned = parse_id("2406.13155v3")
        bare = parse_id("2406.13155")
        assert versioned.value == bare.value
        assert versioned.versioned == "2406.13155v3"
        assert bare.versioned == "2406.13155"
        assert versioned.filesystem_stem == bare.filesystem_stem

    def test_legacy_slash_flattened_for_filesystem(self):
        parsed = parse_id("hep-th/9901001")
        assert parsed.value == "hep-th/9901001"
        assert parsed.filesystem_stem == "hep-th__9901001"
        assert "/" not in parsed.filesystem_stem

    def test_url_with_query_stripped(self):
        parsed = parse_id("https://arxiv.org/abs/2406.13155?context=cs")
        assert parsed.kind == ARXIV
        assert parsed.value == "2406.13155"


class TestDoi:
    @pytest.mark.parametrize(
        "raw,value",
        [
            ("10.1038/nature12373", "10.1038/nature12373"),
            ("doi:10.1145/3708319", "10.1145/3708319"),
            ("DOI: 10.1145/3708319", "10.1145/3708319"),
            ("https://doi.org/10.1038/nature12373", "10.1038/nature12373"),
            ("http://dx.doi.org/10.1038/nature12373", "10.1038/nature12373"),
            ("10.1145/3708319.", "10.1145/3708319"),
        ],
    )
    def test_valid(self, raw, value):
        parsed = parse_id(raw)
        assert parsed.kind == DOI
        assert parsed.value == value

    def test_trailing_punctuation_stripped(self):
        assert parse_id("see 10.1038/nature12373.").value == "10.1038/nature12373"
        assert parse_id("(10.1038/nature12373)").value == "10.1038/nature12373"

    def test_extract_doi_from_prose(self):
        text = "As shown previously (doi 10.1145/3708319), the method..."
        assert extract_doi(text) == "10.1145/3708319"
        assert extract_doi("no doi here") == ""


class TestPubmed:
    def test_prefixed_pmid(self):
        assert parse_id("pmid:12345678").kind == PMID
        assert parse_id("pmid:12345678").value == "12345678"

    def test_bare_integer_is_pmid(self):
        assert parse_id("12345678").kind == PMID

    def test_pmcid_beats_bare(self):
        assert parse_id("PMC7654321").kind == PMCID
        assert parse_id("PMC7654321").value == "PMC7654321"

    def test_pmc_url(self):
        parsed = parse_id("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC7654321/")
        assert parsed.kind == PMCID


class TestOpenAlex:
    @pytest.mark.parametrize(
        "raw",
        [
            "W2741809807",
            "openalex:W2741809807",
            "https://openalex.org/W2741809807",
            "https://api.openalex.org/works/W2741809807",
        ],
    )
    def test_variants(self, raw):
        parsed = parse_id(raw)
        assert parsed.kind == OPENALEX
        assert parsed.value == "W2741809807"


class TestOpenReview:
    @pytest.mark.parametrize(
        "raw",
        [
            "openreview:abcDEF123",
            "OPENREVIEW:abcDEF123",
            "https://openreview.net/forum?id=abcDEF123",
            "https://openreview.net/pdf?id=abcDEF123",
            "https://openreview.net/forum?foo=1&id=abcDEF123#top",
        ],
    )
    def test_variants(self, raw):
        parsed = parse_id(raw)
        assert parsed.kind == OPENREVIEW
        assert parsed.value == "abcDEF123"


class TestArxivDataCiteDoi:
    def test_recognises_arxiv_datacite_doi(self):
        parsed = parse_arxiv_doi("10.48550/arXiv.1706.03762")
        assert parsed is not None
        assert parsed.kind == ARXIV
        assert parsed.value == "1706.03762"
        assert is_arxiv_doi("https://doi.org/10.48550/arXiv.2406.13155")

    def test_rejects_publisher_doi(self):
        assert parse_arxiv_doi("10.1145/3708319") is None
        assert not is_arxiv_doi("10.1038/nature12373")

    def test_canonicalize_arxiv_alias_preserves_parse_id_and_normalizes_aliases(self):
        # parse_id keeps DataCite DOIs typed as DOI
        raw = parse_id("10.48550/arXiv.1706.03762")
        assert raw.kind == DOI

        for variant, expected_value in (
            ("10.48550/arXiv.1706.03762", "1706.03762"),
            ("10.48550/arxiv.1706.03762", "1706.03762"),
            ("https://doi.org/10.48550/arXiv.1706.03762", "1706.03762"),
            ("10.48550/arXiv.hep-th/9901001", "hep-th/9901001"),
        ):
            canonical = canonicalize_arxiv_alias(parse_id(variant))
            assert canonical.kind == ARXIV
            assert canonical.value == expected_value

        publisher = parse_id("10.1038/nature12373")
        assert canonicalize_arxiv_alias(publisher) is publisher


class TestUnknown:
    def test_free_text_falls_through(self):
        parsed = parse_id("graph neural networks")
        assert parsed.kind == UNKNOWN
        assert parsed.value == "graph neural networks"
        assert not parsed.is_known

    def test_empty_raises_nothing_but_is_unknown(self):
        assert parse_id("   ").kind == UNKNOWN

    def test_non_string_rejected(self):
        with pytest.raises(TypeError):
            parse_id(12345)  # type: ignore[arg-type]


def test_ncbi_landing_links_roundtrip():
    assert parse_id("https://pubmed.ncbi.nlm.nih.gov/26017442/?ref=abc").cache_identity == parse_id("26017442").cache_identity
    assert parse_id("https://pmc.ncbi.nlm.nih.gov/articles/PMC123456/").cache_identity == parse_id("PMC123456").cache_identity
    assert not parse_id("https://pmc.ncbi.nlm.nih.gov/articles/PMC123456invalid").is_known
