"""Human-readable and JSON output renderers for CLI command outcomes."""

from __future__ import annotations

from textwrap import shorten
from typing import Any

from ..core.health import STATUS_TAGS
from ..core.http import status_map_from_errors
from ..core.io import format_bytes
from .output import Output, cell


def render(outcome: Any, output: Output) -> None:
    """Turn an Outcome's payload into JSON or formatted terminal output."""
    if output.fmt == "json":
        payload = outcome.payload
        if isinstance(payload, dict) and any(k.startswith("_") for k in payload):
            payload = {k: v for k, v in payload.items() if not k.startswith("_")}
        output.json(payload)
        return

    kind = outcome.kind
    payload = outcome.payload or {}
    renderer = _RENDERERS.get(kind, _render_default)
    renderer(payload, output)


def _format_short_wait(seconds: float) -> str:
    if seconds >= 3600:
        return f"~{max(1, round(seconds / 3600))}h"
    if seconds >= 60:
        return f"~{max(1, round(seconds / 60))}m"
    return f"~{max(1, int(round(seconds)))}s"


def _format_unavailable_reason(info: dict[str, Any], raw_reason: str = "") -> str:
    kind = str(info.get("kind") or "unknown")
    if kind == "quota":
        wait = info.get("retry_after")
        if isinstance(wait, (int, float)) and wait > 0:
            return f"quota exhausted, resets in {_format_short_wait(wait)}"
        return "quota exhausted"
    if kind == "timeout":
        return "timeout"
    if kind == "network":
        return "network error"
    if kind in {"http_4xx", "http_5xx"}:
        status_code = info.get("status_code")
        status_label = (
            f"HTTP {status_code}"
            if isinstance(status_code, int) and not isinstance(status_code, bool)
            else "http error"
        )
        if kind == "http_4xx" and info.get("skipped"):
            wait = info.get("retry_after")
            if isinstance(wait, (int, float)) and wait > 0:
                return f"{status_label}, cooling down {_format_short_wait(wait)}"
            return f"{status_label}, cooling down"
        return status_label
    return "failed"


def _write_unavailable_summary(
    output: Output,
    errors: dict[str, str],
    source_status: dict[str, dict[str, Any]],
) -> None:
    if not errors:
        return
    parts = [
        f"{name} ({_format_unavailable_reason(source_status.get(name) or {}, reason)})"
        for name, reason in errors.items()
    ]
    noun = "source" if len(parts) == 1 else "sources"
    output.write(f"{len(parts)} {noun} unavailable: {', '.join(parts)}")


def _write_duplicate_title_hint(output: Output, payload: dict) -> None:
    dup_count = int(payload.get("_duplicate_hint") or 0)
    if dup_count > 0:
        noun = "record" if dup_count == 1 else "records"
        output.write(f"note: {dup_count} duplicate-title {noun} could be merged with --merge-fuzzy")


def _write_filter_note(output: Output, payload: dict) -> None:
    filtered_out = int(payload.get("filtered_out") or 0)
    if filtered_out <= 0:
        return
    min_cit = payload.get("_min_citations")
    if min_cit is not None:
        output.write(
            f"note: {filtered_out} deduped paper(s) filtered out by --min-citations {min_cit}"
        )
    else:
        output.write(f"note: {filtered_out} deduped paper(s) filtered out")


def _render_search(payload: dict, output: Output) -> None:
    papers = payload.get("papers", [])
    fields = tuple(payload.get("_fields") or ())
    errors = payload.get("errors") or {}
    source_status = payload.get("source_status") or (
        status_map_from_errors(errors) if errors else {}
    )
    output.write(f"{payload.get('count', 0)} papers for {payload.get('query', '')!r}")
    if payload.get("per_source"):
        counts = ", ".join(
            f"{name}:{STATUS_TAGS.get(str((source_status.get(name) or {}).get('kind') or 'unknown'), 'ERR')}"
            if name in errors
            else f"{name}:{count}"
            for name, count in payload["per_source"].items()
        )
        suffix = f"  ({len(errors)} failed)" if errors else ""
        output.write(f"  {counts}{suffix}")
    for warning in payload.get("warnings", []):
        output.warn(warning)
    if not papers:
        _write_unavailable_summary(output, errors, source_status)
        _write_filter_note(output, payload)
        return
    output.write()

    if fields:
        rows = [[cell(paper.get(name)) for name in fields] for paper in papers]
        output.table(rows, headers=[name.upper() for name in fields])
        _write_unavailable_summary(output, errors, source_status)
        _write_filter_note(output, payload)
        _write_duplicate_title_hint(output, payload)
        return

    show_citations = bool(payload.get("_show_citations"))
    rows = []
    for index, paper in enumerate(papers, start=1):
        year = str(paper.get("published_date") or "")[:4]
        row = [
            str(index),
            paper.get("source", "")[:10],
            year,
        ]
        if show_citations:
            row.append(str(paper.get("citations") or 0))
        row.extend(
            [
                _short_authors(paper.get("authors") or []),
                paper.get("title", ""),
            ]
        )
        rows.append(row)
    headers = (
        ["#", "source", "year", "cited", "authors", "title"]
        if show_citations
        else ["#", "source", "year", "authors", "title"]
    )
    output.table(rows, headers=headers)
    _write_unavailable_summary(output, errors, source_status)
    _write_filter_note(output, payload)
    _write_duplicate_title_hint(output, payload)


def _render_search_batch(payload: dict, output: Output) -> None:
    stats = payload.get("stats", {})
    source_errors = int(stats.get("source_errors") or 0)
    empty_count = int(stats.get("empty") or 0)
    summary = (
        f"{stats.get('total', 0)} queries: {stats.get('ok', 0)} ok, "
        + (f"{empty_count} empty, " if empty_count else "")
        + f"{stats.get('partial', 0)} partial, "
        f"{stats.get('cached', 0)} cached, {stats.get('error', 0)} failed"
    )
    if source_errors:
        noun = "source error" if source_errors == 1 else "source errors"
        summary += f", {source_errors} {noun}"
    output.write(summary)
    for query in payload.get("queries", []):
        errors = query.get("errors") or {}
        if query.get("status") in {"error", "partial"} or errors:
            detail = (
                "; ".join(f"{name}: {reason}" for name, reason in errors.items())
                if errors
                else (query.get("error") or "failed")
            )
            output.warn(f"{query.get('id')}: {detail}")
    output.write(f"saved to {payload.get('output', '')}")


def _render_sources(payload: dict, output: Output) -> None:
    rows = [
        [
            entry["name"],
            entry.get("role", "default-search"),
            entry["host"],
            "yes" if entry["key_optional"] else "no",
        ]
        for entry in payload.get("sources", [])
    ]
    output.table(rows, headers=["source", "role", "host", "key optional"])


def _render_fetch(payload: dict, output: Output) -> None:
    artifacts = payload.get("artifacts", {})
    output.write(f"{payload.get('identifier', '')}   store: {payload.get('store', '')}")
    if artifacts:
        rows = [
            [
                kind,
                format_bytes(info["size"]),
                info.get("format", "-"),
                info["digest"][:12],
                info.get("path", "-"),
            ]
            for kind, info in artifacts.items()
        ]
        output.table(rows, headers=["kind", "size", "format", "digest", "path"])
    for kind, note in payload.get("notes", {}).items():
        output.write(f"  {kind}: {note}")
    if not artifacts:
        output.write("  nothing fetched")


def _render_tex(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return

    artifact = payload.get("artifact", {})
    chunk = payload.get("chunk", {})
    output.write(
        f"{payload.get('identifier', '')}  entry={payload.get('entry', '')}  "
        f"({payload.get('chars', 0)} chars, {artifact.get('format', '?')})"
    )
    _tex_header(payload, output)
    for warning in payload.get("warnings", []):
        output.warn(warning)
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(
            f"-- {chunk.get('end')}/{chunk.get('total')} chars; "
            f"continue with --offset {chunk.get('end')}"
        )


def _render_tex_files(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return

    artifact = payload.get("artifact", {})
    output.write(
        f"{payload.get('identifier', '')}  entry={payload.get('entry', '')}  "
        f"({payload.get('chars', 0)} chars, {artifact.get('format', '?')})"
    )
    _tex_header(payload, output)

    output.heading(f"files ({len(payload.get('files', []))})")
    for name in payload.get("files", []):
        marker = " *" if name in payload.get("included", []) else "  "
        output.write(f" {marker} {name}")

    groups = payload.get("figure_groups", [])
    if groups:
        output.heading("figure groups (source order, may differ from PDF numbering)")
        for group in groups:
            indices = ", ".join(map(str, group["render_indices"]))
            label = group.get("label") or "-"
            output.write(f"  group {group['index']}  {label}  [render #: {indices}]")
            if group.get("caption"):
                output.write(f"    {group['caption']}")

    figures = payload.get("figures", [])
    if figures:
        by_kind: dict[str, int] = {}
        for figure in figures:
            by_kind[figure.get("kind") or "unresolved"] = (
                by_kind.get(figure.get("kind") or "unresolved", 0) + 1
            )
        summary = ", ".join(f"{k}={v}" for k, v in sorted(by_kind.items()))
        output.heading(f"figures ({len(figures)}: {summary})")
        rows = [
            [
                str(idx),
                str(figure.get("group_index") or "-"),
                str(figure.get("panel_index") or "-"),
                figure.get("label") or "-",
                figure.get("path") or figure.get("ref"),
                figure.get("kind") or "MISSING",
                figure.get("sub_caption") or "",
            ]
            for idx, figure in enumerate(figures, start=1)
        ]
        output.table(rows, headers=["#", "group", "panel", "label", "file", "kind", "panel caption"])
        if by_kind.get("vector"):
            ident = payload.get("identifier") or "<id>"
            output.write()
            output.write(
                "  vector figures hold drawing instructions, not text: render them "
                f"to see them (paperx tex {ident} --render N)"
            )
    for warning in payload.get("warnings", []):
        output.warn(warning)


def _render_tex_render(payload: dict, output: Output) -> None:
    for warning in payload.get("warnings", []):
        output.warn(warning)
    figure = payload.get("figure") or {}
    if payload.get("error"):
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        if figure:
            output.write(f"  figure: {figure.get('label') or figure.get('ref')}  {figure.get('path')}")
        return
    rendered = payload.get("rendered", {})
    output.write(f"{payload.get('identifier', '')}  figure {figure.get('label') or figure.get('ref')}")
    if figure.get("group_index"):
        output.write(
            f"  source group {figure['group_index']}  panel {figure['panel_index']}  "
            f"render #{figure['render_index']}"
        )
    output.write(f"  source: {figure.get('path')}  [{figure.get('kind')}]")
    if figure.get("caption"):
        output.write(f"  caption: {figure['caption']}")
    if rendered.get("copied"):
        output.write(f"  copied: {rendered.get('path')}")
    elif rendered.get("converted_from"):
        output.write(
            f"  converted ({rendered['converted_from']}): {rendered.get('path')}  "
            f"{rendered.get('width')}x{rendered.get('height')}px"
        )
    else:
        output.write(
            f"  rendered: {rendered.get('path')}  "
            f"{rendered.get('width')}x{rendered.get('height')}px @{rendered.get('dpi')}dpi"
        )


def _render_html(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(f"{payload.get('identifier', '')}  {payload.get('title', '')}")
    tables = payload.get("tables", [])
    figures = payload.get("figures", [])
    extractable = [t for t in tables if t.get("extractable")]
    imageonly = [t for t in tables if not t.get("extractable")]
    latex_errors = payload.get("latex_errors", 0)
    output.write(
        f"  {payload.get('chars', 0)} chars | "
        f"tables: {len(extractable)} extractable"
        + (f", {len(imageonly)} as image" if imageonly else "")
        + f" | figures: {len(figures)} | math: {payload.get('math', 0)}"
        + (f" | latex errors: {latex_errors}" if latex_errors else "")
    )
    for warning in payload.get("warnings", []):
        output.warn(warning)
    chunk = payload.get("chunk", {})
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(
            f"-- {chunk.get('end')}/{chunk.get('total')} chars; "
            f"continue with --offset {chunk.get('end')}"
        )


def _render_html_table(payload: dict, output: Output) -> None:
    for warning in payload.get("warnings", []):
        output.warn(warning)
    if "error" in payload:
        output.error(payload["error"])
        for line in payload.get("available", []):
            output.write(f"  {line}")
        return
    table = payload.get("table", {})
    output.write(f"{payload.get('identifier', '')}  table {table.get('id') or '?'}")
    if table.get("caption"):
        output.write(f"  {table['caption']}")
    output.write(f"  {table.get('rows', 0)} rows x {table.get('columns', 0)} columns")
    output.write()
    if table.get("extractable"):
        output.write(table.get("markdown", ""))
    else:
        output.write("*[table published as an image; no extractable cells]*")
        for url in table.get("urls", []):
            output.write(f"![]({url})")
        if table.get("markdown"):
            output.write()
            output.write(table["markdown"])


def _render_html_files(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(f"{payload.get('identifier', '')}  {payload.get('title', '')}")
    tables = payload.get("tables", [])
    output.heading(f"tables ({len(tables)})")
    if tables:
        rows = [
            [
                str(index),
                t.get("id") or "-",
                f"{t.get('rows', 0)}x{t.get('columns', 0)}" if t.get("extractable") else "image",
                (t.get("caption") or "")[:70],
            ]
            for index, t in enumerate(tables, 1)
        ]
        output.table(rows, headers=["#", "id", "size", "caption"])
    figures = payload.get("figures", [])
    output.heading(f"figures ({len(figures)})")
    if figures:
        rows = []
        for f in figures:
            panels = f.get("panels")
            if panels:
                caption = shorten(f.get("caption") or "", width=80, placeholder="…")
                rows.append([f.get("id") or "-", f.get("kind") or "-", caption])
            for panel in panels or [f]:
                label = panel.get("id") or "-"
                if panels:
                    label = f"  {panel['index']} {label}"
                kind = panel.get("kind") or "-"
                parts = []
                if panel.get("caption"):
                    parts.append(shorten(panel["caption"], width=80, placeholder="…"))
                parts.extend(panel.get("urls") or ([panel["url"]] if panel.get("url") else []))
                if kind == "inline-svg":
                    count = panel.get("inline_svg") or 1
                    parts.append(f"({count} inline <svg> diagram(s); see PDF or --raw)")
                elif kind == "missing":
                    parts.append("(missing image in HTML rendering)")
                rows.append([label, kind, parts[0] if parts else ""])
                rows.extend(["", "", part] for part in parts[1:])
        output.table(rows, headers=["id", "kind", "caption / url"], truncate_last=False)
    for warning in payload.get("warnings", []):
        output.warn(warning)


def _render_html_raw(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return
    chunk = payload.get("chunk", {})
    output.write(f"{payload.get('identifier', '')}  raw HTML")
    output.write()
    output.write(payload.get("text", ""))
    if chunk and not chunk.get("done"):
        output.write()
        output.write(f"-- continue with --offset {chunk.get('end')}")


def _render_tex_extract(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        if payload.get("hint"):
            output.write(f"  hint: {payload['hint']}")
        return
    output.write(payload.get("identifier", ""))
    output.write(f"extracted to {payload.get('extracted_to', '')}")
    output.table([[name] for name in payload.get("files", [])], headers=["file"])


def _tex_header(payload: dict, output: Output) -> None:
    artifact = payload.get("artifact", {})
    if not artifact:
        return
    output.write(f"  source: {artifact.get('path', '')}")
    included = payload.get("included", [])
    if len(included) > 1:
        output.write(f"  spliced from: {', '.join(included)}")


def _format_creator_display(creator: dict[str, str]) -> str:
    if creator.get("name"):
        return creator["name"]
    first = creator.get("firstName", "")
    last = creator.get("lastName", "")
    return f"{last}, {first}".strip(", ") if last else first


def _render_resolve(payload: dict, output: Output) -> None:
    emitted = 0
    for entry in payload.get("entries", []):
        if "error" in entry:
            output.error(f"{entry.get('identifier')}: {entry['error']}")
            verif = entry.get("verification") or {}
            for url in verif.get("verification_urls") or []:
                output.write(f"  verify_url: {url}")
            continue
        if emitted > 0:
            output.write()
        emitted += 1
        verif = entry.get("verification") or {}

        tags = [entry.get("publication_status", "unknown")]
        if entry.get("upgraded"):
            tags.append("upgraded")
        if entry.get("cached"):
            tags.append("cached")
        conf = verif.get("confidence", "?")
        checks = verif.get("checks") or {}
        cc_status = checks.get("cross_check_status") or "not_applicable"
        reason = verif.get("verification_reason") or ""
        header = (
            f"{entry.get('identifier', '')}  [{', '.join(tags)}]  "
            f"source={entry.get('source', '-')}  confidence={conf}  "
            f"cross_check={cc_status}"
        )
        if reason and reason != "verified":
            header += f"  reason={reason}"
        output.write(header)
        if entry.get("resolution_note"):
            output.write(f"  note: {entry['resolution_note']}")

        ids = entry.get("identifiers") or {}
        if ids.get("magic_wand_id"):
            mw_id = ids["magic_wand_id"]
        elif checks.get("magic_wand_suppressed"):
            mw_id = "(suppressed - verify in a built-in browser or via CDP first)"
        else:
            mw_id = "(none - use structured zotero metadata)"
        mw_kind = f" ({ids['magic_wand_kind']})" if ids.get("magic_wand_kind") else ""
        id_pairs: list[tuple[str, Any]] = [("magic_wand", f"{mw_id}{mw_kind}")]
        for key in (
            "published_doi",
            "preprint_doi",
            "arxiv_id",
            "pmid",
            "pmcid",
            "openreview_id",
            "openalex_id",
            "zenodo_id",
            "core_id",
        ):
            if ids.get(key):
                id_pairs.append((key, ids[key]))
        if entry.get("pdf_lookup_id"):
            id_pairs.append(("pdf_lookup_id", entry["pdf_lookup_id"]))
        output.kv(id_pairs, indent="  ")

        zot = entry.get("zotero") or {}
        if zot:
            creators = zot.get("creators") or []
            creator_str = "; ".join(_format_creator_display(c) for c in creators[:5])
            if len(creators) > 5:
                creator_str += f"; ... (+{len(creators) - 5})"
            zot_pairs: list[tuple[str, Any]] = [("itemType", zot.get("itemType", ""))]
            if zot.get("title"):
                zot_pairs.append(("title", zot["title"]))
            if creator_str:
                zot_pairs.append(("creators", creator_str))
            for field_name in (
                "publicationTitle",
                "proceedingsTitle",
                "conferenceName",
                "bookTitle",
                "repository",
                "archiveID",
                "identifier",
                "publisher",
                "institution",
                "university",
                "date",
                "volume",
                "issue",
                "pages",
                "DOI",
                "ISSN",
                "ISBN",
                "PMID",
                "PMCID",
                "url",
            ):
                if zot.get(field_name):
                    zot_pairs.append((field_name, zot[field_name]))
            output.heading("  zotero")
            output.kv(zot_pairs, indent="    ")

        warnings = verif.get("warnings") or []
        high_med = [w for w in warnings if w.get("severity") in {"high", "medium"}]
        low = [w for w in warnings if w.get("severity") not in {"high", "medium"}]
        for w in high_med:
            output.warn(f"[{w.get('code')} / {w.get('severity')}] {w.get('message')}")
            if w.get("hint"):
                output.write(f"    hint: {w['hint']}")
        if high_med and verif.get("verification_urls"):
            output.write("    verify_urls:")
            for url in verif["verification_urls"]:
                output.write(f"      - {url}")
        for w in low:
            output.write(f"  note [{w.get('code')}]: {w.get('message')}")
    stats = payload.get("stats") or {}
    if stats.get("total", 0) > 1:
        output.write()
        output.write(
            f"summary: {stats['total']} total, {stats.get('succeeded', 0)} succeeded, "
            f"{stats.get('failed', 0)} failed, "
            f"{stats.get('needs_verification', 0)} need verification"
        )


def _render_graph(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return

    direction = payload.get("direction", "")
    identifier = payload.get("identifier", "")
    if direction == "cited-by":
        output.write(f"{identifier} is cited by")
    else:
        output.write(f"{identifier} cites")
    if payload.get("note"):
        output.write(f"  ({payload['note']})")
    output.write()

    papers = payload.get("papers", [])
    if not papers:
        output.write("  no related works found")
        return

    rows = []
    for index, paper in enumerate(papers, start=1):
        year = str(paper.get("published_date") or "")[:4]
        rows.append(
            [
                str(index),
                str(paper.get("citations") or 0),
                year,
                paper.get("title", ""),
            ]
        )
    output.table(rows, headers=["#", "cited", "year", "title"])

    shown = payload.get("count", 0)
    total = payload.get("total_available", 0)
    output.write()
    output.write(f"{shown} shown of {total} available")
    if payload.get("truncated"):
        output.write(
            f"  stopped early: {payload.get('stop_reason')} "
            f"(raise --max-requests or --limit for more)"
        )


def _render_watch_list(payload: dict, output: Output) -> None:
    watches = payload.get("watches", [])
    if not watches:
        output.write("no saved topics")
        return
    rows = [
        [
            watch["topic"],
            ",".join(watch.get("sources") or []) or "all",
            watch.get("last_checked") or "never",
        ]
        for watch in watches
    ]
    output.table(rows, headers=["topic", "sources", "last checked"])


def _render_watch_add(payload: dict, output: Output) -> None:
    watch = payload.get("watch", {})
    output.write(f"watching {watch.get('topic')!r}")
    if watch.get("sources"):
        output.write(f"  sources: {', '.join(watch['sources'])}")


def _render_watch_remove(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return
    output.write(f"removed {payload.get('removed')!r}")


def _render_watch_check(payload: dict, output: Output) -> None:
    if "error" in payload:
        output.error(payload["error"])
        return
    results = payload.get("results", [])
    if not results:
        output.write("no saved topics to check")
        return
    for result in results:
        output.write(f"{result['topic']}: {result['new']} new of {result['total']}")
        for name, reason in (result.get("errors") or {}).items():
            output.warn(f"{name}: {reason}")
        for paper in result.get("papers", []):
            output.write(f"  - {paper.get('title', '')}")


def _render_store_stats(payload: dict, output: Output) -> None:
    output.kv(
        [
            ("root", payload.get("root")),
            ("objects", payload.get("objects")),
            ("size", payload.get("human")),
        ]
    )
    for kind, count in sorted((payload.get("by_kind") or {}).items()):
        output.write(f"  {kind}: {count}")


def _render_store_gc(payload: dict, output: Output) -> None:
    if payload.get("dry_run"):
        output.write("dry run (pass --yes to delete)")
    output.kv(
        [
            ("referenced objects", payload.get("referenced")),
            ("orphans", payload.get("orphans")),
            ("removed", payload.get("removed")),
            ("reclaimable", payload.get("human")),
        ]
    )


def _render_config_list(payload: dict, output: Output) -> None:
    output.write(payload.get("path", ""))
    values = payload.get("values") or {}
    if not values:
        output.write()
        output.write("no values configured")
    else:
        output.write()
        output.kv(sorted(values.items()))
    output.write()
    output.write("known keys:")
    for key, description in sorted((payload.get("known") or {}).items()):
        output.write(f"  {key:20} {description}")


def _render_config_get(payload: dict, output: Output) -> None:
    if payload.get("value") is None:
        output.write(f"{payload.get('key')} is not set")
        return
    output.write(str(payload["value"]))


def _render_config_set(payload: dict, output: Output) -> None:
    output.write(f"{payload.get('key')} = {payload.get('value')}")
    output.write(f"  saved to {payload.get('path')}")


def _render_config_unset(payload: dict, output: Output) -> None:
    if payload.get("removed"):
        output.write(f"removed {payload.get('key')}")
    else:
        output.write(f"{payload.get('key')} was not set")


def _render_config_path(payload: dict, output: Output) -> None:
    output.write(payload.get("path", ""))


def _render_default(payload: Any, output: Output) -> None:
    if isinstance(payload, dict):
        if "error" in payload:
            output.error(payload["error"])
            return
        output.kv(
            (key, value)
            for key, value in payload.items()
            if not isinstance(value, (list, dict))
        )
    elif payload is not None:
        output.write(str(payload))


_RENDERERS = {
    "search": _render_search,
    "search-batch": _render_search_batch,
    "sources": _render_sources,
    "fetch": _render_fetch,
    "tex": _render_tex,
    "tex-files": _render_tex_files,
    "tex-extract": _render_tex_extract,
    "tex-render": _render_tex_render,
    "html": _render_html,
    "html-table": _render_html_table,
    "html-files": _render_html_files,
    "html-raw": _render_html_raw,
    "resolve": _render_resolve,
    "graph": _render_graph,
    "watch-list": _render_watch_list,
    "watch-add": _render_watch_add,
    "watch-remove": _render_watch_remove,
    "watch-check": _render_watch_check,
    "store-stats": _render_store_stats,
    "store-gc": _render_store_gc,
    "config-list": _render_config_list,
    "config-get": _render_config_get,
    "config-set": _render_config_set,
    "config-unset": _render_config_unset,
    "config-path": _render_config_path,
}


def _short_authors(authors: list[str]) -> str:
    if not authors:
        return "-"
    if len(authors) == 1:
        return authors[0].split()[-1][:12]
    return authors[0].split()[-1][:12] + " et al."


__all__ = ["render"]
