"""Bounded local share reads and serialized, manifest-last updates for independent producers."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from trader.infra.atomic_files.json import SyncDirectory
from trader.infra.process_lock import ProcessLock
from trader.infra.regular_file import OpenRegularFile
from trader.infra.serialization.canonical import CanonicalJsonBytes, ContentHash
from trader.infra.serialization.shared_manifest import (
    DecodeShareManifest,
    ManifestEntry,
    ProjectionDependencies,
    ReadCalendarMetadata,
    ReadShareTrainingTime,
    RequireSharePaths,
    ShareManifest,
    ShareSizeLimit,
    SharedManifestDocument,
)

_MANIFEST = "manifest.json"


@dataclass(frozen=True, slots=True)
class ShareFile:
    path: str
    contents: bytes = field(repr=False)

    def entry(self) -> ManifestEntry:
        rows = 1
        if self.path.endswith(".jsonl"):
            if self.contents and not self.contents.endswith(b"\n"):
                raise ValueError("share_unterminated_row")
            rows = self.contents.count(b"\n")
        return ManifestEntry(self.path, hashlib.sha256(self.contents).hexdigest(), len(self.contents),
                             rows, ProjectionDependencies(self.path))


@dataclass(frozen=True, slots=True)
class ShareSnapshot:
    identity: str
    cutoff: datetime
    download_cutoff: datetime | None
    files: tuple[ShareFile, ...]

    def content(self, path: str) -> bytes:
        for item in self.files:
            if item.path == path:
                return item.contents
        raise KeyError(path)


def _require_root(root: Path) -> None:
    if ".." in root.parts or any(item.is_symlink() for item in (root, *root.parents)):
        raise ValueError("projection_symlink_forbidden")
    if root.exists() and not root.is_dir():
        raise ValueError("projection_incomplete_destination")


def _require_entries(directory: Path, expected: set[str]) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("projection_incomplete_destination")
    with os.scandir(directory) as entries:
        if {item.name for item in islice(entries, len(expected) + 1)} != expected:
            raise ValueError("projection_incomplete_destination")


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("projection_link_forbidden")
    return info


def _read(path: Path, limit: int, check: Callable[[], None]) -> bytes:
    _regular(path)
    with OpenRegularFile(path, maximum_bytes=limit, check=check) as stream:
        return stream.read()


def _inventory(root: Path, check: Callable[[], None]) -> tuple[str, ShareManifest] | None:
    check()
    _require_root(root)
    if not root.exists():
        return None
    with os.scandir(root) as entries:
        if next(entries, None) is None:
            return None
    raw = _read(root / _MANIFEST, ShareSizeLimit(_MANIFEST), check)
    manifest = DecodeShareManifest(raw)
    children: dict[Path, set[str]] = {root: {_MANIFEST}}
    for item in manifest.entries:
        path = root / item.path
        while path != root:
            children.setdefault(path.parent, set()).add(path.name)
            path = path.parent
    for folder in sorted(children, key=lambda entry: len(entry.parts)):
        _require_entries(folder, children[folder])
    stamps = []
    for name, size in ((_MANIFEST, len(raw)), *((item.path, item.size) for item in manifest.entries)):
        info = _regular(root / name)
        if info.st_size != size:
            raise ValueError("share_file_size_mismatch")
        stamps.append((name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    identity = ContentHash((hashlib.sha256(raw).hexdigest(), stamps))
    return identity, manifest


def ReadShareIdentity(root: Path, *, check: Callable[[], None] = lambda: None) -> str | None:
    """Detect file or manifest changes cheaply. An identity alone does not validate file contents."""
    result = _inventory(root, check)
    return result[0] if result else None


def _verified_file(root: Path, item: ManifestEntry, cutoff: datetime, check: Callable[[], None]) -> ShareFile:
    contents = _read(root / item.path, max(1, item.size), check)
    current = ShareFile(item.path, contents)
    if current.entry() != item:
        raise ValueError("share_file_mismatch")
    if item.path.endswith("/metadata.json") and ReadShareTrainingTime(contents) > cutoff:
        raise ValueError("share_model_after_cutoff")
    return current


def _read_snapshot(root: Path, check: Callable[[], None], *, download_only: bool) -> ShareSnapshot | None:
    result = _inventory(root, check)
    if result is None:
        return None
    identity, manifest = result
    if download_only and manifest.download_cutoff is None:
        return None
    files = tuple(
        _verified_file(root, item, manifest.cutoff, check) for item in manifest.entries
        if not download_only or not item.path.startswith("models/")
    )
    snapshot = ShareSnapshot(identity, manifest.cutoff, manifest.download_cutoff, files)
    if manifest.meta is not None:
        reference = ReadCalendarMetadata(snapshot.content("meta/calendar.json"))
        if CanonicalJsonBytes(reference) != manifest.meta:
            raise ValueError("share_calendar_mismatch")
    if ReadShareIdentity(root, check=check) != identity:
        raise ValueError("share_changed_during_read")
    return snapshot


def ReadShare(root: Path, *, check: Callable[[], None] = lambda: None) -> ShareSnapshot | None:
    """Read a consistent immutable view of every declared file. Domain loaders verify business semantics."""
    return _read_snapshot(root, check, download_only=False)


def ReadShareDownload(root: Path, *, check: Callable[[], None] = lambda: None) -> ShareSnapshot | None:
    """Verify all download bytes and the entire inventory without opening the models."""
    return _read_snapshot(root, check, download_only=True)


def ReadSharePair(
    root: Path, profile: str, strategy: str, *, include_model: bool = True, check: Callable[[], None] = lambda: None,
) -> tuple[bytes | None, bytes] | None:
    """Read one model publication. Metadata polling need not open model payloads."""
    prefix = f"models/{profile}/{strategy}/"
    model, metadata = prefix + "model.json", prefix + "metadata.json"
    RequireSharePaths((model, metadata))
    result = _inventory(root, check)
    if result is None:
        return None
    identity, manifest = result
    entries = {item.path: item for item in manifest.entries}
    if metadata not in entries:
        return None
    head = _verified_file(root, entries[metadata], manifest.cutoff, check)
    body = _verified_file(root, entries[model], manifest.cutoff, check) if include_model else None
    if ReadShareIdentity(root, check=check) != identity:
        raise ValueError("share_changed_during_read")
    return body.contents if body is not None else None, head.contents


def _install(
    root: Path, changed: tuple[ShareFile, ...], *, check: Callable[[], None], verify: Callable[[], None],
) -> tuple[str, ...]:
    """Install verified candidates in order. The caller owns concurrency and places its manifest last."""
    names = tuple(item.path for item in changed)
    if not changed:
        return ()
    with TemporaryDirectory(prefix=f".{root.name}-", dir=root.parent) as directory:
        candidate = Path(directory) / "candidate"
        for item in changed:
            check()
            path = candidate / item.path
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                stream.write(item.contents)
                stream.flush()
                os.fsync(stream.fileno())
            if _read(path, max(1, len(item.contents)), check) != item.contents:
                raise ValueError("projection_write_mismatch")
        verify()
        with ExitStack() as rollback:
            if not root.exists():
                for parent in {(candidate / name).parent for name in names}:
                    SyncDirectory(parent)
                SyncDirectory(candidate)
                candidate.rename(root)
                rollback.callback(os.rename, root, candidate)
                SyncDirectory(root.parent)
            else:
                for index, name in enumerate(names):
                    check()
                    _require_root(root)
                    target = root / name
                    folder = root
                    for part in Path(name).parts[:-1]:
                        folder /= part
                        if folder.is_symlink():
                            raise ValueError("projection_symlink_forbidden")
                        if not folder.exists():
                            folder.mkdir()
                            rollback.callback(folder.rmdir)
                    if target.is_symlink() or target.exists():
                        _regular(target)
                        backup = Path(directory) / str(index)
                        backup.hardlink_to(target)
                        rollback.callback(os.replace, backup, target)
                    else:
                        rollback.callback(target.unlink, missing_ok=True)
                    (candidate / name).replace(target)
                    SyncDirectory(target.parent)
            rollback.pop_all()
    return names


def StageIsolatedFiles(
    destination: Path, files: tuple[ShareFile, ...], *, check: Callable[[], None],
) -> tuple[str, ...]:
    """Write one detached, non-recursive group; only the offline preview may build its manifest."""
    names = {item.path for item in files}
    if any(not name or Path(name).name != name or name == ".." for name in names) or len(names) != len(files):
        raise ValueError("projection_invalid_filename")
    _require_root(destination)
    if not destination.parent.is_dir():
        raise ValueError("projection_existing_shared_root_required")
    if destination.exists():
        _require_entries(destination, names)
        files = tuple(item for item in files if _read(destination / item.path, 64 * 1024**2, check) != item.contents)
    return _install(destination, files, check=check, verify=check)


def _merge(
    previous: ShareSnapshot | None, incoming: tuple[ShareFile, ...], cutoff: datetime,
) -> tuple[ShareFile, ...]:
    current = {item.path: item for item in previous.files} if previous else {}
    changed = tuple(item for item in incoming if item != current.get(item.path))
    if not changed:
        return ()
    download = previous.download_cutoff if previous else None
    if any(not item.path.startswith("models/") for item in changed):
        if download is not None and cutoff < download:
            raise ValueError("projection_cutoff_regression")
        download = cutoff
    for item in incoming:
        if item.path.endswith("/metadata.json"):
            stamp = ReadShareTrainingTime(item.contents)
            if stamp > cutoff:
                raise ValueError("share_model_after_cutoff")
            prior = current.get(item.path)
            prefix = item.path.removesuffix("metadata.json")
            if prior is not None and any(part.path.startswith(prefix) for part in changed):
                if stamp <= ReadShareTrainingTime(prior.contents):
                    raise ValueError("share_model_conflict")
        current[item.path] = item
    reference = ReadCalendarMetadata(current["meta/calendar.json"].contents) if download else None
    latest = max(cutoff, previous.cutoff) if previous else cutoff
    entries = tuple(item.entry() for item in current.values())
    document = SharedManifestDocument(latest, entries, reference, download_cutoff=download)
    manifest = ShareFile(_MANIFEST, CanonicalJsonBytes(document, ascii_only=False))
    DecodeShareManifest(manifest.contents)
    return (*changed, manifest)


def UpdateShare(
    root: Path, files: tuple[ShareFile, ...], cutoff: datetime, *, check: Callable[[], None] = lambda: None,
) -> tuple[str, ...]:
    """Merge complete groups under a single local writer lock without modifying other business files."""
    check()
    _require_root(root)
    RequireSharePaths(tuple(item.path for item in files))
    if cutoff.utcoffset() != timedelta(hours=8):
        raise ValueError("share_invalid_time")
    lock = root.parent / ".share.lock"
    if lock.is_symlink() or lock.exists():
        _regular(lock)
    with ProcessLock(lock, label="share"):
        previous = ReadShare(root, check=check)
        changed = _merge(previous, files, cutoff)

        def verify() -> None:
            if ReadShareIdentity(root, check=check) != (previous.identity if previous else None):
                raise ValueError("projection_destination_changed")

        return _install(root, changed, check=check, verify=verify)


__all__ = [
    "ReadShare", "ReadShareDownload", "ReadShareIdentity", "ReadSharePair", "ShareFile", "ShareSnapshot",
    "StageIsolatedFiles", "UpdateShare",
]
