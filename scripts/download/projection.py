"""Validate paths for isolated download projections."""

from __future__ import annotations

from pathlib import Path

from scripts.core.paths import ExternalPath
from scripts.download.company.output_paths import RequireIsolatedReplay


def ExternalProjectionPath(path: Path, option: str, protected: tuple[Path, ...]) -> Path:
    supplied = path.expanduser()
    if any(item.is_symlink() for item in (supplied, *supplied.parents)):
        raise ValueError("projection_symlink_forbidden")
    resolved = ExternalPath(supplied, option)
    if resolved is None:
        raise ValueError("projection_path_required")
    RequireIsolatedReplay(resolved, protected)
    return resolved


__all__ = ["ExternalProjectionPath"]
