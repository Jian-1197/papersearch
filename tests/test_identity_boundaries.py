"""Conflicts and recovery at provider, aggregation and persistence boundaries."""

import json
from itertools import permutations
from types import SimpleNamespace

import pytest

from paperx.cli.search_batch import run_batch
from paperx.cli.watch import Watch
from paperx.core.ids import extract_doi, mentioned_dois, parse_id
from paperx.core.model import ExternalIds, Paper, dedupe
from paperx.core.store import META, PDF, Store, StoreError
from paperx.resolve import resolve_many
from paperx.resolve.cache import load_meta_cache, save_meta_cache
from paperx.resolve.models import ResolutionRecord
from paperx.sources import EuropePMCSearcher, SearchResult


def article(doi, **fields):
    return Paper(title="Same title", authors=["Jane Smith"], source="crossref", doi=doi, **fields)


@pytest.mark.parametrize(
    "a,b",
    [
        ("10.1234/a", "10.1234/b"),
        ("10.1101/2024.05.01.123456", "10.1101/2024.05.02.123457"),
    ],
)
def test_distinct_dois_do_not_merge_through_secondary_keys(a, b):
    left = article(a, external_ids=ExternalIds(openalex_id="W12345"))
    right = article(b, external_ids=ExternalIds(openalex_id="W12345"))
    followup = article(b, citations=92)
    for order in permutations((left, right, followup)):
        for fuzzy in (False, True):
            assert {p.doi: p.citations for p in dedupe(order, merge_fuzzy=fuzzy)} == {a: 0, b: 92}
    watch = Watch("q")
    assert [watch.observe(x, "now") for x in [left, right, followup, left]] == [True, True, False, False]


def test_fuzzy_preprint_match_does_not_drop_publication():
    preprint = article("10.1101/2024.05.01.123456")
    published = article("10.1234/b")
    assert len(dedupe([preprint, published], merge_fuzzy=True)) == 1


def test_private_provider_ids_do_not_become_public_identifiers():
    note = Paper(title="An OpenReview record", source="openreview", paper_id="W12345")
    work = Paper(title="Unrelated OpenAlex record", source="openalex", paper_id="W12345")
    assert len(dedupe([note, work])) == 2


def test_cross_check_cannot_import_unrelated_metadata_or_change_pdf_lookup(tmp_path):
    doi = "10.1234/a"
    primary = article(doi)
    other = Paper(
        title="An unrelated study",
        authors=["Bob Jones"],
        source="openalex",
        abstract="Wrong abstract",
        doi="10.1234/b",
        external_ids=ExternalIds(arxiv_id="2401.12345"),
    )
    factory = {
        "crossref": SimpleNamespace(get_paper_by_doi=lambda key: primary),
        "openalex": SimpleNamespace(get_paper_by_id=lambda key: other),
    }
    for _ in range(2):
        (row,) = resolve_many([doi], store=Store(tmp_path), source_factory=factory.__getitem__)
        assert row.pdf_lookup_id == doi
        assert "abstractNote" not in row.zotero and "arxiv_id" not in row.identifiers
        assert not row.identifiers["magic_wand_id"]
        assert row.verification["checks"]["cross_check_status"] != "verified"


def test_unavailable_crosscheck_is_retried(tmp_path):
    doi = "10.1234/test"
    calls = []

    def get_oa(key):
        calls.append(key)
        if len(calls) == 1:
            raise TimeoutError("temporary timeout")
        return article(doi)

    factory = {
        "crossref": SimpleNamespace(get_paper_by_doi=lambda key: article(doi)),
        "openalex": SimpleNamespace(get_paper_by_id=get_oa),
    }
    rows = resolve_many([doi, doi, doi], store=Store(tmp_path), source_factory=factory.__getitem__)
    assert [r.cached for r in rows] == [False, False, True]
    assert rows[1].verification["checks"]["cross_check_status"] == "verified"


@pytest.mark.parametrize("raw", ["12345", "PMID:12345", "PMC12345"])
def test_europepmc_rejects_wrong_record_for_exact_identifier(raw, monkeypatch):
    source = EuropePMCSearcher(session=SimpleNamespace())

    def lookup(q, **kwargs):
        return [Paper(title="Different work", source="europepmc", paper_id="PMID:99999")]

    monkeypatch.setattr(source, "search", lookup)
    with pytest.raises(ValueError):
        source.get_paper_by_id(raw)


def test_balanced_parentheses_are_part_of_doi():
    doi = "10.1234/foo(2024)"
    assert parse_id(doi).value == doi
    assert mentioned_dois(f"See ({doi}), then {doi}.") == (doi,)
    assert extract_doi(f"({doi}).") == doi


@pytest.mark.parametrize(
    "a,b",
    [
        ("pmid:12345", "core:12345"),
        ("zenodo:12345", "openreview:12345"),
        ("10.1234/a/b", "10.1234/a__b"),
        ("openreview:AbCd1234", "openreview:abcd1234"),
    ],
)
def test_independent_cache_bindings_are_not_overwritten(tmp_path, a, b):
    store = Store(tmp_path)
    ids = [parse_id(a), parse_id(b)]
    for item in ids:
        store.bind(item, META, store.put_bytes(str(item).encode(), kind=META))
    for item in ids:
        assert store.lookup(item, META).read_bytes() == str(item).encode()


def test_meta_payload_for_wrong_identifier_is_a_cache_miss(tmp_path):
    store = Store(tmp_path)
    a, b = parse_id("10.1234/a"), parse_id("10.1234/b")
    save_meta_cache(store, a, ResolutionRecord(paper=article(a.value)))
    store.bind(b, META, store.lookup(a, META))
    assert load_meta_cache(store, b, prefer_published=True) is None


def test_damaged_index_does_not_authorize_gc(tmp_path):
    store = Store(tmp_path)
    item = parse_id("2401.01010")
    obj = store.put_bytes(b"important", kind=PDF)
    store.bind(item, PDF, obj)
    (index,) = (tmp_path / "index" / PDF).glob("*.json")
    index.write_text("{", encoding="utf8")
    with pytest.raises(StoreError):
        store.gc(dry_run=False)
    assert obj.path.is_file()


def test_gc_leaves_non_store_files_untouched(tmp_path):
    store = Store(tmp_path)
    custom = tmp_path / "objects" / "ab" / "notes.txt"
    custom.parent.mkdir()
    custom.write_text("leave me alone", encoding="utf8")
    assert store.gc(dry_run=False)["removed"] == 0
    assert custom.is_file()


def test_retry_does_not_use_broken_checkpoint_or_stale_timeout(tmp_path):
    src, dst = tmp_path / "query.json", tmp_path / "out.json"
    src.write_text('["q"]', encoding="utf8")

    def query(*args, **kwargs):
        return SearchResult(papers=[article("10.1234/a")])

    original = run_batch(src, dst, timeout=2, search_fn=query)
    resumed = run_batch(src, dst, timeout=5, search_fn=query)
    assert resumed["queries"][0]["options"]["timeout"] == 5
    assert resumed["queries"][0]["status"] == "cached"
    original["queries"][0]["papers"] = []
    dst.write_text(json.dumps(original), encoding="utf8")
    assert run_batch(src, dst, search_fn=query)["queries"][0]["status"] == "ok"


def test_earliest_published_record_supplies_primary_fields():
    doi = "10.1234/42"
    pre = Paper(title="Draft", source="arxiv", paper_id="2401.12345", doi=doi)
    article1 = Paper(title="Official title", source="openalex", doi=doi, authors=["Ada Cole"])
    article2 = Paper(title="Later spelling", source="crossref", doi=doi, authors=["A. Cole"], citations=99)
    (merged,) = dedupe([pre, article1, article2])
    assert merged.title == article1.title
    assert merged.authors == article1.authors
    assert merged.source == "arxiv" and merged.citations == 99


def test_crossref_wrong_doi_does_not_replace_requested_work(tmp_path):
    providers = {
        "crossref": SimpleNamespace(get_paper_by_doi=lambda key: article("10.1234/wrong")),
        "openalex": SimpleNamespace(get_paper_by_id=lambda key: article("10.1234/correct")),
    }
    (row,) = resolve_many(["10.1234/correct"], store=Store(tmp_path), source_factory=providers.__getitem__)
    assert row.doi == "10.1234/correct"


def test_fetching_one_record_does_not_mutate_reusable_source_objects(tmp_path):
    def make_arxiv(ident):
        return Paper(title="Testing record identity", authors=["Alice Smith"], source="arxiv", paper_id=ident)

    shared = Paper(
        title="Testing record identity",
        authors=["Alice Smith"],
        source="openalex",
        doi="10.1234/a",
        venue="Journal",
    )
    providers = {
        "arxiv": SimpleNamespace(get_paper_by_id=make_arxiv),
        "openalex": SimpleNamespace(get_paper_by_id=lambda key: shared, search=lambda *a, **kw: []),
        "crossref": SimpleNamespace(get_paper_by_doi=lambda key: None, search=lambda *a, **kw: []),
        "openreview": SimpleNamespace(search=lambda *a, **kw: []),
    }
    (row,) = resolve_many(["2401.12345"], store=Store(tmp_path), source_factory=providers.__getitem__)
    assert row.identifiers.get("arxiv_id") == "2401.12345"
    assert shared.external_ids.arxiv_id == ""


def test_truncated_cache_object_is_a_miss_and_can_be_repaired(tmp_path):
    store = Store(tmp_path)
    paper = parse_id("1706.03762")
    obj = store.put_bytes(b"full data", kind=PDF)
    store.bind(paper, PDF, obj)
    obj.path.write_bytes(b"full")
    assert store.lookup(paper, PDF) is None
    restored = store.put_bytes(b"full data", kind=PDF)
    assert restored.read_bytes() == b"full data"


def test_case_and_prefix_variants_share_doi_cache(tmp_path):
    store = Store(tmp_path)
    obj = store.put_bytes(b"payload", kind=PDF)
    store.bind(parse_id("10.1234/Code:AbC"), PDF, obj)
    assert store.lookup(parse_id("https://doi.org/10.1234/code:abc"), PDF) == obj


def test_genuine_preprint_and_publisher_doi_pair_keeps_both_identifiers():
    pre = article("10.1101/2024.05.01.123456")
    pub = article("10.1234/b")
    (winner,) = dedupe([pre, pub], merge_fuzzy=True)
    assert winner.doi == pub.doi
    assert winner.preprint.preprint_doi == pre.doi
    assert "doi:" + pre.doi in winner.identity_keys(include_title=False)


@pytest.mark.parametrize("source", ["zenodo", "core"])
def test_numeric_external_id_keeps_repository_namespace(source):
    ids = ExternalIds(**{source + "_id": "12345"})
    own = Paper(title="Repository item", source=source, paper_id=source + ":12345")
    linked = Paper(title="Linked item", source="other", external_ids=ids)
    pubmed = Paper(title="Other article", source="europepmc", paper_id="PMID:12345")
    assert [p.title for p in dedupe([own, linked, pubmed])] == ["Repository item", "Other article"]
