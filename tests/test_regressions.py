"""Cross-layer regression cases. All provider data is synthetic and all state is temporary."""

import json
from types import SimpleNamespace

import pytest

from paperx.cli.search_batch import run_batch
from paperx.cli.watch import WatchStore
from paperx.core.ids import parse_id
from paperx.core.model import Paper, dedupe
from paperx.core.store import HTML, LATEX, PDF, Store
from paperx.resolve import resolve_many
from paperx.sources import (
    ArxivSearcher,
    CORESearcher,
    EuropePMCSearcher,
    OpenAlexSearcher,
    SearchResult,
    search_all_sync,
)

CITED = "10.1234/older-work"


@pytest.fixture(autouse=True)
def isolate_state(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERX_HOME", str(tmp_path / "home"))


def arxiv_entry(**fields):
    return ArxivSearcher._paper_from_entry(
        dict(
            id="https://arxiv.org/abs/2409.05762v2",
            title="A follow-up study of model stability",
            authors=[{"name": "Alice Chen"}],
            summary=f"Our method extends the earlier work of Doe, DOI {CITED}.",
            published="2024-09-09T00:00:00Z",
            updated="2025-04-12T00:00:00Z",
            **fields,
        )
    )


@pytest.mark.parametrize("provider", ["arxiv", "core", "europepmc", "openalex"])
def test_abstract_reference_is_not_a_work_identifier(provider):
    data = {"id": "12345", "title": "A follow-up study"}
    abstract = f"We compare against the earlier paper DOI {CITED}."
    if provider == "arxiv":
        paper = arxiv_entry()
    elif provider == "core":
        paper = CORESearcher()._parse_item(dict(data, abstract=abstract))
    elif provider == "europepmc":
        paper = EuropePMCSearcher()._parse_item(dict(data, source="MED", abstractText=abstract))
    else:
        index = {word: [i] for i, word in enumerate(abstract.split())}
        paper = OpenAlexSearcher()._parse_work(dict(data, id="W12345", abstract_inverted_index=index))
    assert paper is not None
    assert not paper.doi and not paper.biblio.published_doi
    assert paper.to_dict()["extra"]["abstract_dois"] == [CITED]
    assert Paper.from_dict(paper.to_dict()).identity_keys() == paper.identity_keys()
    other = Paper(title="An earlier paper", source="crossref", doi=CITED)
    assert len(dedupe([paper, other])) == 2, (paper.source, paper.doi, paper.identity_keys())


def test_explicit_arxiv_doi_remains_usable():
    direct = arxiv_entry(arxiv_doi="10.1234/actual-work")
    assert direct.doi == "10.1234/actual-work"
    other = Paper(title=direct.title, source="crossref", doi=direct.doi)
    assert len(dedupe([direct, other])) == 1


@pytest.mark.parametrize("declared", [False, True])
def test_resolve_cannot_upgrade_to_an_unrelated_paper(tmp_path, declared):
    def older_paper(doi):
        if doi.removeprefix("doi:") == CITED:
            return Paper(
                title="An unrelated old experiment",
                source="crossref",
                doi=CITED,
                authors=["John Doe"],
                venue="Example Journal",
                published_date="2013-02-15",
            )
        return None

    def empty(*args, **kwargs):
        return []

    sources = {
        "arxiv": SimpleNamespace(get_paper_by_id=lambda _: arxiv_entry(arxiv_doi=CITED if declared else "")),
        "openalex": SimpleNamespace(get_paper_by_id=older_paper, search=empty),
        "crossref": SimpleNamespace(get_paper_by_doi=older_paper, search=empty),
        "openreview": SimpleNamespace(search=empty),
    }
    (result,) = resolve_many(
        ["2409.05762v2"], store=Store(tmp_path / "store"), source_factory=sources.__getitem__
    )
    assert not result.error
    assert result.pdf_lookup_id == "2409.05762v2"
    assert result.identifiers.get("published_doi") != CITED, result.resolution_note
    assert result.identifiers.get("magic_wand_id") != CITED
    if declared:
        assert not result.identifiers.get("magic_wand_id")
        assert "PUBLICATION_IDENTITY_CONFLICT" in {w["code"] for w in result.verification["warnings"]}


@pytest.mark.parametrize("kind", [PDF, HTML, LATEX])
def test_versioned_lookup_does_not_serve_wrong_revision(tmp_path, kind):
    store = Store(tmp_path)
    v1 = parse_id("1706.03762v1")
    v7 = parse_id("1706.03762v7")
    obj = store.put_bytes(b"v1 fixture", kind=kind)
    store.bind(v1, kind, obj)
    assert store.lookup(v1, kind).digest == obj.digest
    assert store.lookup(v7, kind) is None, "explicit v7 incorrectly hits the v1 object"


def test_interrupt_during_resume_keeps_later_completed_rows(tmp_path):
    src = tmp_path / "input.json"
    dst = tmp_path / "output.json"
    src.write_text(json.dumps(["first", "second"]), encoding="utf-8")

    def first_run(q, *args, **kwargs):
        if q == "first":
            raise TimeoutError("temporary upstream failure")
        return SearchResult(query=q, papers=[Paper(title="Saved", source="crossref", doi="10.1234/b")])

    def interrupt(q, *args, **kwargs):
        assert q == "first"
        raise KeyboardInterrupt

    before = run_batch(src, dst, search_fn=first_run)
    assert [row["status"] for row in before["queries"]] == ["error", "ok"]
    with pytest.raises(KeyboardInterrupt):
        run_batch(src, dst, search_fn=interrupt)
    after = json.loads(dst.read_text(encoding="utf-8"))
    assert after["queries"][1]["papers"] == before["queries"][1]["papers"]
    assert after["queries"][1]["status"] in {"ok", "cached"}


def test_watch_does_not_hide_different_work_with_common_title_and_surname(tmp_path, monkeypatch):
    papers = [
        Paper(
            title="Editorial",
            authors=["Alice Smith"],
            doi="10.1234/abc",
            source="crossref",
            venue="Journal A",
            published_date="2021",
        ),
        Paper(
            title="Editorial",
            authors=["Bob Smith"],
            doi="10.5678/xyz",
            source="crossref",
            venue="Journal B",
            published_date="2025",
        ),
    ]
    assert len(dedupe(papers, merge_fuzzy=True)) == 2
    rounds = iter([[papers[0]], [papers[1]], [papers[1]]])
    monkeypatch.setattr("paperx.sources.search_all_sync", lambda *a, **k: SearchResult(papers=next(rounds)))
    watches = WatchStore(tmp_path / "watch.json")
    watches.add("editorial")
    assert [watches.check("editorial")[0]["new"] for _ in range(3)] == [1, 1, 0]


def test_search_executor_runs_in_current_python():
    source = SimpleNamespace(
        name="offline",
        search=lambda *a, **k: [Paper(title="Sample", source="offline", paper_id="s")],
    )
    result = search_all_sync("sample", [source], timeout=2)
    assert result.ok and len(result) == 1, result.errors


def test_fetch_failure_note_mentions_the_cause_returned_in_errors():
    from paperx.fetch.fallback import ResolverIssue
    from paperx.fetch.pdf import Attempt, FetchReport

    issue = ResolverIssue("europepmc", "timeout", "resolver timeout")
    attempt = Attempt(
        "https://example.org/paper", "core", False, "HTTP 403", error_kind="http_4xx", status=403
    )
    report = FetchReport(issues=[issue], attempts=[attempt], notes=[issue.format()])
    assert report.error_kind == "timeout"
    assert report.error_status is None
    assert "403" in report.reason
    assert "timeout" in report.reason.lower(), report.reason


def test_arxiv_rejects_html_returned_as_success(monkeypatch):
    import requests

    source = ArxivSearcher()
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "text/html"
    response._content = b"<html><body>Service temporarily unavailable</body></html>"
    monkeypatch.setattr(source, "_get", lambda *a, **k: response)
    monkeypatch.setattr(source, "_sleep_with_budget", lambda *a: True)
    with pytest.raises((requests.RequestException, ValueError, RuntimeError)):
        source.search("quantum", limit=1)


def test_arxiv_real_empty_atom_feed_is_allowed(monkeypatch):
    import requests

    source = ArxivSearcher()
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/atom+xml"
    response._content = b"""<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
      <id>https://arxiv.org/api/sample</id>
      <title>arXiv Query</title>
      <updated>2026-01-01T00:00:00Z</updated>
      <opensearch:totalResults>0</opensearch:totalResults>
    </feed>"""
    monkeypatch.setattr(source, "_get", lambda *a, **k: response)
    monkeypatch.setattr(source, "_sleep_with_budget", lambda *a: True)
    assert source.search("quantum", limit=1) == []


def test_declaration_can_still_upgrade_a_matching_work(tmp_path):
    pre = arxiv_entry(arxiv_doi="10.1234/correct")
    pub = Paper(
        title=pre.title,
        authors=pre.authors,
        source="crossref",
        doi=pre.doi,
        venue="Journal",
        published_date="2025-09-01",
    )
    sources = {
        "arxiv": SimpleNamespace(get_paper_by_id=lambda _: pre),
        "crossref": SimpleNamespace(get_paper_by_doi=lambda _: pub),
        "openalex": SimpleNamespace(get_paper_by_id=lambda _: None),
    }
    (result,) = resolve_many(["2409.05762v2"], store=Store(tmp_path), source_factory=sources.__getitem__)
    assert result.upgraded and result.doi == "10.1234/correct"
    assert result.pdf_lookup_id == "2409.05762v2"


def test_resolve_metadata_pins_and_aliases_do_not_cross_revisions(tmp_path):
    calls = []

    def lookup(identifier):
        calls.append(identifier)
        return Paper(title=identifier, source="arxiv", paper_id=identifier)

    results = resolve_many(
        ["1706.03762v1", "1706.03762v7", "10.48550/arXiv.1706.03762v1", "1706.03762"],
        store=Store(tmp_path),
        prefer_published=False,
        source_factory=lambda name: SimpleNamespace(get_paper_by_id=lookup),
    )
    assert calls == ["1706.03762v1", "1706.03762v7", "1706.03762"]
    assert [r.cached for r in results] == [False, False, True, False]
    assert [r.zotero["title"] for r in results] == [
        "1706.03762v1",
        "1706.03762v7",
        "1706.03762v1",
        "1706.03762",
    ]
