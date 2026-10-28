"""Paper model: identity, coercion, and lossless round-trip."""

from __future__ import annotations

from datetime import date

import pytest

from paperx.core.model import Paper, dedupe, to_doi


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
