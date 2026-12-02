"""CLI entry point and top-level error boundary."""

from __future__ import annotations

import os
from typing import Optional, Sequence

from .output import EXIT_OK, EXIT_USAGE, Output
from .parser import build_parser
from .renderers import render


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Entry point. Returns an exit code rather than exiting, so it is testable."""
    parser = build_parser()

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_OK
        return EXIT_USAGE if code != 0 else EXIT_OK

    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_USAGE

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return EXIT_USAGE

    output = Output("json" if args.json_output else "table")

    try:
        outcome = handler(args)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else EXIT_USAGE
    except KeyboardInterrupt:
        output.error("interrupted")
        return 130
    except Exception as exc:  # noqa: BLE001 - a CLI must not traceback at users
        if _debug_enabled():
            raise
        output.error(f"{type(exc).__name__}: {exc}")
        return EXIT_USAGE

    render(outcome, output)
    return outcome.exit_code


def _debug_enabled() -> bool:
    return bool(os.environ.get("PAPERX_DEBUG"))


__all__ = ["build_parser", "main", "render"]
