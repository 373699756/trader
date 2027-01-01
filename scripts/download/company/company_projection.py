"""Stage the five Company files from an external sealed publication without switching a live batch."""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.core.contracts import ToolOutcome
from scripts.core.paths import PROJECT_ROOT, ExternalPath
from scripts.download.company.output_paths import RequireIsolatedReplay
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow
from trader.download.infra.company_shared_projection import CompanyProjection, CompanyProjectionFile, ReadCompanyProjection
from trader.infra.regular_file import ReadRegularFile
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.infra.settings.loading import LoadStrategySettings


@dataclass(frozen=True, slots=True)
class StagedCompanyProjection:
    projection: CompanyProjection
    changed: tuple[str, ...]


def _external(path: Path, option: str, protected: tuple[Path, ...]) -> Path:
    supplied = path.expanduser()
    if any(item.is_symlink() for item in (supplied, *supplied.parents)):
        raise ValueError("company_projection_symlink_forbidden")
    resolved = ExternalPath(supplied, option)
    if resolved is None:
        raise ValueError("company_projection_path_required")
    RequireIsolatedReplay(resolved, protected)
    return resolved


def _verify_file(item: CompanyProjectionFile, cutoff: datetime, deadline: float) -> None:
    previous: tuple[str, ...] = ()
    for raw in item.contents.splitlines():
        if time.monotonic() >= deadline:
            raise TimeoutError("company_projection_timeout")
        key = ValidateCompanyProjectionRow(item.name, json.loads(raw), cutoff=cutoff)
        if key <= previous:
            raise ValueError("company_projection_duplicate_or_unordered")
        previous = key


def _changes(destination: Path, files: tuple[CompanyProjectionFile, ...]) -> tuple[CompanyProjectionFile, ...]:
    if destination.is_symlink():
        raise ValueError("company_projection_symlink_forbidden")
    if not destination.exists():
        return files
    if not destination.is_dir() or (
        {item.name for item in islice(destination.iterdir(), len(files) + 1)} != {item.name for item in files}
    ):
        raise ValueError("company_projection_incomplete_destination")
    return tuple(item for item in files if ReadRegularFile(
        destination / item.name, maximum_bytes=64 * 1024**2,
    ) != item.contents)


def _stage(destination: Path, changed: tuple[CompanyProjectionFile, ...], deadline: float) -> None:
    """Install in a private work tree only. Leave the batch marker and activation to the batch owner."""
    if not changed:
        return
    with TemporaryDirectory(prefix=".company-", dir=destination.parent) as directory:
        candidate = Path(directory) / "candidate"
        previous = Path(directory) / "previous"
        candidate.mkdir()
        for item in changed:
            with (candidate / item.name).open("xb") as stream:
                stream.write(item.contents)
            if ReadRegularFile(candidate / item.name, maximum_bytes=64 * 1024**2) != item.contents:
                raise ValueError("company_projection_write_mismatch")
        if time.monotonic() >= deadline:
            raise TimeoutError("company_projection_timeout")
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


def StageCompanyProjection(database: Path, shared_root: Path) -> StagedCompanyProjection:
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    protected = (PROJECT_ROOT, runtime.data_paths.root, runtime.runtime_dir)
    source = _external(database, "--company-database", protected)
    shared = _external(shared_root, "--shared-root", (*protected, source))
    if not shared.is_dir():
        raise ValueError("company_projection_existing_shared_root_required")
    strategy = LoadStrategySettings(runtime.strategy_config_path)
    deadline = time.monotonic() + 180
    projection = ReadCompanyProjection(
        source, event_policy=strategy.company_scoring.events, sqlite_policy=BuildSQLitePolicy(runtime),
        include_positives=strategy.company_scoring.enabled, cancel_requested=lambda: time.monotonic() >= deadline,
    )
    for item in projection.files:
        _verify_file(item, projection.cutoff, deadline)
    destination = shared / "company"
    changed = _changes(destination, projection.files)
    _stage(destination, changed, deadline)
    return StagedCompanyProjection(projection, tuple(item.name for item in changed))


def Run(action_identity: str, arguments: list[str]) -> ToolOutcome:
    if action_identity != "company-projection":
        raise ValueError("unknown_company_projection_action")
    parser = argparse.ArgumentParser(description="从仓库外封存的 Company 正式库生成五文件隔离样本，不发布。", allow_abbrev=False)
    parser.add_argument("--company-database", required=True, type=Path, help="正式库隔离副本，保留对应 .sha256 及非空 WAL")
    parser.add_argument("--shared-root", required=True, type=Path, help="仓库外已有的 shared 暂存目录")
    args = parser.parse_args(arguments)
    staged = StageCompanyProjection(args.company_database, args.shared_root)
    return ToolOutcome(0, {
        "status": "passed", "publication": staged.projection.publication, "cutoff": staged.projection.cutoff.isoformat(),
        "files": [{"path": "company/" + item.name, "rows": item.rows, "bytes": len(item.contents),
                   "sha256": item.sha256, "changed": item.name in staged.changed} for item in staged.projection.files],
    })
