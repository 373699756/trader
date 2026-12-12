"""Read-only source inspection shared within one pytest worker.

Only inspect checkout sources that remain unchanged for the entire test run.
Tests exercising filesystem mutation must read their own temporary files.
"""

from __future__ import annotations

import ast
from functools import cache
from pathlib import Path


@cache
def ReadSourceText(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@cache
def ParseSourceTree(path: Path) -> ast.Module:
    return ast.parse(ReadSourceText(path), filename=str(path))
