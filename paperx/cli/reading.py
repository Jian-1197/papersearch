"""Project locally available source and HTML artifacts for the CLI."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from ..core.ids import PaperId
from ..core.io import DEFAULT_MAX_CHARS, chunk_text, detect_format
from ..core.store import Artifact
from .outcome import Outcome
from .policy import exit_code_for


def read_tex(args: Any, identifier: PaperId, artifact: Artifact) -> Outcome:
    from .. import texsource

    artifact_info = _artifact_payload(artifact)

    # '--extract' hands back the unpacked tree and stops: the caller wants the
    # files themselves, including the figure binaries the text can only point at.
    if getattr(args, "extract", None):
        target = Path(args.extract).expanduser().resolve()
        try:
            files = texsource.unpack(Path(artifact.path), target)
        except texsource.TexSourceError as exc:
            return Outcome(
                payload={
                    "identifier": str(identifier),
                    "artifact": artifact_info,
                    "error": str(exc),
                    "hint": _tex_fallback_hint(identifier),
                },
                kind="tex",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "extracted_to": str(target),
                "files": files,
            },
            kind="tex-extract",
        )

    workdir = Path(tempfile.mkdtemp(prefix="paperx-tex-"))
    try:
        try:
            document = texsource.read_package(
                Path(artifact.path),
                workdir=workdir,
                entry=getattr(args, "entry", None),
                keep_comments=getattr(args, "keep_comments", False),
                include_figures=True,
            )
        except texsource.TexSourceError as exc:
            return Outcome(
                payload={
                    "identifier": str(identifier),
                    "artifact": artifact_info,
                    "error": str(exc),
                    "hint": _tex_fallback_hint(identifier),
                },
                kind="tex",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )

        base = {
            "identifier": str(identifier),
            "artifact": artifact_info,
            **document.to_dict(),
        }

        # '--render N' draws one figure and stops. It is how a vector figure
        # becomes observable at all: the file holds drawing instructions, not
        # text, so every other read of it is empty by construction.
        render_index = getattr(args, "render", None)
        if render_index is not None:
            return _render_tex_figure(
                identifier,
                base,
                document,
                workdir,
                render_index,
                args,
            )

        if getattr(args, "files", False):
            return Outcome(payload=base, kind="tex-files")

        chunk, next_start = chunk_text(
            document.text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
        )
        base["chunk"] = {
            "start": getattr(args, "offset", 0),
            "end": next_start,
            "total": len(document.text),
            "done": next_start >= len(document.text),
            "chars": len(chunk),
        }
        base["text"] = chunk
        return Outcome(payload=base, kind="tex")
    finally:
        import shutil as _shutil

        _shutil.rmtree(workdir, ignore_errors=True)


def _render_tex_figure(identifier, base: dict, document, workdir: Path, index: int, args) -> Outcome:
    """Rasterise or export the N-th figure from --files (1-based)."""
    from .. import texsource

    figures = document.figures
    if not figures:
        return Outcome(
            payload={**base, "error": "no figures found in this package", "text": ""},
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )
    if index < 1 or index > len(figures):
        return Outcome(
            payload={
                **base,
                "error": f"figure {index} out of range (1..{len(figures)})",
                "figures": [figure.to_dict() for figure in figures],
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )

    figure = figures[index - 1]
    if not figure.resolved or not figure.path:
        return Outcome(
            payload={
                **base,
                "figure": figure.to_dict(),
                "error": f"figure {index} ({figure.ref}) is unresolved in this package",
                "hint": f"run 'paperx tex {identifier} --files' to see which figures resolved, "
                f"or inspect the compiled PDF (paperx fetch {identifier} --pdf --json)",
                "text": "",
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_found"),
        )

    source = workdir / figure.path
    explicit_output = getattr(args, "output", None)
    if explicit_output:
        destination = Path(explicit_output)
    elif figure.kind == "raster":
        ext = source.suffix.lower() or ".png"
        destination = Path.cwd() / f"figure-{index}{ext}"
    else:
        destination = Path.cwd() / f"figure-{index}.png"

    # A raster figure is copied losslessly when extensions match, or converted
    # cleanly if the caller explicitly asked for a different format (e.g. .png).
    if figure.kind == "raster":
        try:
            info = texsource.export_raster(source, destination)
        except texsource.RenderUnavailable as exc:
            return Outcome(
                payload={
                    **base,
                    "figure": figure.to_dict(),
                    "error": str(exc),
                    "hint": f"omit --output or keep {source.suffix} to copy losslessly without PyMuPDF",
                    "text": "",
                },
                kind="tex-render",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        except (ValueError, OSError) as exc:
            return Outcome(
                payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
                kind="tex-render",
                exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
            )
        return Outcome(
            payload={**base, "figure": figure.to_dict(), "rendered": info, "text": ""},
            kind="tex-render",
        )

    try:
        info = texsource.render_figure(
            source,
            destination,
            page=getattr(args, "page", 1),
            dpi=getattr(args, "dpi", 150),
        )
    except texsource.RenderUnavailable as exc:
        return Outcome(
            payload={
                **base,
                "figure": figure.to_dict(),
                "error": str(exc),
                "hint": f"paperx fetch {identifier} --pdf --json",
                "text": "",
            },
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )
    except (ValueError, OSError) as exc:
        return Outcome(
            payload={**base, "figure": figure.to_dict(), "error": str(exc), "text": ""},
            kind="tex-render",
            exit_code=exit_code_for("tex", found=False, error_kind="not_available"),
        )

    return Outcome(
        payload={**base, "figure": figure.to_dict(), "rendered": info, "text": ""},
        kind="tex-render",
    )


def _artifact_payload(artifact) -> dict:
    """Shape an artifact for output, with its format sniffed from the bytes."""
    try:
        fmt = detect_format(Path(artifact.path))
    except Exception:  # pragma: no cover - the file is in our own store
        fmt = "unknown"
    return {
        "digest": artifact.digest,
        "size": artifact.size,
        "path": str(artifact.path),
        "format": fmt,
    }


def _tex_fallback_hint(identifier) -> str:
    return f"paperx fetch {identifier} --pdf --json   (or --html) and read the file at the returned path"


def read_html(args: Any, identifier: PaperId, artifact: Artifact) -> Outcome:
    artifact_info = _artifact_payload(artifact)

    # --raw hands back the stored markup untouched, for a caller that would
    # rather parse it itself.
    if getattr(args, "raw", False):
        try:
            text = Path(artifact.path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return Outcome(
                payload={"identifier": str(identifier), "error": str(exc)},
                kind="html",
                exit_code=exit_code_for("html", found=False, error_kind="not_available"),
            )
        chunk, next_start = chunk_text(
            text,
            start=getattr(args, "offset", 0),
            max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
        )
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "chunk": {
                    "start": getattr(args, "offset", 0),
                    "end": next_start,
                    "total": len(text),
                    "done": next_start >= len(text),
                },
                "text": chunk,
            },
            kind="html-raw",
        )

    from .. import htmlsource

    try:
        document = htmlsource.project(Path(artifact.path))
    except htmlsource.HtmlSourceError as exc:
        return Outcome(
            payload={
                "identifier": str(identifier),
                "artifact": artifact_info,
                "error": str(exc),
                "hint": f"paperx tex {identifier}",
            },
            kind="html",
            exit_code=exit_code_for("html", found=False, error_kind="not_available"),
        )

    base = {"identifier": str(identifier), "artifact": artifact_info, **document.to_dict()}

    # '--table N' is the reason this command exists: fetch exactly one table
    # rather than re-reading a whole paper to find it.
    wanted = getattr(args, "table", None)
    if wanted is not None:
        found = _find_table(document.tables, wanted)
        if found is None:
            return Outcome(
                payload={
                    **base,
                    "error": f"no table matching {wanted!r}",
                    "available": [
                        f"{table.id or '?'}  {(table.caption or '')[:80]}" for table in document.tables
                    ],
                },
                kind="html-table",
                exit_code=exit_code_for("html", found=False, error_kind="not_found"),
            )
        return Outcome(
            payload={**base, "table": found.to_dict(), "text": ""},
            kind="html-table",
        )

    if getattr(args, "files", False):
        return Outcome(payload={**base, "text": ""}, kind="html-files")

    chunk, next_start = chunk_text(
        document.markdown,
        start=getattr(args, "offset", 0),
        max_chars=getattr(args, "max_chars", DEFAULT_MAX_CHARS),
    )
    base["chunk"] = {
        "start": getattr(args, "offset", 0),
        "end": next_start,
        "total": len(document.markdown),
        "done": next_start >= len(document.markdown),
    }
    base["text"] = chunk
    return Outcome(payload=base, kind="html")


def _find_table(tables, wanted):
    """Locate a table by 1-based position, LaTeXML id, or caption fragment."""
    if not tables:
        return None
    target = str(wanted).strip()
    if not target:
        return None
    # A position must never fall through to a substring of a year in a caption.
    digits = target[1:] if target[0] in "+-" else target
    if digits.isdigit():
        try:
            position = int(target)
        except ValueError:  # e.g. oversized decimal input
            return None
        return tables[position - 1] if 1 <= position <= len(tables) else None
    lowered = target.casefold()
    for table in tables:
        if (table.id or "").casefold() == lowered:
            return table
    for table in tables:
        if lowered in (table.caption or "").casefold():
            return table
    return None
