"""Console-script entry point.

'pyproject.toml' declares 'paperx = "paperx.cli.__main__:main"', so this module
must expose 'main'. It stays a two-line shim: argument handling lives in
'app.py', and the only thing that belongs here is turning the returned exit code
into a process exit status.
"""

from __future__ import annotations

import sys

from .app import main as _main


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return the process exit code."""
    return _main(argv)


if __name__ == "__main__":  # pragma: no cover - direct execution
    sys.exit(main())
