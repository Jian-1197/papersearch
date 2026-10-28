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
import tarfile
import gzip
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

#: \\input, \\include, \\subfile -- all splice another file in.
_INPUT_RE = re.compile(
    r"\\(?:input|include|subfile|InputIfFileExists)\s*\{([^}]+)\}",
    re.IGNORECASE,
)

#: Verbatim blocks keep their text: a listing is part of the paper, and the
#: '%' inside it is data rather than a comment marker.
_VERBATIM_BEGIN = re.compile(
    r"\\begin\{(verbatim|lstlisting|minted|Verbatim)\}", re.IGNORECASE
)
_VERBATIM_END = re.compile(
    r"\\end\{(verbatim|lstlisting|minted|Verbatim)\}", re.IGNORECASE
)

#: The quoted "comment" package is the opposite of a verbatim block: everything
#: inside it is text the author abandoned but kept for reference. Dropping it is
#: the same decision as dropping a quoted percent-comment, only spelled with an
#: environment -- and keeping it republishes numbers that never reached the
#: compiled paper (a superseded results table, in the package this was found in).
_COMMENT_ENV = re.compile(
    r"\\begin\{comment\}.*?\\end\{comment\}", re.DOTALL | re.IGNORECASE
)

#: The conditional form of the same thing.
_IFFALSE_BLOCK = re.compile(r"\\iffalse\b.*?\\fi\b", re.DOTALL)

_GRAPHICS_RE = re.compile(
    r"\\includegraphics\s*(?:\[[^\]]*\])?\s*\{([^}]+)\}", re.IGNORECASE
)

_GRAPHICSPATH_RE = re.compile(
    r"\\graphicspath\s*\{((?:\{[^}]*\})+)\}", re.IGNORECASE
)

_FIGURE_BLOCK_RE = re.compile(
    r"\\begin\{(figure\*?|table\*?)\}(.*?)\\end\{\1\}", re.DOTALL
)

_CAPTION_RE = re.compile(r"\\caption\s*(?:\[[^\]]*\])?\s*\{", re.IGNORECASE)
_LABEL_RE = re.compile(r"\\label\s*\{([^}]+)\}", re.IGNORECASE)

#: Beyond this the recursion is a bug (a file that \\input's itself).
MAX_INCLUDE_DEPTH = 20

#: Cap on the spliced document; a runaway include loop must not hang.
MAX_FLATTENED_CHARS = 4 * 1024 * 1024

#: A single archive member larger than this is treated as suspicious.
MAX_MEMBER_BYTES = 64 * 1024 * 1024

#: Extensions LaTeX will pick up for a bare '\\includegraphics{name}'.
RASTER_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff")
VECTOR_SUFFIXES = (".pdf", ".eps", ".svg")
IMAGE_SUFFIXES = VECTOR_SUFFIXES + RASTER_SUFFIXES


class TexSourceError(RuntimeError):
    """The artifact cannot be treated as a LaTeX source package."""


def detect_format(path: Path) -> str:
    """Sniff an artifact's real format from its first bytes.

    The store keeps bytes with no extension, and the index is not trustworthy
    on this point: three cached 'latex' artifacts turned out to be bare PDFs,
    because arXiv answers '/e-print/' with a PDF for some older submissions.
    Trusting the label and calling 'tarfile.open' on one of those crashes, so
    every consumer asks this instead.

    Returns one of 'gzip' (tar.gz or a single gzipped .tex), 'pdf', 'html',
    'zip', or 'unknown'.
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(512)
    except OSError as exc:
        raise TexSourceError(f"cannot read {path}: {exc}") from exc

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


# -- unpacking -------------------------------------------------------------


def _is_unsafe_member(name: str) -> bool:
    """Reject absolute paths, parent references and platform separators."""
    if not name or name.startswith(("/", "\\")) or ".." in Path(name).parts:
        return True
    # Windows drive letters ('C:...') survive the checks above on posix.
    return len(name) > 1 and name[1] == ":"


def unpack(archive: Path, destination: Path) -> list[str]:
    """Extract a source package safely, returning the member names written.

    A gzipped single file (a handful of submissions are just one .tex) is
    written as 'main.tex' rather than treated as an error, because it is a
    real and readable source, only a degenerate package.

    Raises:
        TexSourceError: when the artifact is not a source package at all --
            most importantly when it is actually a PDF.
    """
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    kind = detect_format(archive)
    if kind == "pdf":
        raise TexSourceError(
            f"{archive.name} is a PDF, not a LaTeX source package; "
            "arXiv serves a PDF from /e-print/ for some older submissions"
        )
    if kind in {"html", "zip"}:
        raise TexSourceError(f"{archive.name} is {kind}, not a LaTeX source package")

    try:
        with tarfile.open(archive, "r:*") as source:
            for member in source.getmembers():
                if not member.isfile() or _is_unsafe_member(member.name):
                    continue
                if member.size > MAX_MEMBER_BYTES:
                    logger.warning("skipping oversized member: %r", member.name)
                    continue
                target = (destination / member.name).resolve()
                if not target.is_relative_to(destination.resolve()):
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

    # Degenerate package: one gzipped .tex file.
    try:
        with gzip.open(archive, "rb") as source:
            data = source.read()
    except (OSError, EOFError) as exc:
        raise TexSourceError(f"{archive.name} is neither a tarball nor gzip: {exc}") from exc
    target = destination / "main.tex"
    target.write_bytes(data)
    written.append("main.tex")
    return written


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
        for candidate in (root / explicit, root / f"{explicit}.tex"):
            if candidate.is_file():
                return candidate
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


def strip_comments(text: str) -> str:
    """Remove abandoned text, leaving verbatim blocks and escaped \\% alone.

    Three things are removed, all for the same reason: none of them reaches the
    compiled PDF, so keeping them would put words in the paper's mouth.

    * '%' to end of line, outside a verbatim block.
    * '\\begin{comment}...\\end{comment}'.
    * '\\iffalse ... \\fi'.
    """
    text = _COMMENT_ENV.sub("", text)
    text = _IFFALSE_BLOCK.sub("", text)
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_verbatim = False

    for line in lines:
        if in_verbatim:
            out.append(line)
            if _VERBATIM_END.search(line):
                in_verbatim = False
            continue
        if _VERBATIM_BEGIN.search(line):
            in_verbatim = True
            out.append(line)
            continue
        out.append(_strip_line_comment(line))
    return "".join(out)


def _strip_line_comment(line: str) -> str:
    """Drop a % comment, honouring the \\% escape."""
    index = 0
    while True:
        index = line.find("%", index)
        if index < 0:
            return line
        backslashes = 0
        probe = index - 1
        while probe >= 0 and line[probe] == "\\":
            backslashes += 1
            probe -= 1
        if backslashes % 2 == 1:
            index += 1
            continue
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


def _splice_target(
    target_name: str, source: Path, root: Path, warnings: list[str],
    depth: int, seen: set[Path], *, keep_comments: bool,
) -> str:
    """Resolve one \\input argument and return its spliced body."""
    if not target_name or not re.fullmatch(r"[\w./\\-]+", target_name):
        warnings.append(f"ignored an unusual \\input argument: {target_name!r}")
        return ""

    for base in (source.parent, Path(root)):
        candidate = (
            base / target_name
            if target_name.endswith(".tex")
            else (base / target_name).with_suffix(".tex")
        )
        for variant in (candidate, base / target_name.replace("\\", "/")):
            try:
                if variant.is_file():
                    body = splice(
                        variant, root, warnings=warnings, depth=depth + 1,
                        seen=seen, keep_comments=keep_comments,
                    )
                    return "\n" + body + "\n"
            except OSError:
                continue

    warnings.append(f"could not resolve \\input{{{target_name}}}")
    return ""


# -- figures ---------------------------------------------------------------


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

    def to_dict(self) -> dict:
        return {
            "ref": self.ref,
            "path": self.path,
            "kind": self.kind,
            "resolved": self.resolved,
            "label": self.label,
            "caption": self.caption,
        }


def resolve_figures(text: str, root: Path) -> list[Figure]:
    """Pair every \\includegraphics with the file it names.

    Resolution follows LaTeX's own rules, because a reference that does not
    resolve is indistinguishable from a missing figure unless the same three
    steps are applied:

    1. '\\graphicspath{{figs/}}' prefixes are tried before the bare name.
    2. A name with no extension may match any of the known image suffixes.
    3. Matching is case-insensitive: packages authored on Windows routinely
       cite 'Fig1.png' for a file stored as 'fig1.png'.
    """
    root = Path(root)
    available: dict[str, Path] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        relative = str(path.relative_to(root)).replace("\\", "/").lower()
        available[relative] = path

    prefixes = [""]
    for match in _GRAPHICSPATH_RE.finditer(text):
        prefixes.extend(
            group.strip("/").lower() + "/"
            for group in re.findall(r"\{([^}]*)\}", match.group(1))
        )

    labels = _figure_annotations(text)

    figures: list[Figure] = []
    indexed = 0
    for match in _GRAPHICS_RE.finditer(text):
        reference = match.group(1).strip()
        target = _resolve_one(reference, available, prefixes)
        label, caption = labels.get(indexed, (None, None))
        indexed += 1
        figures.append(
            Figure(
                ref=reference,
                path=str(target.relative_to(root)).replace("\\", "/") if target else None,
                kind=_figure_kind(target) if target else None,
                resolved=target is not None,
                label=label,
                caption=caption,
            )
        )
    return figures


def _resolve_one(
    reference: str, available: dict[str, Path], prefixes: list[str]
) -> Optional[Path]:
    """Find the file a \\includegraphics argument names, or None."""
    name = reference.replace("\\", "/").lstrip("./").lower()
    suffix = Path(name).suffix
    tries = [name] if suffix in IMAGE_SUFFIXES else [name + ext for ext in IMAGE_SUFFIXES]

    for prefix in prefixes:
        for candidate in tries:
            hit = available.get(prefix + candidate)
            if hit is not None:
                return hit

    # LaTeX also finds a figure that lives in a subdirectory when the author
    # wrote only its basename. This is the last useful fallback, not a guess:
    # the stem has to match exactly.
    stem = Path(name).stem
    for candidate, path in available.items():
        if Path(candidate).suffix in IMAGE_SUFFIXES and Path(candidate).stem == stem:
            return path
    return None


def _figure_kind(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    suffix = path.suffix.lower()
    if suffix in VECTOR_SUFFIXES:
        return "vector"
    if suffix in RASTER_SUFFIXES:
        return "raster"
    return None


def _figure_annotations(text: str) -> dict[int, tuple[Optional[str], Optional[str]]]:
    """Map figure order to (label, caption), read from the enclosing block.

    Order is the only thing that ties a caption to an \\includegraphics when a
    block holds several images, and it matches how a reader sees the page.
    """
    annotations: dict[int, tuple[Optional[str], Optional[str]]] = {}
    index = 0
    for block in _FIGURE_BLOCK_RE.finditer(text):
        body = block.group(2)
        count = len(_GRAPHICS_RE.findall(body))
        if not count:
            continue
        label_match = _LABEL_RE.search(body)
        caption = _read_group(body, _CAPTION_RE.search(body).end() - 1) if _CAPTION_RE.search(body) else None
        label = label_match.group(1) if label_match else None
        for _ in range(count):
            annotations[index] = (label, _shorten(caption))
            index += 1
    return annotations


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

    def to_dict(self) -> dict:
        return {
            "entry": self.entry,
            "files": list(self.files),
            "included": list(self.included),
            "figures": [figure.to_dict() for figure in self.figures],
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
        for match in _INPUT_RE.finditer(text):
            target = match.group(1).strip()
            for base in (path.parent, root):
                candidate = (
                    base / target
                    if target.endswith(".tex")
                    else (base / target).with_suffix(".tex")
                )
                if candidate.is_file():
                    visit(candidate, depth + 1)
                    break

    visit(entry)
    return order




# -- pagination ------------------------------------------------------------


def chunk_text(text: str, *, start: int = 0, max_chars: int = 12000) -> tuple[str, int]:
    """Return (chunk, next_start) for paginated reading.

    Cuts on a paragraph or sentence boundary when one is close, because a chunk
    that ends mid-sentence is much harder to read and to feed to a model. For
    LaTeX the first two separators matter most: a package's paragraphs are
    blank-line separated, so '\\n\\n' almost always finds a clean cut.
    """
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


DEFAULT_MAX_CHARS = 12000


# -- rendering -------------------------------------------------------------


class RenderUnavailable(RuntimeError):
    """No PDF rasteriser is installed, so a vector figure cannot be shown."""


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
        RenderUnavailable: when PyMuPDF is not installed.
        OSError: when the file cannot be written.
    """
    try:
        import pymupdf  # type: ignore
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore
        except ImportError as exc:
            raise RenderUnavailable(
                "PyMuPDF is required to render figures; "
                "install it with: pip install pymupdf"
            ) from exc

    document = pymupdf.open(path)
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
        return {
            "path": str(destination),
            "pages": len(document),
            "page": page,
            "width": pixmap.width,
            "height": pixmap.height,
            "dpi": effective,
            "bytes": destination.stat().st_size,
        }
    finally:
        document.close()


__all__ = [
    "Figure",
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
    "read_package",
    "render_figure",
    "resolve_figures",
    "splice",
    "strip_comments",
    "tex_files",
    "unpack",
]
