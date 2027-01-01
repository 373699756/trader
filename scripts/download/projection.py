"""Stage verified projection files only in an isolated work tree, preserving unchanged files."""

from __future__ import annotations

import time
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.core.paths import ExternalPath
from scripts.download.company.output_paths import RequireIsolatedReplay
from trader.download.infra.shared_projection_file import SharedProjectionFile
from trader.infra.regular_file import ReadRegularFile


def ExternalProjectionPath(path: Path, option: str, protected: tuple[Path, ...]) -> Path:
    supplied = path.expanduser()
    if any(item.is_symlink() for item in (supplied, *supplied.parents)):
        raise ValueError("projection_symlink_forbidden")
    resolved = ExternalPath(supplied, option)
    if resolved is None:
        raise ValueError("projection_path_required")
    RequireIsolatedReplay(resolved, protected)
    return resolved


def _changes(destination: Path, files: tuple[SharedProjectionFile, ...]) -> tuple[SharedProjectionFile, ...]:
    if destination.is_symlink():
        raise ValueError("projection_symlink_forbidden")
    if not destination.exists():
        return files
    if not destination.is_dir() or (
        {item.name for item in islice(destination.iterdir(), len(files) + 1)} != {item.name for item in files}
    ):
        raise ValueError("projection_incomplete_destination")
    return tuple(item for item in files if ReadRegularFile(
        destination / item.name, maximum_bytes=64 * 1024**2,
    ) != item.contents)


def _stage(destination: Path, changed: tuple[SharedProjectionFile, ...], deadline: float) -> None:
    """Install in a private work tree only. Leave the batch marker and activation to the batch owner."""
    if not changed:
        return
    with TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as directory:
        candidate = Path(directory) / "candidate"
        previous = Path(directory) / "previous"
        candidate.mkdir()
        for item in changed:
            with (candidate / item.name).open("xb") as stream:
                stream.write(item.contents)
            if ReadRegularFile(candidate / item.name, maximum_bytes=64 * 1024**2) != item.contents:
                raise ValueError("projection_write_mismatch")
        if time.monotonic() >= deadline:
            raise TimeoutError("projection_timeout")
        if not destination.exists():
            candidate.rename(destination)
            return
        previous.mkdir()
        installed: list[str] = []
        try:
            for item in changed:
                target = destination / item.name
                (previous / item.name).hardlink_to(target)
                (candidate / item.name).replace(target)
                installed.append(item.name)
        except (OSError, KeyboardInterrupt):
            for name in reversed(installed):
                (previous / name).replace(destination / name)
            raise


def StageProjectionGroup(
    destination: Path, files: tuple[SharedProjectionFile, ...], deadline: float,
) -> tuple[str, ...]:
    if not destination.parent.is_dir():
        raise ValueError("projection_existing_shared_root_required")
    changed = _changes(destination, files)
    _stage(destination, changed, deadline)
    return tuple(item.name for item in changed)


__all__ = ["ExternalProjectionPath", "StageProjectionGroup"]
