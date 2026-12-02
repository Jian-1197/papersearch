"""The CLI layer: argument mapping and rendering, nothing else."""

from __future__ import annotations

from .app import main
from .output import EXIT_NOT_FOUND, EXIT_OK, EXIT_USAGE, Output
from .parser import build_parser
from .renderers import render

__all__ = [
    "EXIT_NOT_FOUND",
    "EXIT_OK",
    "EXIT_USAGE",
    "Output",
    "build_parser",
    "main",
    "render",
]
