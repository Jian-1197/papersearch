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
    urls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "caption": self.caption,
            "extractable": self.extractable,
            "rows": self.rows,
            "columns": self.columns,
            "markdown": self.markdown,
        }
        if self.urls:
            data["urls"] = list(self.urls)
        return data


@dataclass(slots=True)
class Figure:
    """One figure reference, resolved to absolute URLs when possible."""

    id: Optional[str] = None
    caption: Optional[str] = None
    url: Optional[str] = None
    urls: list[str] = field(default_factory=list)
    kind: Optional[str] = None
    inline_svg: int = 0
    panels: list[Figure] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "caption": self.caption,
            "url": self.url,
            "urls": list(self.urls),
            "kind": self.kind,
        }
        if self.inline_svg:
            data["inline_svg"] = self.inline_svg
        if self.panels:
            data["panels"] = [
                {"index": index, **panel.to_dict()} for index, panel in enumerate(self.panels, 1)
            ]
        return data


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
        self.document.math_count = len(article.find_all("math"))
        self.document.error_count = len(article.find_all(class_="ltx_ERROR"))
        if self.document.error_count > 0:
            self.document.warnings.append(
                f"LaTeXML reported {self.document.error_count} rendering error(s) "
                "(marked [[latex-error: ...]])"
            )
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
                self._float_figure(child)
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

    def _table_figure(self, node, *, outer_caption: Optional[str] = None) -> None:
        captions = _owned_captions(node)
        shared = captions[0] if len(captions) == 1 else None
        caption = _combine_captions(outer_caption, shared)

        # LaTeX subtables render as nested <figure class="ltx_table"> inside an
        # outer <figure class="ltx_table">. Emit each subtable with its own id
        # and caption rather than dropping everything after the first table.
        subtables = [
            sub
            for sub in node.find_all("figure", class_=TABLE_CLASS)
            if sub.find_parent("figure") is node
        ]
        emitted_subtables = False
        for sub in subtables:
            self._table_figure(sub, outer_caption=caption)
            emitted_subtables = True

        # Find all top-level table containers directly owned by this figure
        # (both HTML <table> and LaTeXML CSS tables like <span class="ltx_tabular">
        # produced by \resizebox / \adjustbox). Pure image-wrapper tables (e.g. a
        # 1x1 <table> holding only an <img> or inline <svg>) are excluded so they
        # fall through to the honest extractable=False image-table path with their
        # URLs preserved.
        tables = [
            tbl
            for tbl in _top_level_tables(node)
            if tbl.find_parent("figure") is node and not _is_image_only_table(tbl)
        ]
        # LaTeXML can put independently numbered tables (e.g. ResNet Tables
        # 4 and 5) in one float. Captions may precede or follow their tables.
        paired = len(captions) > 1 and len(captions) == len(tables)
        if len(captions) > 1 and not paired:
            self.document.warnings.append(
                f"table {node.get('id') or '?'}: cannot pair {len(captions)} captions "
                f"with {len(tables)} tables; check the original HTML"
            )
            if self.keep_captions:
                for text in captions:
                    if text:
                        self.emit(f"*{text}*")
                self.emit()
        notes = _table_notes(node, caption)
        emitted_direct = False
        if tables:
            fig_id = node.get("id")
            multi = len(tables) > 1
            for idx, tbl in enumerate(tables, start=1):
                table_caption = _combine_captions(outer_caption, captions[idx - 1]) if paired else caption
                sub_id = (
                    (tbl.get("id") or (f"{fig_id}.{idx}" if fig_id else None))
                    if multi
                    else fig_id
                )
                if self._emit_table(
                    tbl,
                    node,
                    caption=table_caption,
                    identifier=sub_id,
                    emit_caption=paired or not emitted_direct,
                ):
                    emitted_direct = True

        if emitted_subtables or emitted_direct:
            if notes:
                suffix = "\n\n".join(notes)
                if self.document.tables:
                    last_tbl = self.document.tables[-1]
                    last_tbl.markdown = (
                        (last_tbl.markdown + "\n\n" + suffix)
                        if last_tbl.markdown
                        else suffix
                    )
                self.blank()
                for note in notes:
                    self.emit(note)
                    self.emit()
            return

        # Published as a picture (or empty wrapper without tabular structure).
        # There is no cell structure to recover; report it explicitly and keep
        # any image URLs and standalone notes so a caller can inspect them.
        table_sources = _graphic_sources(node)
        self.document.tables.append(
            Table(
                id=node.get("id"),
                caption=caption,
                markdown="\n\n".join(notes) if notes else "",
                extractable=False,
                urls=table_sources,
            )
        )
        if self.keep_captions or caption is None or table_sources or notes:
            self.blank()
            if caption and self.keep_captions:
                self.emit("*" + caption + "*")
                self.emit()
            self.emit("*[table published as an image; no extractable cells]*")
            for url in table_sources:
                self.emit("![](" + url + ")")
            for note in notes:
                self.emit()
                self.emit(note)
            self.emit()

    def _emit_table(
        self,
        table,
        wrapper=None,
        *,
        caption: Optional[str],
        identifier: Optional[str] = None,
        emit_caption: bool = True,
        notes: Optional[list[str]] = None,
    ) -> bool:
        grid, header_grid, head_rows = _table_grid(table)
        if not grid:
            return False
        # A table whose every cell is blank is a layout construct: authors use an
        # empty tabular to draw a rule or reserve vertical space. Reporting it as
        # a 1x1 data table would be noise in every figure list.
        if not any(cell.strip() for row in grid for cell in row):
            return False
        markdown, rows, columns = _grid_to_markdown(
            grid, header_grid, head_rows, max_rows=MAX_TABLE_ROWS
        )
        if notes:
            markdown = markdown + "\n\n" + "\n\n".join(notes)
        if identifier is None:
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
                f"table {identifier or '?'} has {rows} rows; "
                f"output capped at {MAX_TABLE_ROWS}"
            )

        self.blank()
        if emit_caption and caption and self.keep_captions:
            self.emit("*" + caption + "*")
            self.emit()
        self.emit(markdown)
        self.emit()
        return True

    # -- figures -----------------------------------------------------------

    def _plain_figure(self, node) -> None:
        figure = _figure_details(node)
        figure.panels = _figure_panels(node)
        self.document.figures.append(figure)

        self.blank()
        if figure.caption and self.keep_captions:
            self.emit("*" + figure.caption + "*")
        for panel in figure.panels or [figure]:
            if panel is not figure and panel.caption and self.keep_captions:
                self.emit("*" + panel.caption + "*")
            for url in panel.urls:
                self.emit("![](" + url + ")")
            if not panel.urls and panel.inline_svg:
                self.emit(
                    f"*[inline SVG figure ({panel.inline_svg} diagram(s)); see PDF or --raw HTML]*"
                )
            elif panel.kind == "missing":
                self.emit("*[missing image in HTML rendering]*")
        self.emit()

        # Authors sometimes place a table inside \begin{figure} using
        # \captionof{table}{...}. LaTeXML emits either a nested
        # <figure class="ltx_table"> wrapping the table, or a sibling
        # <table class="ltx_tabular"> paired with a caption-only
        # <figure class="ltx_table">. Recover both instead of dropping them.
        nested_table_figs = [
            sub
            for sub in node.find_all("figure", class_=TABLE_CLASS)
            if sub.find_parent("figure") is node
        ]
        caption_only_figs = []
        for sub in nested_table_figs:
            if _top_level_tables(sub):
                self._table_figure(sub)
            else:
                caption_only_figs.append(sub)

        if caption_only_figs:
            direct_tables = [
                tbl
                for tbl in _top_level_tables(node)
                if tbl.find_parent("figure") is node and not _is_image_only_table(tbl)
            ]
            for idx, tbl in enumerate(direct_tables):
                if idx >= len(caption_only_figs):
                    break
                paired = caption_only_figs[idx]
                self._emit_table(
                    tbl,
                    paired,
                    caption=_caption_of(paired),
                )

    def _float_figure(self, node) -> None:
        """Render non-table, non-image floats such as Algorithm pseudocode blocks."""
        caption = _caption_of(node)
        listing_lines = node.find_all(class_="ltx_listingline")
        if listing_lines:
            self.blank()
            if caption and self.keep_captions:
                self.emit("*" + caption + "*")
                self.emit()
            self.emit("```text")
            for line in listing_lines:
                text = _text_of(line)
                if text:
                    self.emit(text)
            self.emit("```")
            self.emit()
            return

        # Fallback for any other custom <figure> float: emit caption + walk body.
        self.blank()
        if caption and self.keep_captions:
            self.emit("*" + caption + "*")
            self.emit()
        for child in node.children:
            if not getattr(child, "name", None):
                continue
            if CAPTION_CLASS in _classes(child):
                continue
            if child.name == "figcaption":
                continue
            if child.name in ("p", "div"):
                text = _text_of(child)
                if text:
                    self.emit(text)
                    self.emit()
                    continue
            self.walk(child)


def _classes(node) -> list[str]:
    value = node.get("class") or []
    return value if isinstance(value, list) else [value]


def _owned_captions(node) -> list[str]:
    """Captions in document order, excluding nested figures and caption markup."""
    captions = []
    for candidate in node.select(f"figcaption, .{CAPTION_CLASS}"):
        if candidate.find_parent("figure") is not node:
            continue
        if candidate.find_parent("figcaption") or candidate.find_parent(class_=CAPTION_CLASS):
            continue
        # Keep empty slots so that the next title cannot slide onto this table.
        captions.append(_text_of(candidate))
    return captions


def _caption_of(node) -> Optional[str]:
    captions = _owned_captions(node)
    return next((text for text in captions if text), None)


def _combine_captions(outer: Optional[str], inner: Optional[str]) -> Optional[str]:
    if outer and inner and outer != inner:
        return f"{outer} — {inner}"
    return inner or outer


def _inline_svg_count(node) -> int:
    """Count top-level inline <svg> drawings inside 'node' (e.g. TikZ/pgfplots)."""
    return sum(
        1 for svg in node.find_all("svg") if svg.find_parent("svg") is None
    )


def _figure_details(node) -> Figure:
    urls = _graphic_sources(node)
    svgs = _inline_svg_count(node)
    kind = _figure_kind(urls)
    if not kind and svgs:
        kind = "inline-svg"
    elif not urls and node.find(class_="ltx_missing_image"):
        kind = "missing"
    return Figure(
        id=node.get("id"),
        caption=_caption_of(node),
        url=urls[0] if urls else None,
        urls=urls,
        kind=kind,
        inline_svg=svgs,
    )


def _figure_panels(node) -> list[Figure]:
    """Keep named subfigures intact and interleave bare images in source order."""
    panels = []
    explicit = False
    for child in node.find_all(["figure", "img", "object", "svg"]):
        if child.find_parent("figure") is not node:
            continue
        if child.name == "figure":
            if FIGURE_CLASS in _classes(child):
                panels.append(_figure_details(child))
                explicit = True
            continue
        if child.name == "svg":
            if not child.find_parent("svg"):
                panels.append(Figure(id=child.get("id"), kind="inline-svg", inline_svg=1))
            continue
        url = _absolute_url(child.get("src") or child.get("data") or "")
        if url:
            panels.append(Figure(id=child.get("id"), url=url, urls=[url], kind=_figure_kind([url])))
        elif "ltx_missing_image" in _classes(child):
            panels.append(Figure(id=child.get("id"), kind="missing"))
    if explicit or (len(panels) > 1 and any(not panel.inline_svg for panel in panels)):
        return panels
    return []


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


def _table_notes(node, caption: Optional[str]) -> list[str]:
    """Extract standalone table footnotes/notes inside a table figure outside
    any tabular container or figcaption (e.g. '†: ...', '∗: p < 0.01 ...')."""
    notes: list[str] = []
    seen: set[str] = set()
    accepted_ids: set[int] = set()
    for el in node.find_all(["p", "div", "span"]):
        cls = _classes(el)
        if not (
            el.name == "p"
            or "ltx_p" in cls
            or "ltx_note" in cls
            or "ltx_footnote" in cls
        ):
            continue
        if el.find_parent("figure") is not node:
            continue
        if (
            el.find_parent("figcaption") is not None
            or CAPTION_CLASS in cls
            or any(CAPTION_CLASS in _classes(p) for p in el.parents if p is not node)
        ):
            continue
        if _enclosing_table(el) is not None:
            continue
        if el.find(_is_table_container) is not None or el.find("figure") is not None:
            continue
        if any(id(p) in accepted_ids for p in el.parents):
            continue
        text = _text_of(el)
        if text and text != caption and text not in seen:
            accepted_ids.add(id(el))
            seen.add(text)
            notes.append(text)
    return notes


def _is_bold_tag(tag) -> bool:
    name = getattr(tag, "name", None)
    if not name:
        return False
    if name in ("b", "strong"):
        return True
    return "ltx_font_bold" in _classes(tag)


def _is_underline_tag(tag) -> bool:
    name = getattr(tag, "name", None)
    if not name:
        return False
    if name == "u":
        return True
    classes = _classes(tag)
    if "ltx_underline" in classes or "ltx_framed_underline" in classes:
        return True
    style = (tag.get("style") or "").lower()
    return "text-decoration" in style and "underline" in style


def _wrap_lines_with(text: str, prefix: str, suffix: str) -> str:
    """Wrap each non-empty line in 'prefix...suffix', preserving line breaks."""
    out: list[str] = []
    for raw_line in text.splitlines():
        cleaned = " ".join(raw_line.split())
        if cleaned:
            out.append(f"{prefix}{cleaned}{suffix}")
    return "\n".join(out)


def _apply_inline_styles(
    root,
    *,
    preserve_bold: bool,
    preserve_underline: bool,
    root_bold: bool,
    root_underline: bool,
) -> None:
    """Wrap bold (**...**) and underline (<u>...</u>) tags post-order so both
    styles survive arbitrary nesting (e.g. <b><u>x</u></b> and <u><b>x</b></u>)."""
    if not (preserve_bold and not root_bold) and not (preserve_underline and not root_underline):
        return
    # Reversed pre-order visits every descendant strictly before its ancestors,
    # so inner styled spans are formatted into text before an outer span wraps them.
    for el in reversed(list(root.find_all(True))):
        if el.parent is None:
            continue
        want_bold = (
            preserve_bold
            and not root_bold
            and _is_bold_tag(el)
            and not any(_is_bold_tag(p) for p in el.parents if p is not root)
        )
        want_ul = (
            preserve_underline
            and not root_underline
            and _is_underline_tag(el)
            and not any(_is_underline_tag(p) for p in el.parents if p is not root)
        )
        if not want_bold and not want_ul:
            continue
        wrapped = el.get_text(" ")
        if want_bold:
            wrapped = _wrap_lines_with(wrapped, "**", "**")
        if want_ul:
            wrapped = _wrap_lines_with(wrapped, "<u>", "</u>")
        if wrapped:
            el.replace_with(wrapped)


def _cell_text(
    cell,
    *,
    preserve_bold: bool = False,
    preserve_underline: bool = False,
) -> str:
    """Extract text from a table cell, keeping nested-table rows / <br> as <br>
    and optionally preserving bold (**...**) and underline (<u>...</u>) markers
    for best / second-best values.
    """
    from bs4 import BeautifulSoup

    clone = BeautifulSoup(str(cell), "html.parser")
    root = clone.find(True)
    if root is None:
        return ""

    for math in clone.find_all("math"):
        math.replace_with(_math_text(math))
    for broken in clone.find_all(class_="ltx_ERROR"):
        broken.replace_with(
            "[[latex-error: " + " ".join(broken.get_text(" ", strip=True).split()) + "]]"
        )
    for element in clone.find_all(["img", "object"]):
        raw = element.get("src") or element.get("data") or ""
        url = _absolute_url(raw)
        if url:
            element.replace_with(f"![]({url})")

    root_bold = preserve_bold and _is_bold_tag(root)
    root_underline = preserve_underline and _is_underline_tag(root)

    # Convert nested tables inside cells (LaTeXML's representation of multi-line
    # tabular cells) into newline-separated lines so row-to-row alignment across
    # adjacent columns is preserved via <br> instead of smashed onto one line.
    nested_tables = [
        tbl
        for tbl in root.find_all(_is_table_container)
        if tbl is not root and _enclosing_table(tbl) is None
    ]
    for nested in nested_tables:
        in_bold = root_bold or any(_is_bold_tag(p) for p in nested.parents)
        in_underline = root_underline or any(_is_underline_tag(p) for p in nested.parents)
        row_lines: list[str] = []
        for inner_row in _own_rows(nested):
            parts: list[str] = []
            for inner_cell in _own_cells(inner_row, nested):
                part = _cell_text(
                    inner_cell,
                    preserve_bold=(preserve_bold and not in_bold),
                    preserve_underline=(preserve_underline and not in_underline),
                ).replace("<br>", "\n")
                if part:
                    parts.append(part)
            if parts:
                row_lines.append(" ".join(parts))
        nested.replace_with("\n".join(row_lines))

    for br in root.find_all("br"):
        br.replace_with("\n")

    _apply_inline_styles(
        root,
        preserve_bold=preserve_bold,
        preserve_underline=preserve_underline,
        root_bold=root_bold,
        root_underline=root_underline,
    )

    # Collapse spaces inside each logical line while preserving line breaks.
    raw_text = root.get_text(" ")
    lines = [" ".join(line.split()) for line in raw_text.splitlines()]
    lines = [line for line in lines if line]
    if root_bold:
        lines = [f"**{line}**" for line in lines]
    if root_underline:
        lines = [f"<u>{line}</u>" for line in lines]
    return "<br>".join(lines)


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

_NUMERIC_DATA_RE = re.compile(
    r"(?:\d+\.\d+|\d+\s*(?:\\pm|±)|\d+\s*%|\bO\s*\()"
)
_STANDALONE_BOOL_RE = re.compile(
    r"^\s*\$?\s*(?:[-–—✓✗✔✘×]|\\(?:surd|checkmark|times))\s*\$?\s*$"
)
_PURE_MEASUREMENT_RE = re.compile(
    r"^\s*\$?\s*[-+]?(?:\d+\.\d+(?:\s*(?:\\pm|±)\s*\d+(?:\.\d+)?)?|\d+(?:\.\d+)?\s*%)\s*\$?\s*$"
)
_PURE_INT_RE = re.compile(r"^\s*\$?\s*[-+]?\d[\d,]*\s*\$?\s*$")


def _is_table_container(node) -> bool:
    name = getattr(node, "name", None)
    if not name:
        return False
    if name == "table":
        return True
    return "ltx_tabular" in _classes(node)


def _is_image_only_table(table) -> bool:
    """True when a table container holds only graphic elements (<img>/<object>/<svg>)
    and no visible text or math (e.g. a 1x1 layout wrapper around a figure)."""
    if not _graphic_sources(table) and not _inline_svg_count(table):
        return False
    return not _text_of(table)


def _enclosing_table(node):
    """Nearest ancestor table container (<table> or .ltx_tabular), or None."""
    parent = getattr(node, "parent", None)
    while parent is not None:
        if _is_table_container(parent):
            return parent
        parent = getattr(parent, "parent", None)
    return None


def _top_level_tables(node) -> list:
    """All outermost table containers (<table> or .ltx_tabular) inside 'node'."""
    out = []
    for candidate in node.find_all(_is_table_container):
        if candidate.find_parent("svg") is not None:
            continue
        ancestor = _enclosing_table(candidate)
        if ancestor is not None and (ancestor is node or node in ancestor.parents):
            continue
        out.append(candidate)
    return out


def _is_row_element(node) -> bool:
    name = getattr(node, "name", None)
    if not name:
        return False
    return name == "tr" or "ltx_tr" in _classes(node)


def _is_cell_element(node) -> bool:
    name = getattr(node, "name", None)
    if not name:
        return False
    if name in ("td", "th"):
        return True
    classes = _classes(node)
    return "ltx_td" in classes or "ltx_th" in classes


def _enclosing_row(node):
    parent = getattr(node, "parent", None)
    while parent is not None:
        if _is_row_element(parent):
            return parent
        parent = getattr(parent, "parent", None)
    return None


def _in_tfoot(row, table) -> bool:
    parent = getattr(row, "parent", None)
    while parent is not None and parent is not table:
        if parent.name == "tfoot" or "ltx_tfoot" in _classes(parent):
            return True
        parent = getattr(parent, "parent", None)
    return False


def _own_rows(table, scope=None) -> list:
    """Row elements (<tr> or .ltx_tr) belonging to 'table', not to a nested one.

    When reading the full table (scope is None), any rows inside <tfoot> /
    .ltx_tfoot are ordered after <thead>/<tbody> rows even if the HTML placed
    <tfoot> before <tbody>.
    """
    root = table if scope is None else scope
    found = [
        row
        for row in root.find_all(_is_row_element)
        if _enclosing_table(row) is table
    ]
    if scope is None and any(_in_tfoot(r, table) for r in found):
        found.sort(key=lambda r: 1 if _in_tfoot(r, table) else 0)
    return found


def _own_cells(row, table=None) -> list:
    """Cell elements (<td>/<th> or .ltx_td/.ltx_th) belonging directly to 'row'."""
    owner = table if table is not None else _enclosing_table(row)
    out = []
    for cell in row.find_all(_is_cell_element):
        if _enclosing_row(cell) is not row:
            continue
        if owner is not None and _enclosing_table(cell) is not owner:
            continue
        out.append(cell)
    return out


def _cell_span(cell, attr: str) -> int:
    """Read rowspan/colspan from either HTML attribute or LaTeXML CSS class."""
    raw = cell.get(attr)
    if raw is not None:
        return _span(raw)
    prefix = f"ltx_{attr}_"
    for cls in _classes(cell):
        if cls.startswith(prefix):
            return _span(cls[len(prefix) :])
    return 1


def _looks_like_data_row(cells: list[str]) -> bool:
    """True when a row looks like numeric measurements rather than column labels."""
    non_empty = [c.strip() for c in cells if c.strip()]
    if not non_empty:
        return False
    numeric = sum(
        1
        for c in non_empty
        if _NUMERIC_DATA_RE.search(c) or _STANDALONE_BOOL_RE.match(c)
    )
    # A 2-column row of 'label | measurement' (e.g. 'nn-UNet | 0.965') is data.
    if len(non_empty) == 2 and _PURE_MEASUREMENT_RE.match(non_empty[1]):
        return True
    # Header unit rows like 'DSC (%)' / 'mIoU(%) $\uparrow$' contain '%' inside
    # parentheses rather than numbers; require actual digits/floats/measurements.
    return numeric >= max(2, (len(non_empty) + 1) // 2)


def _is_repeating_integer_data_row(row_cells: list[str], next_cells: list[str]) -> bool:
    """True when 'row_cells' is a pure-integer measurement row (e.g.
    'ResNet-50 | 25 | 4') followed by another row of the same integer shape,
    as opposed to integer class-id sub-headers ('| 1 | 2 | 3 |') above floats."""
    if len(row_cells) < 2 or not row_cells[0].strip():
        return False
    tail = [c.strip() for c in row_cells[1:] if c.strip()]
    next_tail = [c.strip() for c in next_cells[1:] if c.strip()]
    if len(tail) < 2 or len(next_tail) < 2:
        return False
    return all(_PURE_INT_RE.match(c) for c in tail) and all(
        _PURE_INT_RE.match(c) for c in next_tail
    )


def _find_thead(table):
    """Locate 'table''s own <thead> / .ltx_thead, ignoring nested tables."""
    for candidate in table.find_all(
        lambda tag: tag.name == "thead" or "ltx_thead" in _classes(tag)
    ):
        if _enclosing_table(candidate) is table:
            return candidate
    return None


def _row_top_border_state(row, table) -> tuple[bool, bool, bool]:
    """Return (has_heavy_top, has_any_top, has_full_top) for a table row."""
    cells = _own_cells(row, table)
    if not cells:
        return False, False, False
    heavy = False
    flags: list[bool] = []
    for c in cells:
        cls = _classes(c)
        if "ltx_border_tt" in cls:
            heavy = True
            flags.append(True)
        else:
            flags.append("ltx_border_t" in cls)
    return heavy, any(flags), all(flags)


def _is_full_width_banner(spans: list[tuple[int, int]]) -> bool:
    """True for a single-cell full-row section divider like <td colspan='N'>."""
    return len(spans) == 1 and spans[0][1] > 1


def _detect_head_rows(
    table,
    rows: list,
    row_spans: list[list[tuple[int, int]]],
    grid: list[list[str]],
) -> int:
    """Determine how many leading rows form the table's column header.

    Handles four patterns produced by LaTeXML across real arXiv papers:
    1. Explicit <thead> / .ltx_thead (with a guard against ltx_guessed_headers
       swallowing the first numeric data row).
    2. Multi-row headers in <tbody> where header rows carry rowspan>1 or
       group colspan>1 (iterated to a fixed point so 3+ level headers such as
       Dataset -> Method (rowspan=2, colspan=2) -> Metric are fully folded).
    3. Continuation header rows marked with ltx_th_column immediately after a
       header row (e.g. 'Sequential' / 'Operations').
    4. Booktabs multi-row headers where row 0 carries a top rule (ltx_border_tt),
       continuation header row(s) have no top border, and the first body row is
       separated by a full-width top rule (ltx_border_t).
    """
    total = len(rows)
    if total <= 1:
        return total

    thead = _find_thead(table)
    thead_rows = len(_own_rows(table, scope=thead)) if thead is not None else 0

    # Guard against LaTeXML's ltx_guessed_headers occasionally pulling the first
    # numeric data row into <thead> (beyond any rowspan originating earlier).
    if thead_rows > 1:
        span_reach = 1
        trimmed = 1
        for r_idx in range(min(thead_rows, total)):
            if r_idx > 0 and r_idx >= span_reach and _looks_like_data_row(grid[r_idx]):
                break
            trimmed = r_idx + 1
            for rs, _cs in row_spans[r_idx]:
                if rs > 1 and r_idx + rs < total:
                    span_reach = max(span_reach, r_idx + rs)
        thead_rows = trimmed

    head_rows = max(1, min(thead_rows, total))

    # Fixed-point expansion: rowspan, ltx_th_column continuations, and group
    # colspan sub-headers can chain across 3+ header levels (e.g. row 0 has
    # colspan=4, row 1 has rowspan=2 and colspan=2, row 2 has metric units).
    while head_rows < total - 1:
        prev = head_rows

        # 1. Cover any rowspan originating inside the current header block.
        cursor = 0
        while cursor < head_rows and cursor < total:
            for rs, _cs in row_spans[cursor]:
                if rs > 1 and cursor + rs < total:
                    head_rows = max(head_rows, cursor + rs)
            cursor += 1

        # 2. Column-header continuation marked with ltx_th_column.
        while head_rows < total - 1:
            next_cells = _own_cells(rows[head_rows], table)
            non_empty = [c for c in next_cells if _text_of(c)]
            if (
                non_empty
                and any("ltx_th_column" in _classes(c) for c in non_empty)
                and all(
                    c.name == "th" or "ltx_th" in _classes(c) or "ltx_th_column" in _classes(c)
                    for c in non_empty
                )
                and not _looks_like_data_row(grid[head_rows])
            ):
                head_rows += 1
                continue
            break

        # 3. Group colspan on the last header row implies a sub-header row below
        #    (unless that next row is numeric data or a full-width banner).
        if head_rows < total - 1:
            last_spans = row_spans[head_rows - 1]
            has_group_colspan = len(last_spans) > 1 and any(cs > 1 for _rs, cs in last_spans)
            if (
                has_group_colspan
                and not _is_full_width_banner(row_spans[head_rows])
                and not _looks_like_data_row(grid[head_rows])
                and not _is_repeating_integer_data_row(
                    grid[head_rows], grid[head_rows + 1]
                )
            ):
                head_rows += 1

        if head_rows == prev:
            break

    # 4. Booktabs border-delimited multi-row header without explicit <thead>:
    #    row 0 has a heavy top rule (ltx_border_tt), contiguous continuation
    #    header row(s) have no full-width top rule (partial \cmidrule allowed)
    #    and are non-data, and the body starts at a row with a full-width
    #    midrule (ltx_border_t).
    if thead_rows == 0 and head_rows < total - 1:
        r0_heavy, _r0_any, _r0_full = _row_top_border_state(rows[0], table)
        if r0_heavy:
            probe = head_rows
            max_probe = min(total - 1, 4)
            while probe < max_probe:
                _h, _any_top, full_top = _row_top_border_state(rows[probe], table)
                if (
                    full_top
                    or _is_full_width_banner(row_spans[probe])
                    or _looks_like_data_row(grid[probe])
                ):
                    break
                probe += 1
            if probe > head_rows and probe < total:
                _nh, _nany, next_full_top = _row_top_border_state(rows[probe], table)
                if next_full_top:
                    # Guard against a text-only table that omitted \midrule after
                    # row 0 and only has a summary \midrule above its final row.
                    if (
                        probe < total - 1
                        or _looks_like_data_row(grid[probe])
                        or any(
                            any(not c.strip() for c in grid[r])
                            or _row_top_border_state(rows[r], table)[1]
                            for r in range(head_rows, probe)
                        )
                    ):
                        head_rows = probe

    return head_rows


def _table_grid(
    table,
) -> tuple[list[list[str]], list[list[tuple[str, tuple[int, int]]]], int]:
    """Expand a table into a rectangle, honouring rowspan and colspan.

    Supports both HTML <table> elements and LaTeXML CSS tables
    (<span class="ltx_tabular"> with ltx_tr / ltx_td / ltx_colspan_N /
    ltx_rowspan_N).

    Returns:
        grid: Rectangular text grid for body rendering (rowspan repeats text in
            the first spanned column, colspan leaves trailing columns empty on
            every spanned row consistently).
        header_grid: Grid storing (text, (origin_row, origin_col)) with BOTH
            rowspan AND colspan propagated, so folding a multi-row header
            preserves parent group headers across every sub-column while
            avoiding self-duplication from rowspan.
        head_rows: Number of leading rows belonging to the column header.
    """
    rows = _own_rows(table)
    if not rows:
        return [], [], 0

    grid: list[list[str]] = []
    header_grid: list[list[tuple[str, tuple[int, int]]]] = []
    row_spans: list[list[tuple[int, int]]] = []
    pending_body: dict[tuple[int, int], str] = {}
    pending_hdr: dict[tuple[int, int], tuple[str, tuple[int, int]]] = {}

    for row_index, row in enumerate(rows):
        cells: list[str] = []
        hdr_cells: list[tuple[str, tuple[int, int]]] = []
        spans: list[tuple[int, int]] = []
        column = 0

        for cell in _own_cells(row, table):
            while (row_index, column) in pending_body:
                cells.append(pending_body.pop((row_index, column)))
                hdr_cells.append(pending_hdr.pop((row_index, column)))
                column += 1

            plain_text = _cell_text(cell, preserve_bold=False, preserve_underline=False)
            has_bold = _is_bold_tag(cell) or cell.find(_is_bold_tag) is not None
            has_underline = _is_underline_tag(cell) or cell.find(_is_underline_tag) is not None
            body_text = (
                _cell_text(
                    cell,
                    preserve_bold=has_bold,
                    preserve_underline=has_underline,
                )
                if (has_bold or has_underline)
                else plain_text
            )
            rowspan = _cell_span(cell, "rowspan")
            colspan = _cell_span(cell, "colspan")
            spans.append((rowspan, colspan))
            origin = (row_index, column)

            cells.append(body_text)
            hdr_cells.append((plain_text, origin))
            for _ in range(1, colspan):
                cells.append("")
                hdr_cells.append((plain_text, origin))

            for extra_row in range(row_index + 1, row_index + rowspan):
                for offset in range(colspan):
                    extra_col = column + offset
                    pending_body[(extra_row, extra_col)] = body_text if offset == 0 else ""
                    pending_hdr[(extra_row, extra_col)] = (plain_text, origin)

            column += colspan

        while (row_index, column) in pending_body:
            cells.append(pending_body.pop((row_index, column)))
            hdr_cells.append(pending_hdr.pop((row_index, column)))
            column += 1

        grid.append(cells)
        header_grid.append(hdr_cells)
        row_spans.append(spans)

    plain_grid = [[text for text, _origin in row] for row in header_grid]
    head_rows = _detect_head_rows(table, rows, row_spans, plain_grid)
    return grid, header_grid, head_rows


def _span(value) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 1
    return max(1, min(number, MAX_SPAN))


def _grid_to_markdown(
    grid: list[list[str]],
    header_grid: list[list[tuple[str, tuple[int, int]]]],
    head_rows: int,
    *,
    max_rows: int = MAX_TABLE_ROWS,
) -> tuple[str, int, int]:
    """Render the grid as a GitHub-flavoured Markdown table.

    A multi-row header is folded into one header line by joining distinct
    parent/child parts per column (with colspan parent labels propagated across
    every sub-column and rowspan origins deduplicated so a single label never
    repeats as 'Model / Model').

    Tables exceeding 'max_rows' total logical rows (1 header + body rows) are
    truncated with an explicit trailing notice while still reporting the true
    total row count.
    """
    if not grid:
        return "", 0, 0

    width = max(len(row) for row in grid)
    grid = [row + [""] * (width - len(row)) for row in grid]
    header_grid = [
        row + [("", (-1, -1))] * (width - len(row)) for row in header_grid
    ]

    if head_rows > 1:
        header = []
        for column in range(width):
            parts: list[str] = []
            seen_origins: set[tuple[int, int]] = set()
            for row in range(head_rows):
                text, origin = header_grid[row][column]
                if not text or origin in seen_origins:
                    continue
                seen_origins.add(origin)
                parts.append(text)
            header.append(" / ".join(parts))
        body = grid[head_rows:]
    else:
        # Use plain text (without bold ** markers) for single-row headers too,
        # while preserving span-empty trailing columns on row 0.
        header = []
        seen_r0: set[tuple[int, int]] = set()
        for text, origin in header_grid[0]:
            if origin in seen_r0:
                header.append("")
            else:
                seen_r0.add(origin)
                header.append(text)
        body = grid[1:]

    total_rows = 1 + len(body)
    truncated = max_rows > 0 and total_rows > max_rows
    emitted_body = body[: max(0, max_rows - 1)] if truncated else body

    lines = [
        "| " + " | ".join(_escape_cell(cell) for cell in header) + " |",
        "|" + "|".join(["---"] * width) + "|",
    ]
    for row in emitted_body:
        lines.append("| " + " | ".join(_escape_cell(cell) for cell in row) + " |")

    rendered = "\n".join(lines)
    if truncated:
        rendered += (
            f"\n\n*[table truncated: showing {1 + len(emitted_body)} of {total_rows} rows; "
            "use --raw HTML or tex for the full table]*"
        )
    return rendered, total_rows, width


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
