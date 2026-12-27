"""Single implementation of immutable file publication.

Research reports and models are append-only files: the first writer creates a path and every
later writer must prove the existing file carries the same identity instead of
overwriting it. These primitives own the temporary-file, flush and hard-link mechanics,
so each file type keeps only its own notion of "the same identity".
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path


def PublishImmutable(
    path: Path, rendered: str | bytes, *,
    before_publish: Callable[[], None] | None = None, temporary_prefix: str | None = None,
) -> bool:
    """Publish UTF-8 text or exact bytes unless the destination already exists.

    Returns True when this call created the file. A concurrent writer that wins the
    race keeps its content and this call returns False, so the caller verifies the
    persisted identity instead of replacing it. A prefix of the final filename
    can retain the caller's accounting key on interrupted writes.
    """

    if temporary_prefix is not None and (not temporary_prefix or not path.name.startswith(temporary_prefix)):
        raise ValueError("temporary prefix must be a prefix of the destination filename")
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    is_binary = isinstance(rendered, bytes)
    # Binary publishers recover interrupted temporary files by this prefix.
    prefix = temporary_prefix or (".pending-" if is_binary else f".{path.name}.")
    descriptor, temporary_name = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb" if is_binary else "w", encoding=None if is_binary else "utf-8") as handle:
            if handle.write(rendered) != len(rendered):
                raise OSError("immutable file short write")
            handle.flush()
            os.fsync(handle.fileno())
        if before_publish is not None:
            before_publish()
        return _link_once(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def PublishImmutableFile(path: Path, source: Path) -> bool:
    """Copy ``source`` to ``path`` unless ``path`` already exists.

    Mirrors :func:`PublishImmutable` for artifacts supplied as a whole file.
    """

    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copyfile(source, temporary)
        _flush_file(temporary)
        return _link_once(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def ReplaceFile(path: Path, rendered: str) -> None:
    """Replace ``path`` with ``rendered`` so readers never observe a partial file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        _discard(temporary_name)
        raise


def _link_once(temporary: Path, path: Path) -> bool:
    try:
        os.link(temporary, path)
    except FileExistsError:
        return False
    return True


def _flush_file(path: Path) -> None:
    # A writable handle keeps this valid on platforms that reject fsync of read-only handles.
    with path.open("rb+") as handle:
        os.fsync(handle.fileno())


def _discard(temporary_name: str) -> None:
    try:
        os.unlink(temporary_name)
    except FileNotFoundError:
        pass


__all__ = [
    "PublishImmutable",
    "PublishImmutableFile",
    "ReplaceFile",
]
