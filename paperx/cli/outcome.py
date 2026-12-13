"""The data passed from a command handler to the renderer."""

from dataclasses import dataclass
from typing import Any

from .output import EXIT_OK, EXIT_USAGE


@dataclass(slots=True)
class Outcome:
    """What a handler produced: data for the renderer and an exit code."""

    payload: Any = None
    exit_code: int = EXIT_OK
    message: str = ""
    #: Set when the payload needs a bespoke rendering (e.g. chunk pagination).
    kind: str = ""


def usage_error(message: str) -> int:
    """Print a usage error to stderr and return the usage exit code."""
    import sys

    print(f"error: {message}", file=sys.stderr)
    return EXIT_USAGE
