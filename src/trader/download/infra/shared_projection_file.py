"""Canonical, bounded-by-source output shared by the Company and reference projections."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field

from trader.infra.serialization.canonical import CanonicalJsonBytes


@dataclass(frozen=True, slots=True)
class SharedProjectionFile:
    name: str
    contents: bytes = field(repr=False)
    rows: int

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.contents).hexdigest()


def BuildProjectionFile(
    name: str, rows: Iterable[Mapping[str, object]], check: Callable[[], None],
) -> SharedProjectionFile:
    # Retain published precision. Display rounding belongs to the UI.
    payload = bytearray()
    count = 0
    for row in rows:
        check()
        payload.extend(CanonicalJsonBytes(row, ascii_only=False))
        payload.append(10)
        count += 1
    if name.endswith(".json") and count != 1:
        raise ValueError("projection_single_object_required")
    return SharedProjectionFile(name, bytes(payload), count)


__all__ = ["BuildProjectionFile", "SharedProjectionFile"]
