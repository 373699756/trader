"""Prepare typed download output for the shared writer and detached diagnostic commands."""

from __future__ import annotations

import time
from pathlib import Path

from trader.download.infra.shared_projection_file import SharedProjectionFile
from trader.infra.share_files import ShareFile, StageIsolatedFiles


def StageProjectionGroup(
    destination: Path, files: tuple[SharedProjectionFile, ...], deadline: float,
) -> tuple[str, ...]:
    """Write one detached group. The offline verifier builds the manifest separately."""
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("projection_timeout")

    return StageIsolatedFiles(destination, tuple(ShareFile(item.name, item.contents) for item in files), check=check)


def DownloadProjectionFiles(
    company: tuple[SharedProjectionFile, ...],
    reference: tuple[SharedProjectionFile, ...],
) -> tuple[ShareFile, ...]:
    """Keep paths relative so the same manifest can be verified at the receiving location."""
    return tuple(ShareFile(f"{folder}/{item.name}", item.contents)
                 for folder, files in (("company", company), ("meta", reference)) for item in files)


__all__ = ["DownloadProjectionFiles", "StageProjectionGroup"]
