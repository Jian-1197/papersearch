"""Drift guard: the shipped Agent skill must match the real CLI surface.

The skill package is distributed on its own (``paperx-skill-<tag>.zip``), so a
stale option list there is worse than a stale README: an agent reading it will
call flags that no longer exist.  These tests compare ``reference.md`` against
``build_parser()`` and fail on either direction of drift.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

import pytest

from paperx.cli.parser import build_parser

SKILL_DIR = Path(__file__).resolve().parents[1] / "skills" / "paperx"
SKILL_MD = SKILL_DIR / "SKILL.md"
REFERENCE_MD = SKILL_DIR / "reference.md"

_FLAG_RE = re.compile(r"(?<![\w-])--([a-z][a-z0-9]*(?:-[a-z0-9]+)*)")
_SHORT_FLAG_RE = re.compile(r"(?<![\w-])-([a-z])(?=[ ,]|$)", re.MULTILINE)
_USAGE_RE = re.compile(r"^usage: paperx ([a-z][a-z0-9 -]*?)(?: \[| -|$)", re.MULTILINE)

#: ``-s SOURCES, --sources SOURCES`` (Python <= 3.12) collapsed to the
#: ``-s, --sources SOURCES`` form Python 3.13 prints (gh-101599 / gh-103372).
_DUP_METAVAR_RE = re.compile(r"(?<![-\w])(-[A-Za-z])\s+\S+,\s+(?=--)")


def _canonical_invocation(text: str) -> str:
    """Render short options the same way on every supported Python.

    3.13 stopped repeating the metavar after *each* option name.  The short
    flag never carries a metavar of its own -- argparse derives both from one
    ``args_string`` -- so collapsing it loses nothing: a renamed metavar still
    shows up on the long option, and the usage line is untouched.
    """
    return _DUP_METAVAR_RE.sub(r"\1, ", text)


#: Flags that only exist as text (they belong to other tools or to shell usage),
#: never to ``paperx`` itself.
_EXTERNAL_FLAGS = frozenset()


def _walk(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()):
    """Yield ``(command_path, flags)`` for every parser in the command tree."""
    yield prefix, {opt for action in parser._actions for opt in action.option_strings}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _walk(sub, (*prefix, name))


def _documented_flags(text: str) -> set[str]:
    long_flags = {f"--{name}" for name in _FLAG_RE.findall(text)}
    short_flags = {f"-{name}" for name in _SHORT_FLAG_RE.findall(text)}
    return (long_flags | short_flags) - _EXTERNAL_FLAGS


@pytest.fixture(scope="module")
def cli_flags() -> set[str]:
    flags: set[str] = set()
    for _path, options in _walk(build_parser()):
        flags |= options
    return flags


@pytest.fixture(scope="module")
def reference_text() -> str:
    return REFERENCE_MD.read_text(encoding="utf-8")


def test_skill_package_is_complete() -> None:
    assert SKILL_MD.is_file()
    assert REFERENCE_MD.is_file()


def _frontmatter_value(block: str, key: str) -> str:
    """Read a scalar or folded (``>-``) frontmatter value without a YAML dep."""
    match = re.search(rf"^{key}:[ \t]*(.*)$", block, re.MULTILINE)
    if not match:
        return ""
    inline = match.group(1).strip()
    if inline and not inline.startswith((">", "|")):
        return inline
    collected: list[str] = []
    for line in block[match.end() :].splitlines():
        if not line.strip():
            continue
        if not line.startswith((" ", "\t")):
            break
        collected.append(line.strip())
    return " ".join(collected)


def test_frontmatter_matches_directory() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter"
    block = text.split("---", 2)[1]
    assert re.search(r"^name:\s*paperx\s*$", block, re.MULTILINE), "name must match the directory"
    description = _frontmatter_value(block, "description")
    assert len(description) > 40, "description must say what the skill does and when to use it"


def test_reference_documents_every_flag(cli_flags: set[str], reference_text: str) -> None:
    documented = _documented_flags(reference_text)
    missing = sorted(cli_flags - documented)
    assert not missing, f"reference.md is missing CLI flags: {', '.join(missing)}"


def test_reference_has_no_phantom_flags(cli_flags: set[str], reference_text: str) -> None:
    documented = _documented_flags(reference_text)
    phantom = sorted(documented - cli_flags)
    assert not phantom, (
        "reference.md documents flags the CLI does not accept: " + ", ".join(phantom)
    )


def test_reference_has_usage_block_per_command(reference_text: str) -> None:
    documented = {
        " ".join(match.split()).strip() for match in _USAGE_RE.findall(reference_text)
    }
    expected = {" ".join(path) for path, _flags in _walk(build_parser()) if path}
    missing = sorted(expected - documented)
    assert not missing, f"reference.md lacks a --help usage block for: {', '.join(missing)}"


def test_documented_help_blocks_match_argparse(monkeypatch, reference_text: str) -> None:
    """Every fenced ``usage:`` block must equal the parser's own help text.

    ``reference.md`` is distributed inside the skill zip, so an option list that
    has drifted from ``build_parser()`` sends agents after flags that do not
    exist. Comparing the whole block (not just the usage line) also catches
    stale help strings and missing subcommand options.
    """
    monkeypatch.setenv("COLUMNS", "80")

    parsers: dict[tuple[str, ...], argparse.ArgumentParser] = {}
    for path, _flags in _walk(build_parser()):
        parsers[path] = _parser_at(path)

    blocks = re.findall(r"```\n(usage: paperx.*?)```", reference_text, re.DOTALL)
    assert blocks, "reference.md must contain fenced --help blocks"

    mismatches: list[str] = []
    for block in blocks:
        first = block.splitlines()[0].strip()
        match = re.match(r"usage: paperx ([a-z][a-z0-9 -]*?)(?: \[| -|$)", first)
        if match is not None:
            path = tuple(match.group(1).split())
        elif first.startswith("usage: paperx [-h]"):
            path = ()
        else:
            mismatches.append(f"{first}: unrecognised usage line")
            continue
        parser = parsers.get(path)
        if parser is None:
            mismatches.append(f"{' '.join(path)}: no such command")
            continue
        documented = _canonical_invocation(" ".join(block.split()))
        live = _canonical_invocation(" ".join(parser.format_help().split()))
        if documented != live:
            mismatches.append(f"{' '.join(path)}: help text differs from argparse")
    assert not mismatches, "reference.md help blocks drifted:\n" + "\n".join(mismatches)


def _parser_at(path: tuple[str, ...]) -> argparse.ArgumentParser:
    parser = build_parser()
    for name in path:
        sub = next(
            action
            for action in parser._actions
            if isinstance(action, argparse._SubParsersAction)
        )
        parser = sub.choices[name]
    return parser


def test_skill_mentions_install_command_for_standalone_distribution() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "uv tool install" in text, "the zip is distributed without README.md"


def test_no_stale_batch_merge_fuzzy_claims() -> None:
    for path in (SKILL_MD, REFERENCE_MD):
        text = path.read_text(encoding="utf-8")
        assert "未接入" not in text, f"{path.name} still claims search-batch lacks a feature"
        assert "不支持 `merge_fuzzy`" not in text
        assert "不支持 `--merge-fuzzy`" not in text


def test_skill_documents_batch_resume_states() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    for token in ("`empty`", "`--trust-empty`", "`partial`"):
        assert token in text, f"SKILL.md must document search-batch state {token}"


def test_reference_has_no_stale_version_pin(reference_text: str) -> None:
    assert "paperx 0.1.0" not in reference_text
