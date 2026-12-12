"""Atomically publish and recover one strategy under a shared profile lock."""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from trader.infra.process_lock import ProcessLock, ProcessLockError
from trader.infra.regular_file import ReadRegularFile
from trader.recommendation.domain.publication.models import Strategy

_LOGGER = logging.getLogger(__name__)
_SCORED_STRATEGIES = (Strategy.TOMORROW, Strategy.D25)
_MODEL_FILES = ("model.json", "metadata.json")


class ProfilePublicationBusyError(RuntimeError):
    """The short profile publication boundary could not be entered in time."""


@contextmanager
def ProfilePublicationLock(
    profile_root: Path, timeout_seconds: float = 2.0, *, cancel_requested: Callable[[], bool] | None = None
) -> Iterator[None]:
    """Bound a profile reader or publisher's wait on the shared directory lock."""
    if not math.isfinite(timeout_seconds) or timeout_seconds < 0:
        raise ValueError("profile publication timeout must be finite and nonnegative")
    lock = ProcessLock(profile_root.with_name(f".{profile_root.name}.publication.lock"), label="model publication")
    deadline = time.monotonic() + timeout_seconds
    while True:
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("model_publication_observation_cancelled")
        try:
            lock.acquire()
            break
        except ProcessLockError as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProfilePublicationBusyError("model_publication_busy") from exc
            time.sleep(min(0.01, remaining))
    try:
        yield
    finally:
        lock.release()


def RecoverStrategyPublication(
    profile_root: Path, strategy: Strategy, validate: Callable[[Path], object], *, timeout_seconds: float = 2.0,
) -> None:
    """Explicit training restores only a verified previous generation of its own head."""
    if strategy not in _SCORED_STRATEGIES:
        raise ValueError("model publication requires a scored strategy")
    if not profile_root.parent.exists():
        return
    with ProfilePublicationLock(profile_root, timeout_seconds):
        prefix = f".{profile_root.name}.{strategy.value}.replaced."
        backups = tuple(profile_root.parent.glob(f"{prefix}*"))
        if not backups:
            return
        destination = profile_root / strategy.value
        if profile_root.is_symlink() or not profile_root.is_dir() or destination.is_symlink():
            raise ValueError("model publication recovery directory is invalid")
        if destination.exists():
            return
        if len(backups) != 1:
            raise ValueError("model publication recovery has ambiguous previous directories")
        backup = backups[0]
        suffix = backup.name.removeprefix(prefix)
        if len(suffix) != 32 or any(character not in "0123456789abcdef" for character in suffix):
            raise ValueError("model publication recovery has an unrecognized previous directory")
        _inspect_model_files(backup)
        validate(backup)
        os.replace(backup, destination)
        _fsync_directory(profile_root)
        _fsync_directory(profile_root.parent)


def _backup_scope(profile_root: Path, strategy: Strategy) -> Literal["profile", "strategy"] | None:
    if next(profile_root.parent.glob(f".{profile_root.name}.previous.*"), None) is not None:
        return "profile"
    if next(profile_root.parent.glob(f".{profile_root.name}.{strategy.value}.replaced.*"), None) is not None:
        return "strategy"
    return None


def RequireStrategyPublicationReady(profile_root: Path, strategy: Strategy, *, timeout_seconds: float = 2.0) -> None:
    """Check replacement conflicts after reuse is ruled out. Publication rechecks under the same lock."""
    if strategy not in _SCORED_STRATEGIES:
        raise ValueError("model publication requires a scored strategy")
    if not profile_root.parent.exists():
        return
    with ProfilePublicationLock(profile_root, timeout_seconds):
        scope = _backup_scope(profile_root, strategy)
        if scope is not None:
            raise ValueError(f"{strategy.value}_probability_unresolved_{scope}_backup")


def PublishStrategyModelFiles(profile_root: Path, strategy: Strategy, model_text: str, metadata_text: str) -> None:
    """Switch only the selected strategy after verifying both files in the destination filesystem."""
    if strategy not in _SCORED_STRATEGIES:
        raise ValueError("model publication requires a scored strategy")
    profile_root.parent.mkdir(parents=True, exist_ok=True)
    prefix = f".{profile_root.name}.{strategy.value}"
    destination = profile_root / strategy.value
    previous = profile_root.parent / f"{prefix}.replaced.{uuid.uuid4().hex}"
    publication = Path(tempfile.mkdtemp(prefix=f"{prefix}.publication.", dir=profile_root.parent))
    try:
        documents = (model_text, metadata_text)
        for name, text in zip(_MODEL_FILES, documents, strict=True):
            with (publication / name).open("xb") as handle:
                handle.write(text.encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
        _fsync_directory(publication)
        _inspect_model_files(publication)
        for name, text in zip(_MODEL_FILES, documents, strict=True):
            encoded = text.encode("utf-8")
            if ReadRegularFile(publication / name, maximum_bytes=len(encoded)) != encoded:
                raise ValueError("model publication staged file content changed")
        with ProfilePublicationLock(profile_root):
            scope = _backup_scope(profile_root, strategy)
            if scope == "profile":
                raise ValueError("model publication has an unresolved previous directory")
            if scope == "strategy":
                raise ValueError("model publication has an unresolved previous strategy directory")
            if profile_root.is_symlink() or (profile_root.exists() and not profile_root.is_dir()):
                raise ValueError("model publication strategy parent is invalid")
            if not profile_root.exists():
                profile_root.mkdir()
                _fsync_directory(profile_root.parent)
            _inspect_model_files(publication)
            if destination.exists() or destination.is_symlink():
                _inspect_model_files(destination, allow_incomplete=True)
            if _replace_model_directory(destination, publication, previous):
                _remove_owned_directory(previous)
    finally:
        if publication.exists() or publication.is_symlink():
            _remove_owned_directory(publication)


def _remove_owned_directory(directory: Path) -> None:
    try:
        _inspect_model_files(directory, allow_incomplete=True)
        shutil.rmtree(directory)
        _fsync_directory(directory.parent)
    except (OSError, ValueError):
        _LOGGER.warning("strategy_model_directory_cleanup_failed")


def _replace_model_directory(destination: Path, publication: Path, previous: Path) -> bool:
    old_moved = destination.exists() or destination.is_symlink()
    if old_moved:
        os.replace(destination, previous)
    new_moved = False
    try:
        os.replace(publication, destination)
        new_moved = True
        _fsync_directory(destination.parent)
        if previous.parent != destination.parent:
            _fsync_directory(previous.parent)
    except OSError:
        if new_moved:
            os.replace(destination, publication)
        if old_moved:
            os.replace(previous, destination)
        raise
    return old_moved


def _inspect_model_files(directory: Path, *, allow_incomplete: bool = False) -> None:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("model publication head directory is invalid")
    entries = tuple(directory.iterdir())
    names = {path.name for path in entries}
    expected = set(_MODEL_FILES)
    if not names <= expected or (not allow_incomplete and names != expected):
        raise ValueError("model publication head has unexpected entries")
    if any(path.is_symlink() or not path.is_file() for path in entries):
        raise ValueError("model publication head file is invalid")


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "ProfilePublicationBusyError",
    "ProfilePublicationLock",
    "PublishStrategyModelFiles",
    "RecoverStrategyPublication",
    "RequireStrategyPublicationReady",
]
