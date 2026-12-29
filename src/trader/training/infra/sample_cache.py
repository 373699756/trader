"""One disposable, verified complete sample cache per locked training profile."""

from __future__ import annotations

from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.training.application.resources import TrainingSampleSettings

import errno
import hashlib
import logging
import os
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4

from trader.infra.atomic_files.json import AtomicReadJson, AtomicWriteJson
from trader.infra.serialization.fields import IsSha256Text
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.sample_sequences import SampleSequenceLayout
from trader.training.infra.sample_schema import SampleFormatId

_LOGGER = logging.getLogger(__name__)
_TEMPORARY_SAMPLE_NAMESPACE = ".temporary-training"
_TEMPORARY_SAMPLE_NAME = re.compile(r"training-[0-9a-f]{32}")
_FITTING_MATRIX_NAME = re.compile(r"sample-fit-[a-z0-9_]{8}")
_FITTING_WORKSPACE_FILES: tuple[tuple[str, frozenset[str], str], ...] = (
    (
        "sample-fit-*",
        frozenset(
            f"{partition}-{component}.bin"
            for partition in ("training", "early_stopping", "calibration", "validation")
            for component in ("features", "labels")
        ),
        "training_sample_cache_unknown_matrix_workspace",
    ),
)
SampleCachePhase = Literal["checking", "sealing"]
SampleCacheProgress = Callable[[SampleCachePhase, Literal["started", "running", "completed"], int, int], None]


class TrainingSampleCache:
    """Caller holds the profile lock; incomplete or different inputs are rebuilt."""

    def __init__(
        self,
        root: Path,
        identity: str,
        feature_names: tuple[str, ...],
        split_hash: str,
        checkpoint: Callable[[], None] | None = None,
        *,
        sample_settings: TrainingSampleSettings,
        sequence_layout: SampleSequenceLayout | None = None,
        progress: SampleCacheProgress | None = None, sqlite_policy: SQLiteIoPolicy,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self.sample_settings = sample_settings
        self.root = root
        self.path = self.root / "samples.sqlite3"
        self.manifest = self.root / "complete.json"
        self.identity = identity
        self.feature_names = feature_names
        self.split_hash = split_hash
        self.sequence_layout = sequence_layout
        self.format_id = SampleFormatId(feature_names, sequence_layout)
        self.reused = False
        self._checkpoint = checkpoint
        self._progress = progress
        self._inspected = False
        self._inspection_signature: tuple[tuple[int, int, int, int] | None, ...] = ()

    @property
    def feature_count(self) -> int:
        return len(self.feature_names)

    def inspect(self) -> bool:
        self._require_cache_files()
        signature = self._signature()
        if not self._inspected or signature != self._inspection_signature:
            self.reused = self._matches()
            self._inspected = True
            self._inspection_signature = signature
        return self.reused

    def open(self, *, inspected: bool = False) -> SQLiteTrainingSampleIndex:
        self._require_cache_files()
        if inspected:
            # Planning may already have skipped the price scan. Never turn a
            # stale hit into an empty rebuild without replanning the input.
            if not self._inspected:
                raise ValueError("training_sample_cache_not_prepared")
            self.require_unchanged()
        else:
            self.inspect()
        _clear_fitting_workspaces(self.root)
        if self.reused:
            return self.open_prepared(self.split_hash)
        self.require_unchanged()
        self.clear()
        self.root.mkdir(parents=True, exist_ok=True)
        return SQLiteTrainingSampleIndex(
            self.path,
            self.feature_names,
            sequence_layout=self.sequence_layout, sqlite_policy=self._sqlite_policy,
            sample_settings=self.sample_settings,
        )

    def require_unchanged(self) -> None:
        self._require_cache_files()
        if self._signature() != self._inspection_signature:
            raise ValueError("training_sample_cache_changed_after_inspection")

    def open_prepared(self, split_hash: str) -> SQLiteTrainingSampleIndex:
        """Open the same inspected or freshly sealed generation without rebuilding it."""
        self.require_unchanged()
        if (self._inspected and not self.reused) or split_hash != self.split_hash:
            raise ValueError("training_sample_cache_not_prepared")
        samples = SQLiteTrainingSampleIndex(
            self.path, self.feature_names, prepared_split_hash=split_hash,
            sequence_layout=self.sequence_layout, sqlite_policy=self._sqlite_policy,
            sample_settings=self.sample_settings,
        )
        try:
            self.require_unchanged()
        except BaseException:
            samples.close()
            raise
        return samples

    def seal(self, samples: SQLiteTrainingSampleIndex) -> None:
        samples.require_split_hash(self.split_hash)
        before = self.path.stat()
        size = before.st_size
        if self._progress:
            self._progress("sealing", "started", 0, size)
        with self.path.open("rb") as handle:
            os.fsync(handle.fileno())
        digest = _digest(self.path, self._checkpoint, self._report_bytes("sealing"))
        stamp = self.path.stat()
        if (before.st_ino, size, before.st_mtime_ns, before.st_ctime_ns) != (
            stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns,
        ):
            raise ValueError("training_sample_cache_changed_during_seal")
        AtomicWriteJson(self.manifest, {
            "identity": self.identity, "sha256": digest, "sample_format": self.format_id, "split_hash": self.split_hash,
            "size_bytes": stamp.st_size, "modified_ns": stamp.st_mtime_ns,
        })
        signature = self._signature()
        if signature[0] != (stamp.st_ino, size, stamp.st_mtime_ns, stamp.st_ctime_ns) or signature[1] is None:
            raise ValueError("training_sample_cache_changed_during_seal")
        self._inspection_signature = signature
        self._inspected = False
        if self._progress:
            self._progress("sealing", "completed", size, size)

    def _signature(self) -> tuple[tuple[int, int, int, int] | None, ...]:
        result: list[tuple[int, int, int, int] | None] = []
        for path in (self.path, self.manifest):
            try:
                value = path.stat()
            except FileNotFoundError:
                result.append(None)
            else:
                result.append((value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns))
        return tuple(result)

    def _report_bytes(self, phase: SampleCachePhase) -> Callable[[int, int], None]:
        def report(completed: int, total: int) -> None:
            if self._progress:
                self._progress(phase, "running", completed, total)

        return report

    def audit(self) -> bool:
        """Explicit full-byte verification; normal reuse checks the sealed metadata."""
        self._require_cache_files()
        signature = self._signature()
        return self._matches(verify_content=True) and signature == self._signature()

    def _matches(self, *, verify_content: bool = False) -> bool:
        if not self.manifest.is_file() or not self.path.is_file():
            return False
        try:
            value = AtomicReadJson(self.manifest)
            if (
                not isinstance(value, dict)
                or value.get("identity") != self.identity
                or value.get("sample_format") != self.format_id
                or value.get("split_hash") != self.split_hash
            ):
                return False
            stamp = self.path.stat()
            size = stamp.st_size
            if (
                type(value.get("size_bytes")) is not int
                or type(value.get("modified_ns")) is not int
                or value.get("size_bytes") != size
                or value.get("modified_ns") != stamp.st_mtime_ns
                or not IsSha256Text(value.get("sha256"))
            ):
                return False
            units = size if verify_content else 1
            if self._progress:
                self._progress("checking", "started", 0, units)
            if self._checkpoint is not None:
                self._checkpoint()
            matches = not verify_content or value["sha256"] == _digest(
                self.path, self._checkpoint, self._report_bytes("checking")
            )
            if self._progress:
                self._progress("checking", "completed", units, units)
            return matches
        except InterruptedError:
            raise
        except (OSError, ValueError):
            _LOGGER.warning("training_sample_cache_invalid_rebuilding")
            return False

    def _require_cache_files(self) -> tuple[Path, Path, Path]:
        if self.root.is_symlink():
            raise ValueError("training_sample_cache_symlink")
        if self.root.exists() and not self.root.is_dir():
            raise ValueError("training_sample_cache_directory_invalid")
        paths = (self.manifest, self.path, Path(f"{self.path}-journal"))
        if any(path.is_symlink() for path in paths):
            raise ValueError("training_sample_cache_symlink")
        if any(path.exists() and not path.is_file() for path in paths):
            raise ValueError("training_sample_cache_unknown_file")
        return paths

    def clear(self) -> None:
        paths = self._require_cache_files()
        self.reused = False
        self._inspected = False
        self._inspection_signature = ()
        # Readiness goes first: interruption must never bless partial bytes.
        for path in paths:
            path.unlink(missing_ok=True)


@contextmanager
def TemporaryTrainingSamples(samples_root: Path, profile: str) -> Iterator[Path]:
    """Recover owned scratch samples; the caller holds the profile lock throughout."""
    if profile not in ("v1", "v2", "v3"):
        raise ValueError("training sample profile is invalid")
    profile_root = samples_root / profile
    if samples_root.is_symlink() or profile_root.is_symlink() or (
        profile_root.exists() and not profile_root.is_dir()
    ):
        raise ValueError("training sample directory contains existing data")
    profile_root.mkdir(parents=True, exist_ok=True)
    _clear_temporary_sample_workspaces(profile_root)
    namespace = profile_root / _TEMPORARY_SAMPLE_NAMESPACE
    # mkdir claims the versioned namespace atomically. An empty namespace or
    # workspace is recoverable, without a separate partially written owner file.
    namespace.mkdir(exist_ok=True)
    try:
        directory = namespace / f"training-{uuid4().hex}"
        directory.mkdir()
        yield directory
    finally:
        _clear_temporary_sample_workspaces(profile_root)
        namespace.rmdir()
        PruneEmptySampleDirectories(profile_root, samples_root)


def _clear_temporary_sample_workspaces(profile_root: Path) -> None:
    entries = tuple(profile_root.iterdir())
    if not entries:
        return
    namespace = profile_root / _TEMPORARY_SAMPLE_NAMESPACE
    if entries != (namespace,) or namespace.is_symlink() or not namespace.is_dir():
        raise ValueError("training sample directory contains existing data")
    workspaces = tuple(namespace.iterdir())
    for workspace in workspaces:
        if not _TEMPORARY_SAMPLE_NAME.fullmatch(workspace.name):
            raise ValueError("training sample directory contains existing data")
        _validate_temporary_sample_workspace(workspace, profile=profile_root.name)
    # Validate every entry before removing any object. Interrupted removal leaves
    # a subset of this same layout, so the next locked run can repeat cleanup.
    for workspace in workspaces:
        shutil.rmtree(workspace)


def _validate_temporary_sample_workspace(workspace: Path, *, profile: str) -> None:
    if workspace.is_symlink() or not workspace.is_dir():
        raise ValueError("training sample directory contains existing data")
    for path in workspace.iterdir():
        if path.is_symlink():
            raise ValueError("training sample directory contains existing data")
        if path.name in ("samples.sqlite3", "samples.sqlite3-journal") and path.is_file():
            continue
        if not path.is_dir():
            raise ValueError("training sample directory contains existing data")
        if profile == "v1" and path.name == "d25-probability":
            partition_names = ("0", "1")
        else:
            raise ValueError("training sample directory contains existing data")
        for partition in path.iterdir():
            if partition.name not in partition_names or partition.is_symlink() or not partition.is_dir():
                raise ValueError("training sample directory contains existing data")
            for matrix in partition.iterdir():
                if matrix.name not in ("features.bin", "targets.bin") or matrix.is_symlink() or not matrix.is_file():
                    raise ValueError("training sample directory contains existing data")


def _clear_fitting_workspaces(root: Path) -> None:
    """Validate every fitting namespace before deleting any abandoned mapping."""
    workspaces: list[Path] = []
    for pattern, allowed_files, reason in _FITTING_WORKSPACE_FILES:
        for workspace in root.glob(pattern):
            if not _FITTING_MATRIX_NAME.fullmatch(workspace.name):
                raise ValueError(reason)
            if workspace.is_symlink() or not workspace.is_dir():
                raise ValueError(reason)
            for path in workspace.iterdir():
                if path.name not in allowed_files or path.is_symlink() or not path.is_file():
                    raise ValueError(reason)
            workspaces.append(workspace)
    # Interrupted removal leaves a subset of the same bounded file layouts.
    for workspace in workspaces:
        shutil.rmtree(workspace)


def PruneEmptySampleDirectories(profile_root: Path, samples_root: Path) -> None:
    """Remove empty profile and parent directories without touching retained caches."""
    if profile_root.parent != samples_root:
        raise ValueError("training sample profile is outside the sample root")
    for directory in (profile_root, samples_root):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                _LOGGER.warning("training_sample_directory_cleanup_failed", exc_info=True)
            break


def SampleCacheBytes(cache: TrainingSampleCache | None) -> int:
    if cache is None:
        return 0
    try:
        return cache.path.stat().st_size
    except FileNotFoundError:
        return 0


def _digest(
    path: Path,
    checkpoint: Callable[[], None] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> str:
    digest = hashlib.sha256()
    total = path.stat().st_size
    completed = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            if checkpoint is not None:
                checkpoint()
            digest.update(chunk)
            completed += len(chunk)
            if completed > total:
                raise ValueError("training_sample_cache_changed_during_hash")
            if progress is not None:
                progress(completed, total)
    if completed != total:
        raise ValueError("training_sample_cache_changed_during_hash")
    return digest.hexdigest()
