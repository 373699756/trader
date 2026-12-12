"""Scalar bounds shared by company source and publication reports."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping


def BoundedText(value: object, limit: int = 160) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def FiniteNumber(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def BoundedCount(value: object, maximum: int) -> int | None:
    return value if type(value) is int and 0 <= value <= maximum else None


def ConfigurationHash(source: Mapping[str, object]) -> str | None:
    value = source.get("runtime_configuration_sha256")
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None else None
