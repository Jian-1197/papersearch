"""Store: content addressing, atomicity, and index integrity."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from paperx.core.ids import parse_id
from paperx.core.store import MAX_ARTIFACT_BYTES, Store, StoreError


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store")


class TestContentAddressing:
    def test_same_bytes_same_object(self, store: Store):
        a = store.put_bytes(b"%PDF-1.4 hello", kind="pdf")
        b = store.put_bytes(b"%PDF-1.4 hello", kind="pdf")
        assert a.digest == b.digest
        assert a.path == b.path
        assert store.stats()["objects"] == 1

    def test_different_bytes_differ(self, store: Store):
        a = store.put_bytes(b"one", kind="pdf")
        b = store.put_bytes(b"two", kind="pdf")
        assert a.digest != b.digest

    def test_digest_is_sha256(self, store: Store):
        import hashlib

        data = b"payload"
        artifact = store.put_bytes(data, kind="pdf")
        assert artifact.digest == hashlib.sha256(data).hexdigest()

    def test_sharded_path(self, store: Store):
        artifact = store.put_bytes(b"x", kind="pdf")
        assert artifact.path.parent.name == artifact.digest[:2]

    def test_get_returns_bytes(self, store: Store):
        artifact = store.put_bytes(b"content", kind="pdf")
        fetch = store.get(artifact.digest)
        assert fetch is not None and fetch.read_bytes() == b"content"

    def test_get_missing(self, store: Store):
        assert store.get("0" * 64) is None


class TestStreaming:
    def test_put_stream_matches_put_bytes(self, store: Store):
        data = b"y" * 1000
        a = store.put_bytes(data, kind="pdf")
        b = store.put_stream(io.BytesIO(data), kind="pdf")
        assert a.digest == b.digest

    def test_oversized_stream_rejected(self, store: Store):
        oversized = io.BytesIO(b"z" * (MAX_ARTIFACT_BYTES + 10))
        with pytest.raises(StoreError):
            store.put_stream(oversized, kind="pdf")

    def test_failed_stream_leaves_no_partial(self, store: Store):
        before = store.stats()["objects"]
        with pytest.raises(StoreError):
            store.put_stream(io.BytesIO(b"z" * (MAX_ARTIFACT_BYTES + 10)), kind="pdf")
        assert store.stats()["objects"] == before
        leftovers = [p for p in (store.root / "objects").iterdir() if p.name.startswith(".")]
        assert leftovers == []


class TestIndex:
    def test_bind_and_lookup(self, store: Store):
        ident = parse_id("2406.13155")
        artifact = store.put_bytes(b"%PDF", kind="pdf")
        store.bind(ident, "pdf", artifact, title="A Paper")
        found = store.lookup(ident, "pdf")
        assert found is not None and found.digest == artifact.digest
        assert store.lookup_metadata(ident, "pdf")["title"] == "A Paper"

    def test_unknown_revision_is_not_a_pinned_download(self, store: Store):
        """An unversioned request supplies no evidence of the downloaded revision."""
        bare = parse_id("2406.13155")
        versioned = parse_id("2406.13155v3")
        artifact = store.put_bytes(b"%PDF", kind="pdf")
        store.bind(bare, "pdf", artifact)
        assert store.lookup(versioned, "pdf") is None
        assert store.lookup(bare, "pdf") == artifact

    def test_legacy_slash_id(self, store: Store):
        ident = parse_id("hep-th/9901001")
        artifact = store.put_bytes(b"%PDF", kind="pdf")
        store.bind(ident, "pdf", artifact)
        assert store.lookup(ident, "pdf") is not None

    def test_lookup_misses(self, store: Store):
        assert store.lookup(parse_id("2406.99999"), "pdf") is None
        assert store.lookup_metadata(parse_id("2406.99999"), "pdf") == {}

    def test_stale_index_returns_none(self, store: Store):
        ident = parse_id("2406.13155")
        artifact = store.put_bytes(b"%PDF", kind="pdf")
        store.bind(ident, "pdf", artifact)
        os.unlink(artifact.path)
        assert store.lookup(ident, "pdf") is None, "missing object must read as a miss"

    def test_rebind_updates(self, store: Store):
        ident = parse_id("2406.13155")
        first = store.put_bytes(b"v1", kind="pdf")
        second = store.put_bytes(b"v2", kind="pdf")
        store.bind(ident, "pdf", first)
        store.bind(ident, "pdf", second)
        found = store.lookup(ident, "pdf")
        assert found is not None and found.digest == second.digest

    def test_unsafe_key_rejected(self, store: Store):
        bad = parse_id("../../etc/passwd")
        artifact = store.put_bytes(b"x", kind="pdf")
        with pytest.raises(StoreError):
            store.bind(bad, "pdf", artifact)


class TestStats:
    def test_counts(self, store: Store):
        store.put_bytes(b"a", kind="pdf")
        store.put_bytes(b"b", kind="pdf")
        stats = store.stats()
        assert stats["objects"] == 2
        assert stats["bytes"] == 2

    def test_empty(self, store: Store):
        assert store.stats() == {"objects": 0, "bytes": 0}


@pytest.mark.parametrize("kind", ["pdf", "latex", "html", "meta"])
def test_legacy_binding_only_matches_its_original_revision(store, kind):
    import json

    v1 = parse_id("hep-th/9901001v1")
    v2 = parse_id("hep-th/9901001v2")
    bare = parse_id("hep-th/9901001")
    a = store.put_bytes(b"old version", kind=kind)
    b = store.put_bytes(b"new version", kind=kind)
    path = store.root / "index" / kind / "hep-th__9901001.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "id_kind": "arxiv", "id_value": v1.value, "id_version": "v1",
        "artifact_kind": kind, "metadata": {"title": "Old"}, "digest": a.digest,
    }), encoding="utf-8")
    assert store.lookup(v1, kind) == a
    assert store.lookup_metadata(v1, kind)["title"] == "Old"
    for miss in (bare, v2):
        assert store.lookup(miss, kind) is None
        assert not store.lookup_metadata(miss, kind)
    store.bind(v2, kind, b, title="New")
    assert store.lookup(v1, kind) == a
    assert store.lookup(v2, kind) == b
    assert store.lookup_metadata(v2, kind)["title"] == "New"
    assert store.gc()["orphans"] == 0
    store.bind(bare, kind, b, title="Unpinned")
    assert store.lookup(bare, kind) == b
    assert store.lookup(v1, kind) == a
    assert store.lookup(v2, kind) == b
    assert store.stats()["objects"] == 2
