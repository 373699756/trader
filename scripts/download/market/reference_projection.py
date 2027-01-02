"""Stage securities, ST evidence, industry classifications and calendar without activating a batch."""

from __future__ import annotations

import argparse
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scripts.core.contracts import ToolOutcome
from scripts.core.paths import PROJECT_ROOT
from scripts.download.projection import ExternalProjectionPath
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.reference_shared_projection import (
    ReadReferenceProjection,
    ReferenceManifestMetadata,
    ReferenceProjection,
)
from trader.download.infra.shared_projection_stage import StageProjectionGroup
from trader.infra.settings import LoadRuntimeSettings


@dataclass(frozen=True, slots=True)
class StagedReferenceProjection:
    projection: ReferenceProjection
    changed: tuple[str, ...]


def StageReferenceProjection(database: Path, shared_root: Path, *, cutoff: datetime) -> StagedReferenceProjection:
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    protected = (PROJECT_ROOT, runtime.data_paths.root, runtime.runtime_dir)
    source = ExternalProjectionPath(database, "--reference-database", protected)
    shared = ExternalProjectionPath(shared_root, "--shared-root", (*protected, source))
    deadline = time.monotonic() + 180
    projection = ReadReferenceProjection(
        source, cutoff=cutoff, sqlite_policy=BuildSQLitePolicy(runtime),
        cancel_requested=lambda: time.monotonic() >= deadline,
    )
    changed = StageProjectionGroup(shared / "meta", projection.files, deadline)
    return StagedReferenceProjection(projection, changed)


def Run(action_identity: str, arguments: list[str]) -> ToolOutcome:
    if action_identity != "reference-projection":
        raise ValueError("unknown_reference_projection_action")
    parser = argparse.ArgumentParser(
        description="从仓库外参考库副本导出已发布的证券、ST、行业划分和日历样本。", allow_abbrev=False,
    )
    parser.add_argument(
        "--reference-database", required=True, type=Path,
        help="只读隔离副本 company_st.sqlite3，已绑定的行业库副本 industry.sqlite3 须与其同目录。",
    )
    parser.add_argument("--shared-root", required=True, type=Path, help="仓库外已有的 shared 暂存目录")
    parser.add_argument("--cutoff", required=True, type=datetime.fromisoformat, help="带 +08:00 的同日观测截止")
    args = parser.parse_args(arguments)
    staged = StageReferenceProjection(args.reference_database, args.shared_root, cutoff=args.cutoff)
    snapshot = staged.projection.snapshot
    return ToolOutcome(0, {
        "status": "passed", "meta": ReferenceManifestMetadata(snapshot),
        "st": dict(Counter(item.status for item in snapshot.source_evidence)),
        "files": [{"path": "meta/" + item.name, "rows": item.rows, "bytes": len(item.contents),
                   "sha256": item.sha256, "changed": item.name in staged.changed} for item in staged.projection.files],
    })
