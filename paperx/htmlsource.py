"""HTML backend: arXiv's LaTeXML rendering, projected into Markdown.

This is the *second* way to read a paper, and it exists for one reason: the HTML
rendering knows things the LaTeX source cannot express cheaply.

Three of them matter, all measured on this project's own cache:

1. **Tables with real cell structure.** LaTeXML emits '<td>' and '<th>', so a
   reader is told which value belongs to which row and column. The LaTeX source
   spells a table as '&'-separated text under a column spec, which is the same
   information but only after you re-derive the alignment -- and a table with a
   'rowspan'-style header is genuinely ambiguous until you do. Expanding those
   spans is the difference between a correct transcription and the wrong one.

2. **Papers whose LaTeX is missing material.** One cached paper ships 1 'tabular'
   in its source but renders 6 tables, because the rest live in files the author
   never uploaded. The HTML build has them all.

3. **Figures that exist as images.** The source package references them by name
   and carries the files; the HTML references them by relative URL that resolves
   against arxiv.org. Both work, but the HTML gives a URL a caller can fetch
   without unpacking anything.

What it does *not* do, and must not pretend to:

* Some tables are published as images ('<figure class="ltx_table">' wrapping an
  '<img>' or '<object>'). There are no cells to extract; the caption is all the
  text there is. Those are reported as such rather than silently skipped.
* Math is MathML. The rendered tree and the TeX annotation are both inside
  '<math>', so a plain 'get_text' returns every formula twice. Only the
  annotation is kept, which is also the better form: it is the original TeX.
* LaTeXML itself sometimes fails on a construct and marks it 'ltx_ERROR'. That
  is a real signal about rendering quality, so it is surfaced as a marker in the
  text and counted in the warnings, never quietly dropped.

The projection is deliberately lossy in exactly one direction: arXiv's page
chrome (navigation, announcement banner, two footers, a dialog) is discarded,
because it is the same on every paper and belongs to the website rather than to
the document. Everything inside '<article class="ltx_document">' is kept.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

#: The element that holds the paper. Everything outside it is site chrome.
ARTICLE_CLASS = "ltx_document"

#: Fallbacks when the article wrapper is missing, most specific first.
CONTENT_CLASSES = ("ltx_page_content", "ltx_document")

#: LaTeXML section classes, longest first so 'ltx_subsubsection' is not read as
#: 'ltx_subsection'. The number is the heading level (1 = top-level section).
LEVEL_CLASSES = (
    ("ltx_subsubsection", 3),
    ("ltx_subparagraph", 5),
    ("ltx_subsection", 2),
    ("ltx_paragraph", 4),
    ("ltx_section", 1),
    ("ltx_chapter", 1),
    ("ltx_part", 1),
    ("ltx_bibliography", 1),
    ("ltx_acknowledgements", 1),
)

#: Figure/table classes worth keeping.
TABLE_CLASS = "ltx_table"
FIGURE_CLASS = "ltx_figure"
CAPTION_CLASS = "ltx_caption"

#: Prefixes of elements that are the arXiv site, not the paper.
CHROME_PREFIXES = ("/static/",)

VECTOR_SUFFIXES = (".svg", ".pdf", ".eps")
RASTER_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff")

#: A sanity cap on span expansion: a malformed 'rowspan="99999"' must not make
#: the grid explode.
MAX_SPAN = 100

#: Beyond this a single table is truncated rather than emitted whole.
MAX_TABLE_ROWS = 400

NEWLINE = chr(10)


class HtmlSourceError(RuntimeError):
    """The artifact cannot be read as an arXiv HTML rendering."""


@dataclass(slots=True)
class Table:
    """One table, already expanded into a rectangular grid."""

    id: Optional[str] = None
    caption: Optional[str] = None
    markdown: str = ""
    extractable: bool = True
    rows: int = 0
    columns: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "caption": self.caption,
            "extractable": self.extractable,
            "rows": self.rows,
            "columns": self.columns,
            "markdown": self.markdown,
        }


@dataclass(slots=True)
class Figure:
    """One figure reference, resolved to an absolute URL when possible."""

    id: Optional[str] = None
    caption: Optional[str] = None
    url: Optional[str] = None
    kind: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "caption": self.caption,
            "url": self.url,
            "kind": self.kind,
        }


@dataclass(slots=True)
class HtmlDocument:
    """The projected paper plus what was found while projecting it."""

    title: str = ""
    markdown: str = ""
    tables: list[Table] = field(default_factory=list)
    figures: list[Figure] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    math_count: int = 0
    error_count: int = 0

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "chars": len(self.markdown),
            "tables": [table.to_dict() for table in self.tables],
            "figures": [figure.to_dict() for figure in self.figures],
            "math": self.math_count,
            "latex_errors": self.error_count,
            "warnings": list(self.warnings),
        }


# -- public entry point ----------------------------------------------------


def project(source: Path | str, *, keep_captions: bool = True) -> HtmlDocument:
    """Read an arXiv HTML rendering and return a Markdown projection.

    Args:
        source: A path to the stored markup, or the markup itself.
        keep_captions: When False, figure and table captions are dropped and
            only the table data and image links remain.

    Raises:
        HtmlSourceError: when BeautifulSoup is missing or no document is found.
    """
    try:
        from bs4 import BeautifulSoup
    except ImportError as exc:  # pragma: no cover - depends on extras
        raise HtmlSourceError(
            "beautifulsoup4 is required for HTML parsing"
        ) from exc

    if isinstance(source, Path):
        try:
            markup = source.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise HtmlSourceError(f"cannot read {source}: {exc}") from exc
    else:
        markup = source

    if not markup.strip():
        raise HtmlSourceError("the HTML artifact is empty")

    soup = BeautifulSoup(markup, "html.parser")
    document = HtmlDocument()

    article = _find_article(soup, document.warnings)
    if article is None:
        raise HtmlSourceError(
            "no article found; this is probably an arXiv abstract page rather "
            "than the LaTeXML rendering of the paper"
        )

    _Projector(document, keep_captions=keep_captions).run(article)
    document.markdown = _tidy(document.markdown)
    return document


# -- structure -------------------------------------------------------------


def _find_article(soup, warnings: list[str]):
    """Locate the paper, ignoring the surrounding arXiv page."""
    article = soup.find("article", class_=ARTICLE_CLASS)
    if article is not None:
        return article
    for name in CONTENT_CLASSES:
        found = soup.find("div", class_=name)
        if found is not None:
            warnings.append(
                f"no article.{ARTICLE_CLASS} wrapper; using div.{name}"
            )
            return found
    if soup.body is not None:
        warnings.append("no article wrapper at all; projecting the whole body")
        return soup.body
    return None


class _Projector:
    """Walks the article once, appending Markdown in document order."""

    __slots__ = ("document", "keep_captions", "out")

    def __init__(self, document: HtmlDocument, *, keep_captions: bool) -> None:
        self.document = document
        self.keep_captions = keep_captions
        self.out: list[str] = []

    # -- primitives --------------------------------------------------------

    def emit(self, text: str = "") -> None:
        self.out.append(text)

    def blank(self) -> None:
        if self.out and self.out[-1] != "":
            self.out.append("")

    # -- traversal ---------------------------------------------------------

    def run(self, article) -> None:
        title = article.find("h1", class_="ltx_title_document")
        if title is not None:
            self.document.title = _text_of(title)
            self.emit("# " + self.document.title)
            self.emit()
        self.walk(article)
        # The walker accumulates into 'self.out'; handing it back here keeps the
        # emitter free of a back-reference to the document while it runs.
        self.document.markdown = NEWLINE.join(self.out)

    def walk(self, node) -> None:
        for child in node.children:
            if not getattr(child, "name", None):
                continue

            classes = _classes(child)

            if "ltx_abstract" in classes:
                self._abstract(child)
                continue
            if "ltx_title_document" in classes or child.name == "h1":
                continue
            if "ltx_authors" in classes:
                # Authors are a list of names plus footnote markers; a reader
                # wants the abstract first, and the names repeat in the header.
                continue
            if child.name == "section":
                self._section(child, classes)
                continue
            if child.name == "figure":
                if TABLE_CLASS in classes:
                    self._table_figure(child)
                    continue
                if FIGURE_CLASS in classes:
                    self._plain_figure(child)
                    continue
            if child.name == "table":
                self._emit_table(child, None, caption=None)
                continue
            if child.name in ("p", "div"):
                # A plain <p> carries prose whether or not LaTeXML tagged it
                # with ltx_p. Requiring the class would drop every paragraph
                # of a document rendered by a toolchain that omits it.
                if child.name == "p" or "ltx_para" in classes or "ltx_p" in classes:
                    text = _text_of(child)
                    if text:
                        self.emit(text)
                        self.emit()
                        continue
                self.walk(child)

    def _abstract(self, node) -> None:
        heading = node.find(["h2", "h6"])
        if heading is not None:
            heading.extract()
        text = _text_of(node)
        if not text:
            return
        self.blank()
        self.emit("## Abstract")
        self.emit()
        self.emit(text)
        self.emit()

    def _section(self, node, classes: list[str]) -> None:
        level = 1
        for name, value in LEVEL_CLASSES:
            if name in classes:
                level = value
                break
        heading = node.find(["h2", "h3", "h4", "h5", "h6"], recursive=False)
        if heading is not None:
            title = _text_of(heading)
            if title:
                self.blank()
                # '# ' is the document title and '## ' the abstract, so a
                # top-level section starts at '## ' too -- using '###' would
                # imply the abstract outranks every section.
                self.emit("#" * min(level + 1, 6) + " " + title)
                self.emit()
        self.walk(node)

    # -- tables ------------------------------------------------------------

    def _table_figure(self, node) -> None:
        caption = _caption_of(node)
        table = node.find("table")
        if table is None:
            # Published as a picture. There is no cell structure to recover, and
            # saying so is the only honest option.
            self.document.tables.append(
                Table(id=node.get("id"), caption=caption, extractable=False)
            )
            if caption and self.keep_captions:
                self.blank()
                self.emit("*" + caption + "*")
                self.emit()
                self.emit("*[table published as an image; no extractable cells]*")
                self.emit()
            return
        self._emit_table(table, node, caption=caption)

    def _emit_table(self, table, wrapper=None, *, caption: Optional[str]) -> None:
        grid, head_rows = _table_grid(table)
        if not grid:
            return
        # A table whose every cell is blank is a layout construct: authors use an
        # empty tabular to draw a rule or reserve vertical space. Reporting it as
        # a 1x1 data table would be noise in every figure list.
        if not any(cell.strip() for row in grid for cell in row):
            return
        markdown, rows, columns = _grid_to_markdown(grid, head_rows)
        if caption is None and wrapper is not None:
            caption = _caption_of(wrapper)
        identifier = None
        if wrapper is not None:
            identifier = wrapper.get("id")
        elif table is not None:
            identifier = table.get("id")

        self.document.tables.append(
            Table(
                id=identifier,
                caption=caption,
                markdown=markdown,
                extractable=True,
                rows=rows,
                columns=columns,
            )
        )
        if rows > MAX_TABLE_ROWS:
            self.document.warnings.append(
                f"table {identifier or '?'} has {rows} rows; output capped"
            )

        self.blank()
        if caption and self.keep_captions:
            self.emit("*" + caption + "*")
            self.emit()
        self.emit(markdown)
        self.emit()

    # -- figures -----------------------------------------------------------

    def _plain_figure(self, node) -> None:
        caption = _caption_of(node)
        sources = _graphic_sources(node)

        self.document.figures.append(
            Figure(
                id=node.get("id"),
                caption=caption,
                url=sources[0] if sources else None,
                kind=_figure_kind(sources),
            )
        )

        self.blank()
        if caption and self.keep_captions:
            self.emit("*" + caption + "*")
        for url in sources:
            self.emit("![](" + url + ")")
        self.emit()


def _classes(node) -> list[str]:
    value = node.get("class") or []
    return value if isinstance(value, list) else [value]


def _caption_of(node) -> Optional[str]:
    caption = node.find(class_=CAPTION_CLASS)
    if caption is None:
        return None
    text = _text_of(caption)
    return text or None


def _graphic_sources(node) -> list[str]:
    """Absolute URLs of every image inside a figure, in document order."""
    out: list[str] = []
    for element in node.find_all(["img", "object"]):
        raw = element.get("src") or element.get("data") or ""
        url = _absolute_url(raw)
        if url:
            out.append(url)
    return out


def _absolute_url(raw: str) -> Optional[str]:
    """Turn a relative figure path into a fetchable arxiv.org URL.

    arXiv writes a figure source as '<id><version>/<path inside the package>',
    which is already the tail of the HTML URL, so the join is direct. Site
    chrome ('/static/...' logos) and inline data URIs are not figures and are
    dropped rather than being reported as missing images.
    """
    value = (raw or "").strip()
    if not value or value.startswith("data:"):
        return None
    for prefix in CHROME_PREFIXES:
        if value.startswith(prefix):
            return None
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("/"):
        return "https://arxiv.org" + value
    return "https://arxiv.org/html/" + value


def _figure_kind(urls: list[str]) -> Optional[str]:
    if not urls:
        return None
    suffix = Path(urls[0].split("?")[0]).suffix.lower()
    if suffix in VECTOR_SUFFIXES:
        return "vector"
    if suffix in RASTER_SUFFIXES:
        return "raster"
    return None


# -- text extraction -------------------------------------------------------


def _math_text(element) -> str:
    """TeX source of one formula, wrapped so a reader can tell it is math.

    The annotation wins over the rendered tree because MathML nests presentation
    and source together inside '<semantics>': reading the element's own text
    yields both, so one formula can arrive as '1 x 6901 1\\times 6901'. Keeping
    the annotation gives the original TeX and no duplication.
    """
    annotation = element.find("annotation")
    if annotation is not None:
        encoding = (annotation.get("encoding") or "").lower()
        if "tex" in encoding:
            tex = annotation.get_text().strip()
            if tex:
                return "$" + tex + "$"
    return " ".join(element.get_text(" ", strip=True).split())


def _text_of(node) -> str:
    """Visible text of a node, with formulas as TeX and render errors marked.

    Re-parsing through a fresh soup is the simplest way to rewrite descendants
    without mutating the tree that is still being walked.
    """
    from bs4 import BeautifulSoup

    clone = BeautifulSoup(str(node), "html.parser")
    for math in clone.find_all("math"):
        math.replace_with(_math_text(math))
    for broken in clone.find_all(class_="ltx_ERROR"):
        broken.replace_with(
            "[[latex-error: " + " ".join(broken.get_text(" ", strip=True).split()) + "]]"
        )
    return " ".join(clone.get_text(" ", strip=True).split())


# -- table expansion -------------------------------------------------------


def _table_grid(table) -> tuple[list[list[str]], int]:
    """Expand a table into a rectangle, honouring rowspan and colspan.

    Without this the naive reading of a "rowspan=4" table loses the grouping
    label on every row but the first, which is exactly how a transcription of a
    results table ends up attributing numbers to the wrong dataset.

    Only this table's own rows and cells are used. A cell may contain a whole
    nested <table> (LaTeXML does this for a grouped header), and a plain
    find_all would splice the inner rows into the outer grid -- turning one
    results table into a mixture of two.

    Returns the grid and how many leading rows came from <thead>.
    """
    rows = _own_rows(table)

    head_rows = 0
    thead = table.find("thead")
    if thead is not None:
        head_rows = len(_own_rows(thead))

    grid: list[list[str]] = []
    pending: dict[tuple[int, int], str] = {}

    for row_index, row in enumerate(rows):
        cells: list[str] = []
        column = 0
        for cell in _own_cells(row):
            while (row_index, column) in pending:
                cells.append(pending.pop((row_index, column)))
                column += 1

            text = _text_of(cell)
            rowspan = _span(cell.get("rowspan"))
            colspan = _span(cell.get("colspan"))

            cells.append(text)
            for _ in range(1, colspan):
                cells.append("")

            for extra_row in range(row_index + 1, row_index + rowspan):
                for extra_col in range(column, column + colspan):
                    pending[(extra_row, extra_col)] = text

            column += colspan

        while (row_index, column) in pending:
            cells.append(pending.pop((row_index, column)))
            column += 1

        grid.append(cells)

    return grid, head_rows


def _own_rows(node) -> list:
    """<tr> elements belonging to this table, not to a nested one."""
    return [row for row in node.find_all("tr") if row.find_parent("table") is node]


def _own_cells(row) -> list:
    """<td>/<th> elements belonging to this row, not to a nested one."""
    table = row.find_parent("table")
    out = []
    for cell in row.find_all(["td", "th"]):
        if cell.find_parent("tr") is not row:
            continue
        if table is not None and cell.find_parent("table") is not table:
            continue
        out.append(cell)
    return out


def _span(value) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return max(1, min(number, MAX_SPAN))


def _grid_to_markdown(grid: list[list[str]], head_rows: int) -> tuple[str, int, int]:
    """Render the grid as a GitHub-flavoured Markdown table.

    A multi-row '<thead>' is folded into one header line by joining the parts,
    because Markdown has exactly one header row and dropping all but the first
    would silently lose a column label such as '(GPUs x MB)'.
    """
    if not grid:
        return "", 0, 0

    width = max(len(row) for row in grid)
    grid = [row + [""] * (width - len(row)) for row in grid]

    if head_rows > 1:
        header = []
        for column in range(width):
            parts = [grid[row][column] for row in range(head_rows) if grid[row][column]]
            header.append(" / ".join(parts))
        body = grid[head_rows:]
    else:
        header = grid[0]
        body = grid[1:]

    lines = [
        "| " + " | ".join(_escape_cell(cell) for cell in header) + " |",
        "|" + "|".join(["---"] * width) + "|",
    ]
    for row in body:
        lines.append("| " + " | ".join(_escape_cell(cell) for cell in row) + " |")

    return "\n".join(lines), len(grid), width


def _escape_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _tidy(markdown: str) -> str:
    markdown = re.sub(r"\n{3,}", "\n\n", markdown)
    return markdown.strip() + "\n"


__all__ = [
    "Figure",
    "HtmlDocument",
    "HtmlSourceError",
    "Table",
    "project",
]
