"""Pytest bootstrap: make the in-repo ``src`` layout importable without PYTHONPATH.

The project is a zero-dependency standard-library package laid out under
``src/``; the documented unittest entry point sets ``PYTHONPATH=src``.  This
conftest keeps ``pytest`` invocations working from the repository root (or when
collecting ``tests/`` by path) as well.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
