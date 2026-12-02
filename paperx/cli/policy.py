"""Single exit-code policy shared by CLI handlers."""

from __future__ import annotations

from typing import Mapping, Optional

from ..core.health import SourceHealth
from .output import EXIT_NOT_FOUND, EXIT_OK, EXIT_PARTIAL, EXIT_USAGE

_CORPUS_MISS_KINDS = frozenset({"not_found", "not_available"})


def exit_code_for(
    kind: str,
    *,
    found: bool = True,
    health: Optional[Mapping[str, SourceHealth]] = None,
    has_source_errors: bool = False,
    has_failed_entries: bool = False,
    error_kind: str = "",
    strict: bool = False,
) -> int:
    """The single place that translates a command outcome into an exit code."""
    if error_kind == "usage":
        return EXIT_USAGE

    if kind in {"search", "watch-check"}:
        if error_kind in _CORPUS_MISS_KINDS:
            return EXIT_NOT_FOUND
        failed_sources = (
            any(not item.is_ok for item in health.values())
            if health is not None
            else False
        ) or has_source_errors
        if not failed_sources:
            return EXIT_OK
        if not found:
            return EXIT_PARTIAL
        return EXIT_PARTIAL if strict else EXIT_OK

    if kind == "search-batch":
        if has_failed_entries:
            return EXIT_PARTIAL
        if has_source_errors and strict:
            return EXIT_PARTIAL
        return EXIT_OK

    if kind == "graph":
        if error_kind:
            return EXIT_NOT_FOUND if error_kind in _CORPUS_MISS_KINDS else EXIT_PARTIAL
        return EXIT_OK if found else EXIT_NOT_FOUND

    if kind == "resolve":
        if found and not has_failed_entries:
            return EXIT_OK
        if found and has_failed_entries:
            return EXIT_PARTIAL
        if error_kind and error_kind not in _CORPUS_MISS_KINDS:
            return EXIT_PARTIAL
        return EXIT_NOT_FOUND

    if kind in {"fetch", "tex", "html"}:
        if found:
            return EXIT_OK
        if error_kind and error_kind not in _CORPUS_MISS_KINDS:
            return EXIT_PARTIAL
        return EXIT_NOT_FOUND

    if kind in {"watch-remove", "config-get", "config-unset"}:
        return EXIT_OK if found else EXIT_NOT_FOUND

    return EXIT_OK if found else EXIT_NOT_FOUND


__all__ = ["exit_code_for"]
