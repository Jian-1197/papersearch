"""Topic watch store: CRUD, key stability across enrichment, and time-based eviction."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import paperx.cli.watch as watch_mod
from paperx.cli.watch import WatchStore, _trim_seen
from paperx.core.model import ExternalIds, Paper
from paperx.sources import SearchResult


def _fake_search(rounds: list[list[Paper]]):
    iterator = iter(rounds)

    def _search_all_sync(query, sources=None, **kwargs):
        papers = next(iterator)
        return SearchResult(papers=papers, query=query)

    return _search_all_sync


class TestWatchCRUD:
    def test_add_list_remove_and_unknown_check(self, tmp_path: Path):
        store = WatchStore(tmp_path / "watch.json")
        created = store.add("speculative decoding", sources=["arxiv", "crossref"])
        assert created["topic"] == "speculative decoding"
        assert created["sources"] == ["arxiv", "crossref"]
        assert created["seen"] == 0

        listed = store.list()
        assert len(listed) == 1
        assert listed[0]["topic"] == "speculative decoding"

        with pytest.raises(KeyError):
            store.check("nonexistent")

        assert store.remove("Speculative Decoding") is True
        assert store.remove("Speculative Decoding") is False
        assert store.list() == []


class TestWatchStabilityAndEviction:
    def test_enriched_doi_and_author_format_not_reported_again(self, tmp_path: Path, monkeypatch):
        round1 = [
            Paper(
                title="Attention Is All You Need",
                source="arxiv",
                paper_id="1706.03762v7",
                authors=["Ashish Vaswani"],
            )
        ]
        round2 = [
            Paper(
                title="Attention is all you need.",
                source="acm",
                paper_id="10.5555/3295222.3295349",
                authors=["Vaswani, Ashish"],
                doi="10.5555/3295222.3295349",
                external_ids=ExternalIds(arxiv_id="1706.03762"),
            )
        ]
        monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([round1, round2]))

        store = WatchStore(tmp_path / "watch.json")
        store.add("attention")

        first = store.check("attention")
        assert len(first) == 1
        assert first[0]["new"] == 1
        assert first[0]["total"] == 1

        second = store.check("attention")
        assert second[0]["new"] == 0
        assert second[0]["total"] == 1

    def test_source_loss_back_to_preprint_not_reported_again(self, tmp_path: Path, monkeypatch):
        round1 = [
            Paper(
                title="Attention Is All You Need",
                source="arxiv",
                paper_id="1706.03762",
                authors=["Ashish Vaswani"],
                doi="10.5555/3295222.3295349",
            )
        ]
        round2 = [
            Paper(
                title="Attention Is All You Need",
                source="arxiv",
                paper_id="1706.03762",
                authors=["Ashish Vaswani"],
            )
        ]
        monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([round1, round2]))

        store = WatchStore(tmp_path / "watch.json")
        store.add("attention")

        assert store.check("attention")[0]["new"] == 1
        assert store.check("attention")[0]["new"] == 0

    def test_trim_seen_evicts_oldest_not_lexicographically_smallest(self):
        seen = {"ntitle:old paper|surname:doe": "2026-01-01T00:00:00+00:00"}
        for i in range(500):
            seen[f"doi:10.1000/{i:04d}"] = "2026-02-01T00:00:00+00:00"

        trimmed = _trim_seen(seen, max_entries=500)
        assert len(trimmed) == 500
        assert "ntitle:old paper|surname:doe" not in trimmed
        assert "doi:10.1000/0000" in trimmed
        assert "doi:10.1000/0499" in trimmed

    def test_watch_check_evicts_oldest_seen_keys(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(watch_mod, "MAX_SEEN_KEYS", 2)
        p1 = Paper(title="Older Paper", source="acm", authors=["Ada Lovelace"], doi="10.1000/1111")
        p2 = Paper(title="Newer Paper", source="acm", authors=["Alan Turing"], doi="10.1000/2222")
        monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([[p1], [p2]]))

        store = WatchStore(tmp_path / "watch.json")
        store.add("computing")
        store.check("computing")
        store.check("computing")

        raw = json.loads((tmp_path / "watch.json").read_text(encoding="utf-8"))
        saved_seen = raw["watches"][0]["seen"]
        assert raw["version"] == 2
        assert isinstance(saved_seen, dict)
        assert len(saved_seen) == 2
        assert "doi:10.1000/2222" in saved_seen
        assert "doi:10.1000/1111" not in saved_seen

    def test_legacy_v1_list_seen_migrates_without_false_new(self, tmp_path: Path, monkeypatch):
        watch_path = tmp_path / "watch.json"
        watch_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "watches": [
                        {
                            "topic": "attention",
                            "sources": [],
                            "last_checked": "2026-01-01T00:00:00+00:00",
                            "created": "2026-01-01T00:00:00+00:00",
                            "seen": ["ntitle:attention is all you need|surname:vaswani"],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        paper = Paper(
            title="Attention Is All You Need",
            source="arxiv",
            paper_id="1706.03762",
            authors=["Ashish Vaswani"],
        )
        monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([[paper]]))

        store = WatchStore(watch_path)
        result = store.check("attention")
        assert result[0]["new"] == 0

        upgraded = json.loads(watch_path.read_text(encoding="utf-8"))
        assert upgraded["version"] == 2
        seen_dict = upgraded["watches"][0]["seen"]
        assert isinstance(seen_dict, dict)
        assert "arxiv:1706.03762" in seen_dict
        assert "ntitle:attention is all you need|surname:vaswani" in seen_dict


def test_cli_watch_add_rejects_unknown_source(tmp_path: Path, monkeypatch, capsys):
    from paperx.cli import app
    from paperx.cli.output import EXIT_USAGE
    from paperx.core.config import ENV_HOME

    monkeypatch.setenv(ENV_HOME, str(tmp_path))
    assert app.main(["watch", "add", "gnn", "-s", "not_a_source"]) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "unknown source(s): not_a_source" in err
    assert not (tmp_path / "watch.json").exists()


def test_conflicting_arxiv_ids_never_merge_on_title_in_search_or_watch(tmp_path, monkeypatch):
    from paperx.core.model import dedupe

    def paper(identifier):
        return Paper(title="New Methods", authors=["A. Smith"], source="arxiv", paper_id=identifier)

    a, b, v2 = paper("2401.12345v1"), paper("2402.12345v1"), paper("2401.12345v2")
    assert len(dedupe([a, b, v2], merge_fuzzy=True)) == 2
    monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([[a, b], [v2, b]]))
    store = WatchStore(tmp_path / "watch.json")
    store.add("methods")
    assert store.check("methods")[0]["new"] == 2
    assert store.check("methods")[0]["new"] == 0


def test_v2_history_with_unassociated_doi_does_not_swallow_new_work(tmp_path, monkeypatch):
    path = tmp_path / "watch.json"
    path.write_text(json.dumps({"version": 2, "watches": [{
        "topic": "editorial",
        "seen": {"doi:10.1234/a": "", "ntitle:editorial|surname:smith": ""},
    }]}), encoding="utf-8")
    def paper(doi):
        return Paper(title="Editorial", authors=["Alice Smith"], source="crossref", doi=doi)
    papers = [paper("10.1234/a"), paper("10.1234/b")]
    monkeypatch.setattr("paperx.sources.search_all_sync", _fake_search([papers, papers]))
    store = WatchStore(path)
    assert [p["doi"] for p in store.check("editorial")[0]["papers"]] == ["10.1234/b"]
    assert store.check("editorial")[0]["new"] == 0


@pytest.mark.parametrize("invalid", ["{", "[]", '{"watches": [{"topic": "keep"}, {}]}'])
def test_add_cannot_overwrite_unreadable_history(tmp_path, invalid):
    path = tmp_path / "watch.json"
    path.write_text(invalid, encoding="utf8")
    with pytest.raises(ValueError):
        WatchStore(path).add("new topic")
    assert path.read_text(encoding="utf8") == invalid


def test_whitespace_topic_rejected(tmp_path):
    with pytest.raises(ValueError):
        WatchStore(tmp_path / "watch.json").add("  ")
