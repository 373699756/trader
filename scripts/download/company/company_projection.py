"""Stage the five Company files from an external sealed publication without switching a live batch."""

from __future__ import annotations

import argparse
import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.core.contracts import ToolOutcome
from scripts.core.paths import PROJECT_ROOT
from scripts.download.projection import ExternalProjectionPath, StageProjectionGroup
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.company_projection_validation import ValidateCompanyProjectionRow
from trader.download.infra.company_shared_projection import CompanyProjection, ReadCompanyProjection
from trader.download.infra.shared_projection_file import SharedProjectionFile
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.infra.settings.loading import LoadStrategySettings


@dataclass(frozen=True, slots=True)
class StagedCompanyProjection:
    projection: CompanyProjection
    changed: tuple[str, ...]


def _verify_file(item: SharedProjectionFile, cutoff: datetime, deadline: float) -> None:
    previous: tuple[str, ...] = ()
    for raw in item.contents.splitlines():
        if time.monotonic() >= deadline:
            raise TimeoutError("company_projection_timeout")
        key = ValidateCompanyProjectionRow(item.name, json.loads(raw), cutoff=cutoff)
        if key <= previous:
            raise ValueError("company_projection_duplicate_or_unordered")
        previous = key


def StageCompanyProjection(database: Path, shared_root: Path) -> StagedCompanyProjection:
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    protected = (PROJECT_ROOT, runtime.data_paths.root, runtime.runtime_dir)
    source = ExternalProjectionPath(database, "--company-database", protected)
    shared = ExternalProjectionPath(shared_root, "--shared-root", (*protected, source))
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
    changed = StageProjectionGroup(shared / "company", projection.files, deadline)
    return StagedCompanyProjection(projection, changed)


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
