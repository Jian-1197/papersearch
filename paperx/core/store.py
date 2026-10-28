"""Content-addressed artifact store.

Replaces two incompatible conventions:

* paper-search-mcp wrote '<save_path>/<paper_id>.pdf' with whatever
  'save_path' the caller passed, so the same paper downloaded twice from two
  commands landed in two places.
* arxiv-mcp-server wrote '<STORAGE_PATH>/<filesystem_stem>.md' plus sidecars,
  deriving the path from a global setting parsed out of 'sys.argv'.

Both were correct in isolation and unusable together. This store keys by the
bytes themselves, so the same PDF fetched as "read" and as "fetch" is one
object regardless of which layer asked, and the on-disk name cannot collide
across identifier styles (the legacy 'hep-th/9901001' slash problem disappears
because no identifier reaches the filesystem unmapped).

Layout:

    <store>/
        objects/<sha[:2]>/<sha>          artifact bytes
        index/<kind>/<key>.json          metadata + pointer
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Optional

from .config import Settings
from .ids import PaperId

#: Kinds of artifact the pipeline can produce.
PDF = "pdf"
LATEX = "latex"
HTML = "html"
MARKDOWN = "markdown"
META = "meta"

#: Hard ceilings, matching what the upstream connectors enforced.
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024  # arXiv PDF limit upstream
CHUNK = 1 << 16


class StoreError(RuntimeError):
    """Store-level failure (quota, integrity, ownership)."""


@dataclass(frozen=True, slots=True)
class Artifact:
    """A stored blob plus the metadata needed to re-verify it."""

    digest: str
    path: Path
    size: int
    kind: str

    def read_bytes(self) -> bytes:
        return self.path.read_bytes()

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.path.read_text(encoding=encoding)


class Store:
    """Filesystem-backed, hash-addressed artifact store.

    Not thread-hostile but not optimised for it: writes stage to a temp file in
    the destination directory and 'os.replace' atomically, which is safe for
    concurrent readers and idempotent for concurrent writers of equal content.
    """

    __slots__ = ("root",)

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        (self.root / "objects").mkdir(parents=True, exist_ok=True)
        (self.root / "index").mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_settings(cls, settings: Optional[Settings] = None) -> "Store":
        resolved = (settings or Settings.resolve()).ensure()
        return cls(resolved.store)

    # -- paths ------------------------------------------------------------

    def _object_path(self, digest: str) -> Path:
        return self.root / "objects" / digest[:2] / digest

    def _index_path(self, kind: str, key: str) -> Path:
        """Map a logical identifier to its index file, refusing anything unsafe.

        Two independent guards, because either one alone is easy to defeat:

        1. No parent-reference segments. The previous check used
           '".." in safe.split(".")', which never fires: splitting "..x" on "."
           yields ['', '', 'x'], so a key beginning with ".." slipped through.
        2. The resolved path must stay inside the index directory, which catches
           traversal attempts that survive the textual substitutions.
        """
        safe = key.replace("/", "__").replace("\\", "__")
        if not safe or safe in {".", ".."} or ".." in safe:
            raise StoreError(f"unsafe index key: {key!r}")

        base = (self.root / "index" / kind).resolve()
        candidate = base / f"{safe}.json"
        try:
            resolved = candidate.resolve()
        except OSError as exc:  # pragma: no cover - platform dependent
            raise StoreError(f"unsafe index key: {key!r}") from exc
        if not resolved.is_relative_to(base):
            raise StoreError(f"index key escapes the store root: {key!r}")
        return candidate

    # -- write ------------------------------------------------------------

    def put_bytes(self, data: bytes, *, kind: str) -> Artifact:
        if len(data) > MAX_ARTIFACT_BYTES:
            raise StoreError(
                f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes: {len(data)}"
            )
        digest = hashlib.sha256(data).hexdigest()
        target = self._object_path(digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            descriptor, staging_name = tempfile.mkstemp(
                dir=target.parent, prefix=f".{digest}.", suffix=".part"
            )
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(staging_name, target)
            except BaseException:
                try:
                    os.unlink(staging_name)
                except OSError:
                    pass
                raise
        return Artifact(digest=digest, path=target, size=len(data), kind=kind)

    def put_stream(self, stream: BinaryIO, *, kind: str) -> Artifact:
        """Stream into the store without buffering the whole artifact.

        Reads at most MAX_ARTIFACT_BYTES + 1 so an oversized response is
        rejected rather than silently truncated.
        """
        hasher = hashlib.sha256()
        staging_dir = self.root / "objects"
        staging_dir.mkdir(parents=True, exist_ok=True)
        descriptor, staging_name = tempfile.mkstemp(
            dir=staging_dir, prefix=".incoming.", suffix=".part"
        )
        size = 0
        try:
            with os.fdopen(descriptor, "wb") as handle:
                while True:
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_ARTIFACT_BYTES:
                        raise StoreError(
                            f"artifact exceeds {MAX_ARTIFACT_BYTES} bytes"
                        )
                    hasher.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            digest = hasher.hexdigest()
            target = self._object_path(digest)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging_name, target)
            return Artifact(digest=digest, path=target, size=size, kind=kind)
        except BaseException:
            try:
                os.unlink(staging_name)
            except OSError:
                pass
            raise

    def put_file(self, source: Path, *, kind: str) -> Artifact:
        with open(source, "rb") as handle:
            return self.put_stream(handle, kind=kind)

    # -- read -------------------------------------------------------------

    def get(self, digest: str, *, kind: str = "") -> Optional[Artifact]:
        path = self._object_path(digest)
        if not path.is_file():
            return None
        return Artifact(
            digest=digest, path=path, size=path.stat().st_size, kind=kind
        )

    def exists(self, digest: str) -> bool:
        return self._object_path(digest).is_file()

    # -- index ------------------------------------------------------------

    def bind(self, identifier: PaperId, kind: str, artifact: Artifact, **metadata: Any) -> None:
        """Associate an identifier + artifact kind with a stored object."""
        path = self._index_path(kind, identifier.filesystem_stem)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "id_kind": identifier.kind,
            "id_value": identifier.value,
            "id_version": identifier.version,
            "artifact_kind": kind,
            "digest": artifact.digest,
            "size": artifact.size,
            "metadata": metadata,
        }
        staging = path.with_suffix(".json.part")
        staging.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(staging, path)

    def lookup(self, identifier: PaperId, kind: str) -> Optional[Artifact]:
        path = self._index_path(kind, identifier.filesystem_stem)
        if not path.is_file():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        digest = payload.get("digest")
        if not isinstance(digest, str):
            return None
        artifact = self.get(digest, kind=kind)
        if artifact is None:
            # Index without object: treat as a miss so the caller refetches.
            return None
        return artifact

    def lookup_metadata(self, identifier: PaperId, kind: str) -> dict[str, Any]:
        path = self._index_path(kind, identifier.filesystem_stem)
        if not path.is_file():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        meta = payload.get("metadata")
        return meta if isinstance(meta, dict) else {}

    # -- maintenance ------------------------------------------------------

    def stats(self) -> dict[str, int]:
        objects = 0
        total = 0
        objects_root = self.root / "objects"
        if objects_root.is_dir():
            for entry in objects_root.iterdir():
                if not entry.is_dir():
                    continue
                for blob in entry.iterdir():
                    if blob.is_file() and not blob.name.startswith("."):
                        objects += 1
                        total += blob.stat().st_size
        return {"objects": objects, "bytes": total}

    def iter_index(self, kind: Optional[str] = None) -> Iterator[tuple[str, dict[str, Any]]]:
        root = self.root / "index"
        if not root.is_dir():
            return
        kinds = [kind] if kind else [d.name for d in root.iterdir() if d.is_dir()]
        for kind_name in kinds:
            kind_dir = root / kind_name
            if not kind_dir.is_dir():
                continue
            for entry in kind_dir.glob("*.json"):
                try:
                    payload = json.loads(entry.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                yield kind_name, payload
