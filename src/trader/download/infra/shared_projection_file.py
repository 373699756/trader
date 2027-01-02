"""Canonical, bounded-by-source output shared by the Company and reference projections."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from trader.infra.serialization.canonical import CanonicalJsonBytes
from trader.infra.serialization.shared_manifest import ManifestEntry, SharedManifestDocument


def ProjectionDependencies(path: str) -> tuple[str, ...]:
    if path in ("company/risks.jsonl", "company/unlock.jsonl"):
        return ("company/coverage.jsonl",)
    if path in ("meta/st.jsonl", "meta/industry.jsonl"):
        return ("meta/securities.jsonl",)
    return ()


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


def DownloadManifest(
    files: tuple[SharedProjectionFile, ...], cutoff: datetime, reference: Mapping[str, object],
) -> SharedProjectionFile:
    entries = tuple(
        ManifestEntry(item.name, item.sha256, len(item.contents), item.rows, ProjectionDependencies(item.name))
        for item in files
    )
    document = SharedManifestDocument(cutoff, entries, reference)
    return SharedProjectionFile("manifest.json", CanonicalJsonBytes(document, ascii_only=False), 1)


__all__ = ["BuildProjectionFile", "DownloadManifest", "ProjectionDependencies", "SharedProjectionFile"]
