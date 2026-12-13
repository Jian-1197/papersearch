"""LaTeX source packages: unpack them, splice them, and say what is inside.

This is the lossless half of what used to live in 'parse/latex.py'. The other
half -- 'clean_body' and friends -- threw away tables, figures, equations and
cite keys in the name of "readable prose". That deletion was the reason a
reader could not find a number that is plainly present in the source, so it is
gone; what survives here only *moves* bytes and never decides what matters.

What "splicing" means, and why it is not optional:

    ms.tex
      \\section{Model Architecture}
      \\input{model_architecture}

Real submissions are almost never one file. Measured over the packages this
project has cached, a third of them keep under 5% of their body text in the
entry file -- one had 1,719 characters in 'main.tex' and 65,189 after splicing.
An agent that opens the file named 'main.tex' and stops has read the title page
and nothing else. Worse, in exactly those packages the tables live in the
spliced files, which is the content a reader most often wants.

The two transformations applied here, and nothing else:

* '\\input' / '\\include' / '\\subfile' are replaced by the file they name.
* '%' comments are removed, because authors comment out whole abandoned
  sections and keeping them inflates the text with prose that was never
  published. Verbatim blocks are exempt, and '\\%' is left alone.

Everything else -- tables, equations, figure blocks, citations, labels -- passes
through byte for byte.

Figures deserve a note. In LaTeX a figure is a *reference*, exactly like an
image in Markdown: '\\includegraphics{figs/x}' names a file that sits beside
the .tex files. Reading the text therefore never shows the image itself, and a
large share of the referenced files are vector PDFs, which contain no
extractable text at all. 'resolve_figures' pairs each reference with the file
it actually names and records whether that file is vector (must be rendered to
be seen) or raster (openable directly), so a caller can tell "there is a figure
here I cannot read" from "there is no figure here".
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .core.io import (
    DEFAULT_MAX_CHARS,
    ArchiveError,
    chunk_text,
    safe_extract_archive,
)
from .core.io import MAX_ARCHIVE_MEMBER_BYTES as MAX_MEMBER_BYTES
from .core.io import detect_format as _core_detect_format

logger = logging.getLogger(__name__)

#: \\input, \\include, \\subfile -- all splice another file in.
_INPUT_RE = re.compile(
    r"\\(?:input|include|subfile|InputIfFileExists)\s*\{([^}]+)\}",
    re.IGNORECASE,
)

#: Verbatim blocks keep their text: a listing is part of the paper, and the
#: '%' inside it is data rather than a comment marker.
_VERBATIM_BEGIN = re.compile(
    r"\\begin\{(verbatim\*?|lstlisting|minted|Verbatim\*?)\}", re.IGNORECASE
)

#: The quoted "comment" package is the opposite of a verbatim block: everything
#: inside it is text the author abandoned but kept for reference. Dropping it is
#: the same decision as dropping a quoted percent-comment, only spelled with an
#: environment -- and keeping it republishes numbers that never reached the
#: compiled paper (a superseded results table, in the package this was found in).
_COMMENT_ENV = re.compile(
    r"\\begin\{comment\}.*?\\end\{comment\}", re.DOTALL | re.IGNORECASE
)

#: Conditional tokens for balanced \\iffalse ... [\\else ...] \\fi stripping.
_IF_TOKEN_RE = re.compile(r"\\(iffalse|if[a-zA-Z@]*|else|fi)\b")
#: Commands whose following control sequence is being defined/aliased rather than
#: evaluated as a live conditional (e.g. \\let\\foo\\iffalse, \\newif\\ifdraft,
#: \\def\\myfalse{\\iffalse}, \\newcommand*{\\myif}[1]{\\iftrue}).
_MACRO_PREFIX_RE = re.compile(
    r"\\(?:let|def|edef|gdef|xdef|newif|(?:new|renew|provide)command\*?)\s*"
    r"(?:\\[a-zA-Z@]+|\{[^}]*\})?\s*"
    r"(?:(?:#\d+)|(?:\[\d+\])|(?:\[[^\]]*\]))*\s*"
    r"(?:=|\{)?\s*$"
)
#: Macros starting with '\\if' that do NOT take a closing '\\fi' (math '\\iff',
#: ifthen/etoolbox braced-argument tests, etc.). Note that real e-TeX
#: primitives '\\ifdefined' and '\\ifcsname' DO take '\\fi' and are kept.
_NON_FI_IF_NAMES = frozenset({
    "iff",
    "ifthenelse",
    "ifdef",
    "ifundef",
    "ifblank",
    "ifnotblank",
    "ifbool",
    "ifnotbool",
    "iftoggle",
    "ifnottoggle",
    "ifboolexpr",
    "ifboolexpe",
    "ifrmnum",
    "ifpatchable",
    "ifstrempty",
    "ifstrequal",
    "ifstreq",
    "ifnumcomp",
    "ifnumequal",
    "ifnumgreater",
    "ifnumless",
    "ifnumodd",
    "ifdimcomp",
    "ifdimequal",
    "ifdimgreater",
    "ifdimless",
    "ifltxcounter",
})
_REAL_ETEX_IF_NAMES = frozenset({"ifdefined", "ifcsname"})

_GRAPHICS_RE = re.compile(
    r"\\includegraphics\*?\s*(?:\[[^\]]*\])?\s*\{([^}]+)\}", re.IGNORECASE
)

_GRAPHICSPATH_RE = re.compile(
    r"\\graphicspath\s*\{((?:\{[^}]*\})+)\}", re.IGNORECASE
)

_FIGURE_BLOCK_RE = re.compile(
    r"\\begin\{(figure\*?|table\*?|wrapfigure|sidewaysfigure|SCfigure)\}(.*?)\\end\{\1\}",
    re.DOTALL,
)

_SUBFIGURE_BLOCK_RE = re.compile(
    r"\\begin\{(subfigure\*?)\}(.*?)\\end\{\1\}",
    re.DOTALL,
)
_SUBFIGURE_CMD_RE = re.compile(
    r"\\(?:subfloat|subfigure)\*?\s*(?:\[([^\]]*)\]\s*){0,2}\{"
)

_CAPTION_RE = re.compile(r"\\caption\*?(?!of\b)\s*(?:\[[^\]]*\])?\s*\{", re.IGNORECASE)
_CAPTIONOF_RE = re.compile(r"\\captionof\s*\{([^}]+)\}\s*(?:\[[^\]]*\])?\s*\{", re.IGNORECASE)
_LABEL_RE = re.compile(r"\\label\s*\{([^}]+)\}", re.IGNORECASE)
_TIKZ_RE = re.compile(r"\\begin\{tikzpicture\}")

#: Beyond this the recursion is a bug (a file that \\input's itself).
MAX_INCLUDE_DEPTH = 20

#: Cap on the spliced document; a runaway include loop must not hang.
MAX_FLATTENED_CHARS = 4 * 1024 * 1024

#: Extensions LaTeX will pick up for a bare '\\includegraphics{name}'.
RASTER_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff")
VECTOR_SUFFIXES = (".pdf", ".eps", ".svg")
IMAGE_SUFFIXES = VECTOR_SUFFIXES + RASTER_SUFFIXES


class TexSourceError(RuntimeError):
    """The artifact cannot be treated as a LaTeX source package."""


def detect_format(path: Path) -> str:
    """Sniff an artifact's real format from its first bytes."""
    try:
        return _core_detect_format(path)
    except OSError as exc:
        raise TexSourceError(f"cannot read {path}: {exc}") from exc


# -- unpacking -------------------------------------------------------------


def unpack(archive: Path, destination: Path) -> list[str]:
    """Extract a source package safely, returning the member names written."""
    try:
        return safe_extract_archive(
            archive,
            destination,
            max_member_bytes=MAX_MEMBER_BYTES,
            single_gzip_name="main.tex",
        )
    except ArchiveError as exc:
        raise TexSourceError(str(exc)) from exc


def tex_files(root: Path) -> list[Path]:
    """Every readable .tex file under 'root'.

    Names containing a backslash are skipped: a Windows-authored archive can
    carry 'dir\\file' as a flat member name, which never resolves as a path.
    """
    root = Path(root)
    return sorted(
        path
        for path in root.rglob("*.tex")
        if path.is_file() and "\\" not in path.name
    )


def _body_score(path: Path) -> int:
    """Rough size of a file's *body*, used to tell a paper from its supplement.

    Counting characters alone would prefer an appendix that happens to include a
    long bibliography, so the score is the length of the text between
    '\\begin{document}' and the first bibliography-ish command. That is the part
    a reader actually wants, and it is what distinguishes the two candidates in
    a package that ships a paper plus its supplementary.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0

    start = text.find("\\begin{document}")
    if start >= 0:
        text = text[start:]

    for marker in ("\\bibliography{", "\\begin{thebibliography}", "\\section*{References"):
        cut = text.find(marker)
        if cut > 0:
            text = text[:cut]
            break

    # Section commands are a strong signal of a real paper body; a template has
    # none. Weight them so a 3 KB file cannot outrank a 70 KB one on length alone.
    sections = text.count("\\section")
    return len(text) + sections * 2000


def find_entry(
    root: Path, candidates: list[Path], explicit: Optional[str] = None,
    *, warnings: Optional[list[str]] = None,
) -> Path:
    """Choose the file that is the document, not a fragment.

    The order is evidence-first: '\\documentclass' is proof (only the entry
    file declares it), a conventional name is a hint, and size is the last
    resort for a package where nothing declares a class.
    """
    notes = warnings if warnings is not None else []
    root = Path(root)

    if explicit:
        root_resolved = root.resolve()
        for candidate in (root / explicit, root / f"{explicit}.tex"):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(root_resolved) and resolved.is_file():
                return resolved
        raise TexSourceError(f"entry file not found in package: {explicit}")

    with_class: list[Path] = []
    for path in candidates:
        try:
            head = path.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        if "\\documentclass" in head:
            with_class.append(path)

    if len(with_class) == 1:
        return with_class[0]
    if len(with_class) > 1:
        # Several files declare a class -- usually a paper shipped with its own
        # supplementary, or with the publisher's template left in the archive.
        # Name length is a bad tie-break: 'Supplementary.tex' is shorter than
        # 'Manuscript_R1_clean.tex' and would win, returning 3.5 KB of appendix
        # in place of a 75 KB paper. Two content signals decide instead, because
        # both correlate with "this is the document" rather than "this is short":
        #
        #   1. body size -- the main paper is longer than its supplement.
        #   2. section count -- a template carries no \section at all.
        #
        # Shallow path breaks remaining ties so 'ms.tex' beats 'supp/ms.tex'.
        scored = sorted(
            with_class,
            key=lambda p: (
                -_body_score(p),
                len(p.relative_to(root).parts),
                len(p.name),
            ),
        )
        notes.append(
            "multiple files declare \\documentclass; using "
            f"{scored[0].relative_to(root)} "
            f"(rejected: {', '.join(str(x.relative_to(root)) for x in scored[1:])})"
        )
        return scored[0]

    for hint in ("main.tex", "ms.tex", "paper.tex", "article.tex", "document.tex"):
        for path in candidates:
            if path.name.lower() == hint:
                return path
    notes.append("no \\documentclass found; using the largest .tex file")
    return max(candidates, key=lambda p: p.stat().st_size)


# -- splicing --------------------------------------------------------------


def _is_escaped_backslash(text: str, pos: int) -> bool:
    """True when the backslash at 'pos' is the second half of a '\\\\' escape."""
    backslashes = 0
    probe = pos - 1
    while probe >= 0 and text[probe] == "\\":
        backslashes += 1
        probe -= 1
    return backslashes % 2 == 1


def _is_non_fi_if_macro(token: str) -> bool:
    """True for '\\if*' commands that do NOT pair with a closing '\\fi'."""
    if token in _REAL_ETEX_IF_NAMES:
        return False
    if token in _NON_FI_IF_NAMES:
        return True
    return token.startswith(("ifdef", "ifcs"))


def _strip_iffalse(text: str) -> str:
    """Remove \\iffalse ... \\fi blocks while honouring nested \\if...\\fi pairs
    and preserving any active \\else ... \\fi branch.

    Leaves unclosed \\iffalse (or \\iffalse used as a macro definition/alias like
    \\let\\foo\\iffalse, \\def\\myfalse{\\iffalse}, \\newcommand{\\myif}{\\iftrue})
    untouched rather than deleting the rest of the paper. Ignores escaped
    '\\\\if' line-break sequences and non-conditional '\\if*' macros such as
    math '\\iff', '\\ifthenelse', etoolbox '\\ifdef*'/'\\ifcs*', and
    '\\newif\\if...' definitions so they cannot corrupt nesting depth.
    """
    out: list[str] = []
    pos = 0
    length = len(text)
    while pos < length:
        match = _IF_TOKEN_RE.search(text, pos)
        if match is None:
            out.append(text[pos:])
            break
        if match.group(1) != "iffalse" or _is_escaped_backslash(text, match.start()):
            out.append(text[pos : match.end()])
            pos = match.end()
            continue

        # Skip \\iffalse if preceded by \\let / \\def / \\newif / \\newcommand etc.
        prefix = text[max(0, match.start() - 80) : match.start()]
        if _MACRO_PREFIX_RE.search(prefix):
            out.append(text[pos : match.end()])
            pos = match.end()
            continue

        # Walk forward tracking nested \\if* ... \\fi depth and top-level \\else.
        depth = 1
        scan = match.end()
        else_end: Optional[int] = None
        closed_start: Optional[int] = None
        closed_end: Optional[int] = None
        while depth > 0:
            inner = _IF_TOKEN_RE.search(text, scan)
            if inner is None:
                break
            scan = inner.end()
            if _is_escaped_backslash(text, inner.start()):
                continue
            token = inner.group(1)
            inner_prefix = text[max(0, inner.start() - 80) : inner.start()]
            if _MACRO_PREFIX_RE.search(inner_prefix):
                continue
            if token == "fi":
                depth -= 1
                if depth == 0:
                    closed_start = inner.start()
                    closed_end = inner.end()
                    break
            elif token == "else":
                if depth == 1 and else_end is None:
                    else_end = inner.end()
            elif not _is_non_fi_if_macro(token):
                depth += 1

        if closed_end is None or closed_start is None:
            # Unmatched \\iffalse: do not eat the remainder of the document.
            out.append(text[pos : match.end()])
            pos = match.end()
            continue

        out.append(text[pos : match.start()])
        if else_end is not None:
            # In TeX, \\iffalse A \\else B \\fi compiles and publishes B.
            out.append(_strip_iffalse(text[else_end:closed_start]))
        pos = closed_end
    return "".join(out)


def _first_comment_index(line: str) -> int:
    """Return the index of the first unescaped '%' on 'line', or -1."""
    index = 0
    while True:
        index = line.find("%", index)
        if index < 0:
            return -1
        backslashes = 0
        probe = index - 1
        while probe >= 0 and line[probe] == "\\":
            backslashes += 1
            probe -= 1
        if backslashes % 2 == 1:
            index += 1
            continue
        return index


def strip_comments(text: str) -> str:
    """Remove abandoned text, leaving verbatim blocks and escaped \\% alone.

    Three things are removed, all for the same reason: none of them reaches the
    compiled PDF, so keeping them would put words in the paper's mouth.

    * '%' to end of line, outside a verbatim block.
    * '\\begin{comment}...\\end{comment}' (outside verbatim blocks).
    * '\\iffalse ... \\fi' with nested \\if tracking (outside verbatim blocks).

    Line comments are checked BEFORE opening verbatim environments (so a
    commented-out '% \\begin{verbatim}' cannot leak comments or fake figures)
    and stripped BEFORE block-comment environments and \\iffalse (so a
    commented-out '% \\iffalse' or '% \\begin{comment}' can never swallow real
    sections and tables that follow it).
    """
    lines = text.splitlines(keepends=True)
    segments: list[tuple[bool, str]] = []
    buf: list[str] = []
    verbatim_end_re: Optional[re.Pattern[str]] = None

    def flush(verbatim: bool) -> None:
        if buf:
            segments.append((verbatim, "".join(buf)))
            buf.clear()

    for line in lines:
        if verbatim_end_re is not None:
            end_match = verbatim_end_re.search(line)
            if end_match is not None:
                buf.append(line[: end_match.end()])
                flush(True)
                verbatim_end_re = None
                after = line[end_match.end() :]
                if after:
                    buf.append(_strip_line_comment(after))
            else:
                buf.append(line)
            continue
        begin_match = _VERBATIM_BEGIN.search(line)
        if begin_match is not None:
            comment_idx = _first_comment_index(line)
            if comment_idx < 0 or begin_match.start() < comment_idx:
                before = line[: begin_match.start()]
                if before:
                    buf.append(before)
                flush(False)
                env_name = begin_match.group(1)
                verbatim_end_re = re.compile(
                    rf"\\end\{{{re.escape(env_name)}\}}", re.IGNORECASE
                )
                end_match = verbatim_end_re.search(line, begin_match.end())
                if end_match is not None:
                    buf.append(line[begin_match.start() : end_match.end()])
                    flush(True)
                    verbatim_end_re = None
                    after = line[end_match.end() :]
                    if after:
                        buf.append(_strip_line_comment(after))
                else:
                    buf.append(line[begin_match.start() :])
                continue
        buf.append(_strip_line_comment(line))
    flush(verbatim_end_re is not None)

    out: list[str] = []
    for verbatim, seg in segments:
        if verbatim:
            out.append(seg)
        else:
            seg = _COMMENT_ENV.sub("", seg)
            seg = _strip_iffalse(seg)
            out.append(seg)
    return "".join(out)


def _strip_line_comment(line: str) -> str:
    """Drop a % comment, honouring the \\% escape."""
    index = _first_comment_index(line)
    if index < 0:
        return line
    keep_newline = "\n" if line.endswith("\n") else ""
    return line[:index].rstrip() + keep_newline


def splice(
    path: Path,
    root: Path,
    *,
    warnings: list[str],
    depth: int = 0,
    seen: Optional[set[Path]] = None,
    keep_comments: bool = False,
) -> str:
    """Return one document with every \\input replaced by its target."""
    if depth > MAX_INCLUDE_DEPTH:
        warnings.append(f"include depth limit reached at {path.name}")
        return ""
    seen = seen if seen is not None else set()
    resolved = path.resolve()
    if resolved in seen:
        warnings.append(f"circular include skipped: {path.name}")
        return ""
    seen = seen | {resolved}

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        warnings.append(f"could not read {path.name}: {exc}")
        return ""

    if not keep_comments:
        text = strip_comments(text)

    out: list[str] = []
    position = 0
    for match in _INPUT_RE.finditer(text):
        out.append(text[position : match.start()])
        target_name = match.group(1).strip()
        out.append(
            _splice_target(
                target_name, path, root, warnings, depth, seen,
                keep_comments=keep_comments,
            )
        )
        position = match.end()
    out.append(text[position:])

    spliced = "".join(out)
    if len(spliced) > MAX_FLATTENED_CHARS:
        warnings.append("spliced document exceeded the size cap and was truncated")
        spliced = spliced[:MAX_FLATTENED_CHARS]
    return spliced


def _resolve_input_path(target_name: str, source: Path, root: Path) -> Optional[Path]:
    """Resolve a \\input argument following TeX's lookup rules.

    Tries the literal path first (so '\\input{paper.bbl}' resolves to
    'paper.bbl' instead of mangling its extension into 'paper.tex'), then
    appends '.tex' (so '\\input{tables/tab_v1.2}' resolves to
    'tables/tab_v1.2.tex' instead of 'tables/tab_v1.tex').

    Refuses any resolved path that escapes 'root' so a crafted archive cannot
    read arbitrary files outside its unpacked working directory.
    """
    norm = target_name.replace("\\", "/")
    candidates_rel = [norm] if norm.endswith(".tex") else [norm, norm + ".tex"]
    root_resolved = Path(root).resolve()
    for base in (source.parent, Path(root)):
        for rel in candidates_rel:
            candidate = base / rel
            try:
                resolved = candidate.resolve()
                if not resolved.is_relative_to(root_resolved):
                    continue
                if resolved.is_file():
                    return resolved
            except OSError:
                continue
    return None


def _splice_target(
    target_name: str, source: Path, root: Path, warnings: list[str],
    depth: int, seen: set[Path], *, keep_comments: bool,
) -> str:
    """Resolve one \\input argument and return its spliced body."""
    if not target_name or not re.fullmatch(r"[\w./\\-]+", target_name):
        warnings.append(f"ignored an unusual \\input argument: {target_name!r}")
        return ""

    resolved = _resolve_input_path(target_name, source, root)
    if resolved is not None:
        body = splice(
            resolved, root, warnings=warnings, depth=depth + 1,
            seen=seen, keep_comments=keep_comments,
        )
        return "\n" + body + "\n"

    warnings.append(f"could not resolve \\input{{{target_name}}}")
    return ""


# -- figures ---------------------------------------------------------------


@dataclass(slots=True)
class FigureGroup:
    """One graphics-bearing figure environment in source order."""

    index: int
    label: Optional[str]
    caption: Optional[str]
    render_indices: list[int] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "label": self.label,
            "caption": self.caption,
            "render_indices": list(self.render_indices),
        }


@dataclass(slots=True)
class Figure:
    """One figure reference and the file it actually names.

    'kind' is the part a caller must not ignore: 'vector' means the file holds
    drawing instructions and no extractable text, so reading it as text shows
    nothing. A vector figure has to be rendered before it can be seen.
    """

    ref: str
    path: Optional[str] = None
    kind: Optional[str] = None
    resolved: bool = False
    label: Optional[str] = None
    caption: Optional[str] = None
    render_index: Optional[int] = None
    group: Optional[FigureGroup] = None
    panel_index: Optional[int] = None
    sub_label: Optional[str] = None
    sub_caption: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "ref": self.ref,
            "path": self.path,
            "kind": self.kind,
            "resolved": self.resolved,
            "label": self.label,
            "caption": self.caption,
            "render_index": self.render_index,
            "group_index": self.group.index if self.group else None,
            "panel_index": self.panel_index,
            "sub_label": self.sub_label,
            "sub_caption": self.sub_caption,
        }


def resolve_figures(text: str, root: Path) -> list[Figure]:
    """Pair every \\includegraphics with the file it names.

    Resolution follows LaTeX's own rules, because a reference that does not
    resolve is indistinguishable from a missing figure unless the same three
    steps are applied:

    1. Try the bare name, then '\\graphicspath{{figs/}}' prefixes.
    2. A name with no extension may match any of the known image suffixes.
    3. Matching is case-insensitive: packages authored on Windows routinely
       cite 'Fig1.png' for a file stored as 'fig1.png'.
    """
    root = Path(root)
    available: dict[str, Optional[Path]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = str(path.relative_to(root)).replace("\\", "/").lower()
        # Case-insensitive lookup must not choose between two distinct files.
        available[relative] = None if relative in available else path

    prefixes = [""]
    for match in _GRAPHICSPATH_RE.finditer(text):
        prefixes.extend(
            group.strip("/").lower() + "/"
            for group in re.findall(r"\{([^}]*)\}", match.group(1))
        )

    blocks = iter(_parse_figure_blocks(text))
    block = next(blocks, None)
    group_index = 0
    group = None
    last_sub = None
    panel_index = 0
    figures: list[Figure] = []
    for index, match in enumerate(_GRAPHICS_RE.finditer(text), 1):
        reference = match.group(1).strip()
        target = _resolve_one(reference, available, prefixes)
        pos = match.start()
        while block and block.end <= pos:
            block = next(blocks, None)
            group = None
        owner = block if block and block.start <= pos else None
        sub = owner.subfigure_at(pos) if owner else None
        # Keep logos and images in tables in the flat render list. Only
        # graphics-bearing figure floats get a group, even when labels repeat.
        if owner and not owner.is_table:
            if group is None:
                group_index += 1
                group = FigureGroup(group_index, owner.label, _shorten(owner.caption))
                panel_index = 0
                last_sub = None
            if sub is None or sub is not last_sub:
                panel_index += 1
            last_sub = sub
            group.render_indices.append(index)
        label, caption = _annotation(owner, sub)
        figures.append(
            Figure(
                ref=reference,
                path=str(target.relative_to(root)).replace("\\", "/") if target else None,
                kind=_figure_kind(target) if target else None,
                resolved=target is not None,
                label=label,
                caption=caption,
                render_index=index,
                group=group,
                panel_index=panel_index if group else None,
                sub_label=sub.label if sub else None,
                sub_caption=_shorten(sub.caption) if sub else None,
            )
        )
    return figures


def _resolve_one(
    reference: str, available: dict[str, Optional[Path]], prefixes: list[str]
) -> Optional[Path]:
    """Find the file a \\includegraphics argument names, or None."""
    name = reference.replace("\\", "/").lstrip("./").lower()
    suffix = Path(name).suffix
    tries = [name] if suffix in IMAGE_SUFFIXES else [name + ext for ext in IMAGE_SUFFIXES]

    for prefix in prefixes:
        for candidate in tries:
            if prefix + candidate in available:
                return available[prefix + candidate]

    # Some packages contain e.g. plot.png.png for a reference to plot.png.
    # Try this only after exact matches and never pick an arbitrary directory.
    alternatives: set[str] = set()
    for candidate in tries:
        ext = Path(candidate).suffix
        alternatives.add(candidate + ext)
        if candidate.endswith(ext + ext):
            alternatives.add(candidate[:-len(ext)])
    matches = {available[p + alt] for p in prefixes for alt in alternatives if p + alt in available}
    if matches:
        return next(iter(matches)) if len(matches) == 1 else None

    # A bare name may refer to a file in a subdirectory. Never break ties
    # by filesystem traversal order, including for doubled extensions.
    stem = Path(name).stem
    matches = set()
    for candidate, path in available.items():
        key = Path(candidate)
        if key.suffix in IMAGE_SUFFIXES and (
            key.stem == stem or ("/" not in name and key.name in alternatives)
        ):
            matches.add(path)
            if len(matches) > 1:
                return None
    return next(iter(matches)) if len(matches) == 1 else None


def _figure_kind(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    suffix = path.suffix.lower()
    if suffix in VECTOR_SUFFIXES:
        return "vector"
    if suffix in RASTER_SUFFIXES:
        return "raster"
    return None


@dataclass(slots=True)
class _SubfigureSpan:
    start: int
    end: int
    label: Optional[str]
    caption: Optional[str]


@dataclass(slots=True)
class _FigureBlock:
    start: int
    end: int
    label: Optional[str]
    caption: Optional[str]
    subfigures: list[_SubfigureSpan]
    is_table: bool

    def subfigure_at(self, pos: int) -> Optional[_SubfigureSpan]:
        return next((sub for sub in self.subfigures if sub.start <= pos < sub.end), None)


def _inside_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(s <= pos < e for s, e in spans)


def _parse_figure_blocks(text: str) -> list[_FigureBlock]:
    """Parse float environments with their character spans, main caption/label,
    and any nested subfigure spans.

    Matching each \\includegraphics by character offset instead of a separate
    counter prevents an inline/logo \\includegraphics outside a figure block
    from shifting every subsequent figure's label and caption.
    """
    parsed: list[_FigureBlock] = []
    for block in _FIGURE_BLOCK_RE.finditer(text):
        body = block.group(2)
        body_offset = block.start(2)

        sub_spans: list[_SubfigureSpan] = []
        raw_ranges: list[tuple[int, int]] = []
        for sub in _SUBFIGURE_BLOCK_RE.finditer(body):
            sub_body = sub.group(2)
            raw_ranges.append((sub.start(), sub.end()))
            sub_cap_match = _CAPTION_RE.search(sub_body)
            sub_cap = (
                _read_group(sub_body, sub_cap_match.end() - 1).strip()
                if sub_cap_match
                else None
            )
            sub_lbl_match = _LABEL_RE.search(sub_body)
            sub_lbl = sub_lbl_match.group(1).strip() if sub_lbl_match else None
            sub_spans.append(
                _SubfigureSpan(
                    start=body_offset + sub.start(),
                    end=body_offset + sub.end(),
                    label=sub_lbl or None,
                    caption=sub_cap or None,
                )
            )

        # The last optional argument of \subfloat[short][caption]{...}
        # or \subfigure[caption]{...} belongs to the panel. A label can
        # live in the caption itself or inside the braced image group.
        for command in _SUBFIGURE_CMD_RE.finditer(body):
            if _inside_spans(command.start(), raw_ranges):
                continue
            contents = _read_group(body, command.end() - 1)
            end = command.end() + len(contents) + 1
            if end > len(body):
                continue
            raw_ranges.append((command.start(), end))
            panel_caption = command.group(1) or ""
            panel_label = _LABEL_RE.search(panel_caption) or _LABEL_RE.search(contents)
            sub_spans.append(
                _SubfigureSpan(
                    start=body_offset + command.start(),
                    end=body_offset + end,
                    label=panel_label.group(1).strip() if panel_label else None,
                    caption=_LABEL_RE.sub("", panel_caption).strip() or None,
                )
            )

        # Prefer the outer block's own \caption (not inside any subfigure).
        outer_caps = [
            m for m in _CAPTION_RE.finditer(body)
            if not _inside_spans(m.start(), raw_ranges)
        ]
        main_cap_match = outer_caps[-1] if outer_caps else None
        main_caption = (
            _read_group(body, main_cap_match.end() - 1).strip()
            if main_cap_match is not None
            else None
        ) or None

        # Prefer the outer block's own \label, avoiding labels that belong to a
        # \captionof{table} placed inside the same \begin{figure} (whether the
        # table appears after or before the figure's \caption).
        cap_start = main_cap_match.start() if main_cap_match is not None else 0
        captionof_after_cap = None
        for co in _CAPTIONOF_RE.finditer(body):
            if co.group(1).strip().lower() == "table" and co.start() >= cap_start:
                captionof_after_cap = co.start()
                break

        outer_labels = [
            m for m in _LABEL_RE.finditer(body)
            if not _inside_spans(m.start(), raw_ranges)
            and (captionof_after_cap is None or m.start() < captionof_after_cap)
        ]
        if main_cap_match is not None and outer_labels:
            after_cap = [m for m in outer_labels if m.start() >= main_cap_match.start()]
            chosen_label = after_cap[0] if after_cap else outer_labels[-1]
        elif outer_labels:
            chosen_label = outer_labels[0]
        else:
            chosen_label = None
        main_label = chosen_label.group(1).strip() if chosen_label else None

        parsed.append(
            _FigureBlock(
                start=block.start(),
                end=block.end(),
                label=main_label or None,
                caption=main_caption,
                subfigures=sub_spans,
                is_table=block.group(1).startswith("table"),
            )
        )
    return parsed


def _annotation(
    block: Optional[_FigureBlock], sub: Optional[_SubfigureSpan]
) -> tuple[Optional[str], Optional[str]]:
    """Keep the combined label and caption for existing readers."""
    if not block:
        return None, None
    label = sub.label if sub and sub.label else block.label
    caption = block.caption
    if sub and sub.caption and sub.caption != caption:
        caption = f"[{sub.caption}] {caption}" if caption else sub.caption
    return label, _shorten(caption)


def _read_group(text: str, brace_index: int) -> str:
    """Read a {...} group starting at 'brace_index', honouring nesting."""
    if brace_index < 0 or brace_index >= len(text) or text[brace_index] != "{":
        return ""
    depth = 0
    index = brace_index
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[brace_index + 1 : index]
        index += 1
    return text[brace_index + 1 :]


def _shorten(text: Optional[str], limit: int = 200) -> Optional[str]:
    if not text:
        return None
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "\u2026"


# -- the one entry point ---------------------------------------------------


@dataclass(slots=True)
class TexDocument:
    """A source package, spliced, with what it contains recorded."""

    entry: str
    text: str
    files: list[str] = field(default_factory=list)
    included: list[str] = field(default_factory=list)
    figures: list[Figure] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def figure_groups(self) -> list[FigureGroup]:
        groups = {f.group.index: f.group for f in self.figures if f.group}
        return list(groups.values())

    def to_dict(self) -> dict:
        return {
            "entry": self.entry,
            "files": list(self.files),
            "included": list(self.included),
            "figures": [figure.to_dict() for figure in self.figures],
            "figure_groups": [group.to_dict() for group in self.figure_groups],
            "warnings": list(self.warnings),
            "chars": len(self.text),
        }


def read_package(
    archive: Path,
    *,
    workdir: Path,
    entry: Optional[str] = None,
    keep_comments: bool = False,
    include_figures: bool = True,
) -> TexDocument:
    """Unpack 'archive' into 'workdir' and return the spliced document.

    Raises:
        TexSourceError: when the artifact is not a LaTeX package, or contains
            no readable .tex file.
    """
    files = unpack(archive, workdir)
    candidates = tex_files(workdir)
    if not candidates:
        raise TexSourceError(
            f"no .tex files in the package ({len(files)} members unpacked)"
        )

    warnings: list[str] = []
    entry_path = find_entry(workdir, candidates, entry, warnings=warnings)
    text = splice(entry_path, workdir, warnings=warnings, keep_comments=keep_comments)
    if not text.strip():
        raise TexSourceError(f"spliced {entry_path.name} to empty text")

    # Which files actually contributed. Recorded after splicing rather than
    # guessed from the text, because an input that failed to resolve
    # contributes nothing and must not appear as if it had.
    included = _contributors(entry_path, workdir)

    figures = resolve_figures(text, workdir) if include_figures else []

    tikz_count = len(_TIKZ_RE.findall(text))
    if tikz_count:
        warnings.append(
            f"document contains {tikz_count} tikzpicture diagram(s) drawn in LaTeX "
            "(not external image files; inspect the paper PDF to view them)"
        )

    return TexDocument(
        entry=str(entry_path.relative_to(workdir)).replace("\\", "/"),
        text=text,
        files=files,
        included=included,
        figures=figures,
        warnings=warnings,
    )


def _contributors(entry: Path, root: Path) -> list[str]:
    """Every .tex file reachable from 'entry' through \\input, in visit order."""
    seen: set[Path] = set()
    order: list[str] = []

    def visit(path: Path, depth: int = 0) -> None:
        resolved = path.resolve()
        if resolved in seen or depth > MAX_INCLUDE_DEPTH:
            return
        seen.add(resolved)
        try:
            order.append(str(path.relative_to(root)).replace("\\", "/"))
            text = path.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return
        for match in _INPUT_RE.finditer(strip_comments(text)):
            target = match.group(1).strip()
            candidate = _resolve_input_path(target, path, root)
            if candidate is not None:
                visit(candidate, depth + 1)

    visit(entry)
    return order




# -- rendering -------------------------------------------------------------


class RenderUnavailable(RuntimeError):
    """No PDF rasteriser is installed, so a vector figure cannot be shown."""


def _import_pymupdf():
    try:
        import pymupdf  # type: ignore

        return pymupdf
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore

            return pymupdf
        except ImportError as exc:
            raise RenderUnavailable(
                "PyMuPDF is required to render figures; "
                "install it with: pip install pymupdf"
            ) from exc


def _composite_on_white(pymupdf, pixmap):
    """Flatten a pixmap with an alpha channel onto an opaque white background.

    Dropping alpha directly via ``Pixmap(pixmap, 0)`` turns transparent
    ``(0, 0, 0, 0)`` diagram backgrounds solid black, making black text and
    arrows unreadable in JPEG/PNM exports. Rendering 1:1 onto a white page
    keeps exact native pixel dimensions while compositing RGB+A and Gray+A
    cleanly in C.
    """
    if pixmap.colorspace is None or pixmap.colorspace.n > 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)

    width, height = pixmap.width, pixmap.height
    xres, yres = pixmap.xres, pixmap.yres
    if max(width, height) <= 14400:
        doc = pymupdf.open()
        try:
            page = doc.new_page(width=width, height=height)
            page.insert_image(page.rect, pixmap=pixmap)
            out = page.get_pixmap(dpi=72, alpha=False)
            if xres and yres:
                out.set_dpi(xres, yres)
            return out
        finally:
            doc.close()

    # Fallback for ultra-large images exceeding the 14400 pt PDF page cap.
    rgb_a = (
        pymupdf.Pixmap(pymupdf.csRGB, pixmap)
        if pixmap.colorspace.n != 3
        else pixmap
    )
    src = rgb_a.samples
    dst = bytearray(width * height * 3)
    di = 0
    for si in range(0, len(src), 4):
        a = src[si + 3]
        inv = 255 - a
        dst[di] = (src[si] * a + 255 * inv + 127) // 255
        dst[di + 1] = (src[si + 1] * a + 255 * inv + 127) // 255
        dst[di + 2] = (src[si + 2] * a + 255 * inv + 127) // 255
        di += 3
    out = pymupdf.Pixmap(pymupdf.csRGB, width, height, bytes(dst), False)
    if xres and yres:
        out.set_dpi(xres, yres)
    return out


def export_raster(source: Path, destination: Path) -> dict:
    """Copy a raster figure losslessly, or convert it if destination requests a
    different image format (e.g. .jpg -> .png)."""
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    src_ext = source.suffix.lower()
    dst_ext = destination.suffix.lower()
    if not dst_ext or dst_ext == src_ext or (
        src_ext in (".jpg", ".jpeg") and dst_ext in (".jpg", ".jpeg")
    ):
        destination.write_bytes(source.read_bytes())
        return {
            "path": str(destination),
            "kind": "raster",
            "copied": True,
            "bytes": destination.stat().st_size,
        }

    pymupdf = _import_pymupdf()
    try:
        pixmap = pymupdf.Pixmap(str(source))
    except Exception as exc:
        raise ValueError(f"cannot open raster image {source.name}: {exc}") from exc
    # Normalize CMYK/DeviceN pixmaps to RGB and composite alpha onto white for
    # formats that do not support transparency (e.g. JPEG), while keeping the
    # image's exact native pixel dimensions.
    if pixmap.colorspace is None or pixmap.colorspace.n > 3:
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, pixmap)
    if dst_ext in (".jpg", ".jpeg", ".pnm", ".pgm", ".ppm", ".pbm", ".ps") and pixmap.alpha:
        pixmap = _composite_on_white(pymupdf, pixmap)
    try:
        pixmap.save(str(destination))
    except Exception as exc:
        raise ValueError(f"cannot save raster image {destination.name}: {exc}") from exc
    return {
        "path": str(destination),
        "kind": "raster",
        "converted_from": src_ext,
        "width": pixmap.width,
        "height": pixmap.height,
        "bytes": destination.stat().st_size,
    }


def render_figure(
    path: Path,
    destination: Path,
    *,
    page: int = 1,
    dpi: int = 150,
    max_dimension: int = 2400,
) -> dict:
    """Rasterise one figure file so it can actually be looked at.

    Needed because a large share of figure files are vector PDFs. Those contain
    drawing instructions and no extractable text -- measuring them yields zero
    characters -- so a caller that only reads text sees nothing at all. Rendering
    is the only way the content becomes observable.

    PyMuPDF is optional: this project declares no hard dependency on it, and a
    missing rasteriser must degrade to a clear instruction rather than a crash.

    Raises:
        RenderUnavailable: when PyMuPDF is not installed or cannot open EPS.
        OSError: when the file cannot be written.
    """
    pymupdf = _import_pymupdf()
    path = Path(path)

    # arXiv's epstopdf often ships '<stem>-eps-converted-to.pdf' beside '<stem>.eps'.
    companion_pdf: Optional[Path] = None
    open_path = path
    if path.suffix.lower() == ".eps":
        candidate = path.with_name(f"{path.stem}-eps-converted-to.pdf")
        if candidate.is_file():
            companion_pdf = candidate
            open_path = candidate

    try:
        document = pymupdf.open(open_path)
    except Exception as exc:
        if path.suffix.lower() == ".eps":
            raise RenderUnavailable(
                f"PyMuPDF cannot rasterise EPS directly ({path.name}); "
                "inspect the compiled PDF instead"
            ) from exc
        raise ValueError(f"cannot open figure {path.name}: {exc}") from exc

    try:
        if page < 1 or page > len(document):
            raise ValueError(f"page {page} out of range (1..{len(document)})")
        target = document[page - 1]

        # A figure file is usually a single page sized to the figure, but a
        # figure can also be a full page of a paper. Scale down anything huge so
        # the raster stays a sensible size for a reader.
        rect = target.rect
        effective = dpi
        longest = max(rect.width, rect.height) * dpi / 72.0
        if longest > max_dimension:
            effective = max(36, int(dpi * max_dimension / longest))

        pixmap = target.get_pixmap(dpi=effective)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        pixmap.save(str(destination))
        info = {
            "path": str(destination),
            "pages": len(document),
            "page": page,
            "width": pixmap.width,
            "height": pixmap.height,
            "dpi": effective,
            "bytes": destination.stat().st_size,
        }
        if companion_pdf is not None:
            info["companion_pdf"] = companion_pdf.name
        return info
    finally:
        document.close()


__all__ = [
    "Figure",
    "FigureGroup",
    "IMAGE_SUFFIXES",
    "MAX_FLATTENED_CHARS",
    "MAX_INCLUDE_DEPTH",
    "MAX_MEMBER_BYTES",
    "RASTER_SUFFIXES",
    "DEFAULT_MAX_CHARS",
    "TexDocument",
    "TexSourceError",
    "VECTOR_SUFFIXES",
    "chunk_text",
    "detect_format",
    "find_entry",
    "RenderUnavailable",
    "export_raster",
    "read_package",
    "render_figure",
    "resolve_figures",
    "splice",
    "strip_comments",
    "tex_files",
    "unpack",
]
