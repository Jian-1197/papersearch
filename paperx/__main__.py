"""Package entry point enabling 'python -m paperx'."""

from __future__ import annotations

import sys

from .cli.__main__ import main

if __name__ == "__main__":  # pragma: no cover - direct execution
    sys.exit(main())
