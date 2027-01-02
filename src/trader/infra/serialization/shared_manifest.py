"""Canonical file inventory shared by download output and the offline batch verifier."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    path: str
    sha256: str
    size: int
    rows: int
    dependencies: tuple[str, ...]


def SharedManifestDocument(
    cutoff: datetime, files: tuple[ManifestEntry, ...], reference: Mapping[str, object] | None,
) -> dict[str, object]:
    return {
        "cutoff": cutoff.isoformat(), "reference": reference,
        "files": [
            {"path": item.path, "sha256": item.sha256, "bytes": item.size, "rows": item.rows,
             "dependencies": item.dependencies}
            for item in sorted(files, key=lambda entry: entry.path)
        ],
    }


__all__ = ["ManifestEntry", "SharedManifestDocument"]
