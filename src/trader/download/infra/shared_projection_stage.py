"""Write verified download projections, preserving unchanged files and installing the manifest last."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from trader.download.infra.company_shared_projection import COMPANY_FILES
from trader.download.infra.reference_shared_projection import REFERENCE_FILES
from trader.download.infra.shared_projection_file import DownloadManifest, SharedProjectionFile
from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.regular_file import ReadRegularFile

_MANIFEST = "manifest.json"
_FILE_LIMIT = 64 * 1024**2
_MANIFEST_LIMIT = 128 * 1024


def _exists(destination: Path) -> bool:
    if any(item.is_symlink() for item in (destination, *destination.parents)):
        raise ValueError("projection_symlink_forbidden")
    if not destination.parent.is_dir():
        raise ValueError("projection_existing_shared_root_required")
    return destination.exists()


def _require_entries(directory: Path, expected: tuple[str, ...]) -> None:
    if directory.is_symlink() or not directory.is_dir() or (
        {item.name for item in islice(directory.iterdir(), len(expected) + 1)} != set(expected)
    ):
        raise ValueError("projection_incomplete_destination")


def _read(path: Path) -> bytes:
    if path.lstat().st_nlink != 1:
        raise ValueError("projection_link_forbidden")
    return ReadRegularFile(path, maximum_bytes=_MANIFEST_LIMIT if path.name == _MANIFEST else _FILE_LIMIT)


def _first_batch(candidate: Path, destination: Path, names: tuple[str, ...], check: Callable[[], None]) -> None:
    for parent in {(candidate / name).parent for name in names}:
        SyncDirectory(parent)
    check()
    with ExitStack() as rollback:
        if _exists(destination):
            # On Windows a directory rename cannot replace an existing empty folder.
            _require_entries(destination, ())
            for entry in dict.fromkeys(Path(name).parts[0] for name in names):
                check()
                (candidate / entry).rename(destination / entry)
                rollback.callback(os.rename, destination / entry, candidate / entry)
            SyncDirectory(destination)
        else:
            candidate.rename(destination)
            rollback.callback(os.rename, destination, candidate)
            SyncDirectory(destination.parent)
        rollback.pop_all()


def _stage(
    destination: Path, changed: tuple[SharedProjectionFile, ...], *, existing: bool, check: Callable[[], None],
) -> tuple[str, ...]:
    """The caller owns the writer lock. Only replace files after all candidate bytes have been verified."""
    if not changed:
        return ()
    names = tuple(item.name for item in changed)
    with TemporaryDirectory(prefix=f".{destination.name}-", dir=destination.parent) as directory:
        candidate = Path(directory) / "candidate"
        candidate.mkdir()
        for item in changed:
            check()
            path = candidate / item.name
            path.parent.mkdir(exist_ok=True)
            with path.open("xb") as stream:
                stream.write(item.contents)
                stream.flush()
                os.fsync(stream.fileno())
            if _read(path) != item.contents:
                raise ValueError("projection_write_mismatch")
        check()
        if not existing:
            _first_batch(candidate, destination, names, check)
            return names
        if not _exists(destination):
            raise ValueError("projection_destination_changed")
        with ExitStack() as rollback:
            for index, name in enumerate(names):
                check()
                target = destination / name
                if (destination.is_symlink() or target.parent.is_symlink() or target.is_symlink()
                        or target.lstat().st_nlink != 1):
                    raise ValueError("projection_link_forbidden")
                backup = Path(directory) / str(index)
                backup.hardlink_to(target)
                rollback.callback(os.replace, backup, target)
                (candidate / name).replace(target)
                SyncDirectory(target.parent)
            rollback.pop_all()
    return names


def StageProjectionGroup(
    destination: Path, files: tuple[SharedProjectionFile, ...], deadline: float,
) -> tuple[str, ...]:
    """Write a single isolated group. Its caller builds the manifest separately."""
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("projection_timeout")

    names = tuple(item.name for item in files)
    if any(not name or Path(name).name != name or name == ".." for name in names) or len(set(names)) != len(names):
        raise ValueError("projection_invalid_filename")
    existing = _exists(destination)
    if existing:
        _require_entries(destination, names)
        files = tuple(item for item in files if _read(destination / item.name) != item.contents)
    return _stage(destination, files, existing=existing, check=check)


def _verify_batch(
    files: tuple[SharedProjectionFile, ...], manifest: bytes, check: Callable[[], None],
) -> datetime:
    """Reject another batch's manifest or a partial update left by an interrupted process."""
    if len(manifest) > _MANIFEST_LIMIT:
        raise ValueError("projection_manifest_too_large")
    check()
    calendar = next(item for item in files if item.name == "reference/calendar.json")
    try:
        document = json.loads(manifest)
        metadata = json.loads(calendar.contents)
    except RecursionError as exc:
        raise ValueError("projection_manifest_invalid") from exc
    if not isinstance(document, dict) or not isinstance(document.get("cutoff"), str):
        raise ValueError("projection_manifest_invalid")
    if not isinstance(metadata, dict) or not isinstance(metadata.get("reference"), dict):
        raise ValueError("projection_reference_mismatch")
    cutoff = datetime.fromisoformat(document["cutoff"])
    if cutoff.utcoffset() != timedelta(hours=8):
        raise ValueError("projection_cutoff_invalid")
    if DownloadManifest(files, cutoff, metadata["reference"]).contents != manifest:
        raise ValueError("projection_manifest_mismatch")
    check()
    return cutoff


def DownloadProjectionFiles(
    company: tuple[SharedProjectionFile, ...],
    reference: tuple[SharedProjectionFile, ...],
) -> tuple[SharedProjectionFile, ...]:
    """Bind the exact Company and reference groups to their relative manifest paths."""
    groups = (("company", company, COMPANY_FILES), ("reference", reference, REFERENCE_FILES))
    for _, group, expected in groups:
        if len(group) != len(expected) or {item.name for item in group} != set(expected):
            raise ValueError("projection_incomplete_group")
    return tuple(replace(item, name=f"{folder}/{item.name}") for folder, group, _ in groups for item in group)


def StageDownloadProjection(
    root: Path,
    company: tuple[SharedProjectionFile, ...],
    reference: tuple[SharedProjectionFile, ...],
    manifest: SharedProjectionFile,
    *,
    check: Callable[[], None],
) -> tuple[str, ...]:
    """Install only the complete local download set. Never replace other groups or an unverified predecessor."""
    check()
    if manifest.name != _MANIFEST or manifest.rows != 1:
        raise ValueError("projection_manifest_invalid")
    files = DownloadProjectionFiles(company, reference)
    cutoff = _verify_batch(files, manifest.contents, check)
    existing = _exists(root)
    if existing and not root.is_dir():
        raise ValueError("projection_incomplete_destination")
    existing = existing and next(root.iterdir(), None) is not None
    changed = (*files, manifest)
    if existing:
        _require_entries(root, ("company", "reference", _MANIFEST))
        _require_entries(root / "company", COMPANY_FILES)
        _require_entries(root / "reference", REFERENCE_FILES)
        previous_manifest = _read(root / _MANIFEST)
        previous = []
        for item in files:
            check()
            raw = _read(root / item.name)
            previous.append(SharedProjectionFile(item.name, raw, raw.count(b"\n")))
        if _verify_batch(tuple(previous), previous_manifest, check) > cutoff:
            raise ValueError("projection_cutoff_regression")
        changed = tuple(item for item, old in zip(files, previous, strict=True) if item.contents != old.contents)
        if previous_manifest != manifest.contents:
            changed = (*changed, manifest)
    return _stage(root, changed, existing=existing, check=check)


__all__ = ["DownloadProjectionFiles", "StageDownloadProjection", "StageProjectionGroup"]
