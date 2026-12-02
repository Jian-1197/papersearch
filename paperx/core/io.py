"""Shared atomic file I/O, format sniffing, safe archive extraction, and text utilities.

Pure-stdlib module inside ``paperx.core`` so every layer (including offline
document parsers and CLI state stores) can reuse one hardened implementation.
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 12000
MAX_ARCHIVE_MEMBER_BYTES = 64 * 1024 * 1024


class ArchiveError(RuntimeError):
    """Raised when an archive cannot be safely unpacked."""


# -- atomic writes -----------------------------------------------------------


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    prefix: str = ".tmp.",
    suffix: str = ".part",
) -> Path:
    """Write ``data`` to ``path`` via mkstemp + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staging = tempfile.mkstemp(
        dir=target.parent, prefix=prefix, suffix=suffix
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, target)
    except BaseException:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise
    return target


def atomic_write_text(
    path: Path,
    text: str,
    *,
    encoding: str = "utf-8",
    newline: Optional[str] = None,
    prefix: str = ".tmp.",
    suffix: str = ".part",
) -> Path:
    """Write ``text`` to ``path`` atomically with fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staging = tempfile.mkstemp(
        dir=target.parent, prefix=prefix, suffix=suffix
    )
    try:
        with os.fdopen(descriptor, "w", encoding=encoding, newline=newline) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staging, target)
    except BaseException:
        try:
            os.unlink(staging)
        except OSError:
            pass
        raise
    return target


def atomic_write_json(
    path: Path,
    payload: Any,
    *,
    indent: Optional[int] = 2,
    sort_keys: bool = False,
    allow_nan: bool = True,
    trailing_newline: bool = False,
    prefix: str = ".tmp.",
    suffix: str = ".part",
) -> Path:
    """Serialize ``payload`` as UTF-8 JSON and write atomically."""
    encoded = json.dumps(
        payload,
        indent=indent,
        ensure_ascii=False,
        sort_keys=sort_keys,
        allow_nan=allow_nan,
    )
    if trailing_newline:
        encoded += "\n"
    return atomic_write_text(
        path,
        encoded,
        encoding="utf-8",
        newline="\n" if trailing_newline else None,
        prefix=prefix,
        suffix=suffix,
    )


# -- format detection & archive extraction -----------------------------------


def detect_format(path: Path) -> str:
    """Sniff a stored artifact's real format from its leading magic bytes.

    Returns one of ``'gzip'``, ``'pdf'``, ``'html'``, ``'zip'``, or ``'unknown'``.
    """
    with open(path, "rb") as handle:
        head = handle.read(512)

    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    lowered = head.lstrip()[:200].lower()
    if lowered.startswith(b"<!doctype html") or lowered.startswith(b"<html"):
        return "html"
    return "unknown"


def is_unsafe_member(name: str) -> bool:
    """Reject empty names, absolute paths, parent traversals, and drive letters."""
    if not name or name.startswith(("/", "\\")) or ".." in Path(name).parts:
        return True
    return len(name) > 1 and name[1] == ":"


def safe_extract_archive(
    archive: Path,
    destination: Path,
    *,
    max_member_bytes: int = MAX_ARCHIVE_MEMBER_BYTES,
    single_gzip_name: str = "main.tex",
) -> list[str]:
    """Safely unpack a tar archive or single gzipped file into ``destination``.

    Returns relative member names written under ``destination``.
    Raises ``ArchiveError`` when the input is neither a tar nor a gzip file,
    or when the sniffed format is clearly a PDF/HTML/ZIP payload.
    """
    archive_path = Path(archive)
    dest_path = Path(destination)
    dest_path.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_path.resolve()

    try:
        kind = detect_format(archive_path)
    except OSError as exc:
        raise ArchiveError(f"cannot read {archive_path}: {exc}") from exc

    if kind == "pdf":
        raise ArchiveError(
            f"{archive_path.name} is a PDF, not a LaTeX source package; "
            "arXiv serves a PDF from /e-print/ for some older submissions"
        )
    if kind in {"html", "zip"}:
        raise ArchiveError(f"{archive_path.name} is {kind}, not a LaTeX source package")

    written: list[str] = []
    try:
        with tarfile.open(archive_path, "r:*") as source:
            for member in source.getmembers():
                if not member.isfile() or is_unsafe_member(member.name):
                    if member.isfile():
                        logger.warning("skipping unsafe archive member: %r", member.name)
                    continue
                if member.size > max_member_bytes:
                    logger.warning("skipping oversized member: %r", member.name)
                    continue
                target = (dest_path / member.name).resolve()
                if not target.is_relative_to(resolved_dest):
                    logger.warning("skipping escaping member: %r", member.name)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                payload = source.extractfile(member)
                if payload is None:
                    continue
                with payload, open(target, "wb") as handle:
                    handle.write(payload.read())
                written.append(member.name)
        return written
    except tarfile.TarError:
        pass

    try:
        with gzip.open(archive_path, "rb") as source:
            data = source.read()
    except (OSError, EOFError) as exc:
        raise ArchiveError(f"{archive_path.name} is neither a tarball nor gzip: {exc}") from exc

    target = dest_path / single_gzip_name
    target.write_bytes(data)
    written.append(single_gzip_name)
    return written


# -- text & formatting -------------------------------------------------------


def chunk_text(
    text: str,
    *,
    start: int = 0,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[str, int]:
    """Return ``(chunk, next_start)`` for paginated reading along natural breaks."""
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    begin = max(0, min(start, len(text)))
    if begin >= len(text):
        return "", len(text)

    end = min(len(text), begin + max_chars)
    if end < len(text):
        for separator in ("\n\n", "\n", ". "):
            cut = text.rfind(separator, begin, end)
            if cut > begin:
                end = cut + len(separator)
                break
    return text[begin:end], end


def format_bytes(size: int) -> str:
    """Format a byte count concisely for human output (e.g. '12.3 MB')."""
    value = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


__all__ = [
    "ArchiveError",
    "DEFAULT_MAX_CHARS",
    "MAX_ARCHIVE_MEMBER_BYTES",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "chunk_text",
    "detect_format",
    "format_bytes",
    "is_unsafe_member",
    "safe_extract_archive",
]
