#!/usr/bin/env python3
"""Compatibility wrapper delegating to the installable `summarizer` package CLI."""

from pathlib import Path
import sys

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from summarizer.cli import main

if __name__ == "__main__":
    sys.exit(main())
