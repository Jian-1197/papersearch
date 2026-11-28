"""Rendering. The only place that decides what a user sees.

Three formats, one rule: **the data is built first, then formatted**. A command
handler returns plain dicts, and the renderer turns them into a table, JSON or
text. That ordering is what makes '--json' honest -- it cannot accidentally
contain a formatted table, because nothing formats until after the choice is
made.

Exit codes are part of the contract:

    0  success (including "searched fine, found nothing")
    1  usage error (bad flag, unknown source)
    2  not found (the requested paper or artifact does not exist)

The distinction between 1 and 2 matters in scripts: 'paperx read X' returning 2
means "no such paper", which is different from "you typed the command wrong".
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from typing import Any, Iterable, Sequence

EXIT_OK = 0
EXIT_USAGE = 1
EXIT_NOT_FOUND = 2
#: Partial success: the command ran, but some requested sources failed.
#: Distinct from 1/2 so scripts can branch "retry later" without treating a
#: hard error and a partially successful run alike.
EXIT_PARTIAL = 3

#: Terminal width used when not attached to a tty (pipes, CI).
DEFAULT_WIDTH = 100


class Output:
    """Writes results in the selected format."""

    __slots__ = ("fmt", "stream", "colour")

    def __init__(self, fmt: str = "table", stream: Any = None, colour: bool | None = None) -> None:
        self.fmt = fmt
        self.stream = stream or sys.stdout
        self.colour = _supports_colour(self.stream) if colour is None else colour

    # -- primitives -------------------------------------------------------

    def write(self, text: str = "") -> None:
        print(text, file=self.stream)

    def json(self, payload: Any) -> None:
        """Emit machine-readable output. Always valid JSON, always one object."""
        json.dump(payload, self.stream, ensure_ascii=False, indent=2, default=str)
        self.stream.write("\n")

    def error(self, message: str) -> None:
        prefix = "error: " if not self.colour else "\x1b[31merror:\x1b[0m "
        print(prefix + message, file=sys.stderr)

    def warn(self, message: str) -> None:
        print(f"warning: {message}", file=sys.stderr)

    # -- tables -----------------------------------------------------------

    def table(
        self,
        rows: Iterable[Sequence[str]],
        headers: Sequence[str] | None = None,
        *,
        truncate_last: bool = True,
    ) -> None:
        """Fixed-width table, optionally truncating the last column to terminal width."""
        materialised = [[str(cell) for cell in row] for row in rows]
        if headers:
            materialised.insert(0, [str(h) for h in headers])
        if not materialised:
            return

        columns = max(len(row) for row in materialised)
        widths = [0] * columns
        for row in materialised:
            for index, cell in enumerate(row):
                widths[index] = max(widths[index], len(cell))

        # Give the last column whatever space is left rather than truncating it
        # to death: it is usually the title, the one field worth reading.
        # Callers printing fetchable URLs pass truncate_last=False so links stay intact.
        if truncate_last:
            available = _terminal_width(self.stream)
            overhead = 2 * (columns - 1)
            budget = max(20, available - overhead)
            fixed = sum(widths[:-1])
            if columns > 1 and fixed + widths[-1] > budget:
                widths[-1] = max(20, budget - fixed)

        for index, row in enumerate(materialised):
            cells = []
            for column, cell in enumerate(row):
                if truncate_last and column == len(row) - 1 and len(cell) > widths[column]:
                    cell = cell[: max(0, widths[column] - 1)] + "\u2026"
                cells.append(cell.ljust(widths[column]) if column < len(row) - 1 else cell)
            self.write("  ".join(cells).rstrip())
            if headers and index == 0:
                self.write("  ".join("-" * width for width in widths[:-1]) + "  " + "-" * widths[-1])

    def kv(self, pairs: Iterable[tuple[str, Any]], indent: str = "") -> None:
        """Aligned key/value block."""
        materialised = [(str(key), "" if value is None else str(value)) for key, value in pairs]
        if not materialised:
            return
        width = max(len(key) for key, _ in materialised)
        for key, value in materialised:
            self.write(f"{indent}{key.ljust(width)}  {value}")

    def heading(self, text: str) -> None:
        self.write()
        self.write(text if not self.colour else f"\x1b[1m{text}\x1b[0m")


def _terminal_width(stream: Any) -> int:
    """Width of the terminal, falling back to a pipe-friendly default."""
    try:
        return max(40, shutil.get_terminal_size((DEFAULT_WIDTH, 24)).columns)
    except (OSError, ValueError):  # pragma: no cover - unusual streams
        return DEFAULT_WIDTH


def _supports_colour(stream: Any) -> bool:
    """Colour only when attached to a terminal and not disabled by the env."""
    if os.environ.get("NO_COLOR") or os.environ.get("PAPERX_NO_COLOR"):
        return False
    return bool(getattr(stream, "isatty", lambda: False)())


def truncate(text: str, limit: int) -> str:
    """Collapse whitespace and cut to 'limit' characters."""
    if not text:
        return ""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: max(0, limit - 1)] + "\u2026"


# -- field projection ------------------------------------------------------

#: Field names that are meaningful in a projection, in a sensible print order.
PAPER_FIELDS = (
    "title",
    "authors",
    "year",
    "venue",
    "doi",
    "paper_id",
    "source",
    "published_date",
    "citations",
    "pdf_url",
    "url",
    "abstract",
    "categories",
    "keywords",
)

#: Fields computed at projection time rather than stored on the record.
#: 'year' is here because it is the one thing people consistently want and
#: the only way to get it from 'published_date' is a substring they should not
#: have to write.
DERIVED_FIELDS = {
    "year": lambda record: str(record.get("published_date") or "")[:4] or None,
}


def parse_fields(spec: str | None) -> tuple[str, ...]:
    """Turn '--fields title,doi' into a validated tuple.

    Unknown names are rejected rather than silently ignored: a typo that
    produces an empty column is much harder to notice than an error.
    """
    if not spec:
        return ()
    names = [part.strip() for part in spec.replace(" ", ",").split(",") if part.strip()]
    if not names:
        return ()
    lowered = tuple(name.lower() for name in names)
    unknown = [name for name in lowered if name not in PAPER_FIELDS]
    if unknown:
        raise ValueError(
            f"unknown field(s): {', '.join(unknown)}; "
            f"available: {', '.join(PAPER_FIELDS)}"
        )
    return lowered


def project(record: dict, fields: tuple[str, ...]) -> dict:
    """Keep only the requested fields, in the requested order.

    'authors' is left as a list so a consumer can still use it structurally;
    the table renderer is what flattens it for display.
    """
    if not fields:
        return record
    out: dict = {}
    for name in fields:
        derive = DERIVED_FIELDS.get(name)
        out[name] = derive(record) if derive is not None else record.get(name)
    return out


def project_many(records: list[dict], fields: tuple[str, ...]) -> list[dict]:
    if not fields:
        return records
    return [project(record, fields) for record in records]


def cell(value: Any) -> str:
    """Render one field for a table cell."""
    if value is None or value == "":
        return "-"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value) if value else "-"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items()) or "-"
    return str(value)
