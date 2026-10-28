"""The CLI layer: argument mapping and rendering, nothing else.

Rules this layer follows:

* no business logic -- if it decides *what* to search, fetch or parse, it
  belongs in the layer below;
* no formatting outside 'output.py', so '--json' cannot drift from the table
  view;
* no tracebacks at users -- unexpected errors become a one-line message plus a
  non-zero exit, and 'PAPERX_DEBUG=1' re-raises for development.
"""

from __future__ import annotations

from .app import build_parser, main, render
from .output import EXIT_NOT_FOUND, EXIT_OK, EXIT_USAGE, Output

__all__ = [
    "EXIT_NOT_FOUND",
    "EXIT_OK",
    "EXIT_USAGE",
    "Output",
    "build_parser",
    "main",
    "render",
]
