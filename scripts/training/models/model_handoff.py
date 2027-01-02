"""Stage or inspect just the eight model pairs in an isolated shared directory."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts.core.contracts import DiagnosticCommand
from scripts.core.execution import ExecuteCommand
from scripts.core.paths import PROJECT_ROOT, ExternalPath
from scripts.core.projection_values import ProjectMapping
from scripts.core.reporting import EmitReport
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import ContentHash
from trader.infra.serialization.fields import IsSha256Text
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordFromBytes

_PAIRS = tuple(
    Path(profile) / strategy.value
    for profile in SCORING_PROFILE_IDS for strategy in (Strategy.TOMORROW, Strategy.D25)
)
_NAMES = ("model.json", "metadata.json")


class ModelHandoffError(ValueError):
    """Only stable, locally defined rejection codes are emitted."""


@dataclass(frozen=True, slots=True)
class ModelInspection:
    worker_pid: int
    probe_finished_at: str
    heads: tuple[Mapping[str, object], ...]


def _entries(directory: Path, names: tuple[str, ...], *, allow_subset: bool = False) -> tuple[str, ...]:
    if directory.is_symlink() or not directory.is_dir():
        raise ModelHandoffError("invalid_shared_model_layout")
    found = {p.name for p in islice(directory.iterdir(), len(names) + 1)}
    if not found or found - set(names) or not allow_subset and found != set(names):
        raise ModelHandoffError("invalid_shared_model_layout")
    return tuple(name for name in names if name in found)


def SharedModelPairs(root: Path, *, allow_subset: bool = False) -> tuple[Path, ...]:
    """Preview may omit whole pairs, while a handoff always requires all eight."""
    profiles = _entries(root, SCORING_PROFILE_IDS, allow_subset=allow_subset)
    strategies = (Strategy.TOMORROW.value, Strategy.D25.value)
    pairs = tuple(Path(profile) / strategy for profile in profiles
                  for strategy in _entries(root / profile, strategies, allow_subset=allow_subset))
    for pair in pairs:
        _entries(root / pair, _NAMES)
        for name in _NAMES:
            path = root / pair / name
            if path.is_symlink() or not path.is_file():
                raise ModelHandoffError("invalid_shared_model_file")
    return pairs


def _inspect(root: Path, pairs: tuple[Path, ...] = _PAIRS) -> ModelInspection:
    """A bounded fresh interpreter reads, validates and uses each pair in scratch."""
    result = ExecuteCommand(DiagnosticCommand(
        "model-baseline", (
            sys.executable, str(PROJECT_ROOT / "scripts/tools.py"), "--internal-worker",
            "scripts.training.models.model_baseline", "--", "--model-root", str(root), "--probe",
            *(arg for pair in pairs for arg in ("--pair", pair.as_posix())),
        ), timeout_seconds=240,
    ))
    summary = ProjectMapping(result.payload.get("summary")) if result.payload is not None else {}
    rows = summary.get("heads")
    pid = summary.get("worker_pid")
    finished = summary.get("probe_finished_at")
    if not isinstance(rows, list) or len(rows) != len(pairs) or not isinstance(pid, int) or not isinstance(finished, str):
        raise ModelHandoffError("model_worker_failed")
    heads = tuple(ProjectMapping(row) for row in rows)
    for pair, row in zip(pairs, heads, strict=True):
        if (row.get("profile"), row.get("strategy")) != pair.parts:
            raise ModelHandoffError("model_worker_identity_mismatch")
        if row.get("status") != "loaded":
            raise ModelHandoffError(f"{pair.as_posix()}/{row.get('reason')}")
        if (
            not IsSha256Text(row.get("model_sha256")) or not IsSha256Text(row.get("metadata_sha256"))
            or not IsSha256Text(row.get("model_hash")) or not IsSha256Text(row.get("quality_hash"))
            or not ProjectMapping(row.get("probe"))
        ):
            raise ModelHandoffError("model_worker_evidence_missing")
    if result.return_code or pid == os.getpid():
        raise ModelHandoffError("model_worker_failed")
    return ModelInspection(pid, finished, heads)


def _external_input(path: Path, option: str) -> Path:
    supplied = path.expanduser()
    if any(item.is_symlink() for item in (supplied, *supplied.parents)):
        raise ModelHandoffError("symbolic_link_not_allowed")
    root = ExternalPath(supplied, option)
    runtime = LoadRuntimeSettings(PROJECT_ROOT / "config/runtime.json", offline=True)
    if root is None or root.is_relative_to(runtime.data_paths.root.resolve()):
        raise ModelHandoffError("isolated_input_required")
    return root


def VerifySharedModels(shared_root: Path, *, allow_subset: bool = False) -> ModelInspection:
    """Check one already isolated batch, leaving the source and its timestamps untouched."""
    root = _external_input(shared_root, "--shared-root") / "models"
    pairs = SharedModelPairs(root, allow_subset=allow_subset)
    return _inspect(root, pairs)


def _read_file(path: Path) -> bytes:
    if any(directory.is_symlink() for directory in path.parents[:3]):
        raise ModelHandoffError("invalid_model_directory")
    return ReadRegularFile(path, maximum_bytes=(160 if path.name == "model.json" else 32) * 1024**2)


def _changes(destination: Path, inspected: ModelInspection) -> tuple[Path, ...]:
    if not destination.exists():
        return tuple(pair / name for pair in _PAIRS for name in _NAMES)
    changed: list[Path] = []
    for pair, row in zip(_PAIRS, inspected.heads, strict=True):
        for name in _NAMES:
            relative = pair / name
            if hashlib.sha256(_read_file(destination / relative)).hexdigest() != row[f"{relative.stem}_sha256"]:
                changed.append(relative)
    return tuple(changed)


def _stage(source: Path, candidate: Path, inspected: ModelInspection) -> None:
    for pair, row in zip(_PAIRS, inspected.heads, strict=True):
        (candidate / pair).mkdir(parents=True)
        for name in _NAMES:
            relative = pair / name
            raw = _read_file(source / relative)
            if hashlib.sha256(raw).hexdigest() != row[f"{relative.stem}_sha256"]:
                raise ModelHandoffError("source_changed_during_handoff")
            (candidate / relative).write_bytes(raw)


def _install(candidate: Path, destination: Path, changed: tuple[Path, ...]) -> None:
    """Only edit the caller's private staging tree. A9 owns the actual batch switch."""
    if not changed:
        return
    if not destination.exists():
        candidate.rename(destination)
        return
    previous = candidate.parent / "previous"
    installed: list[Path] = []
    try:
        for relative in changed:
            backup = previous / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.hardlink_to(destination / relative)
            (candidate / relative).replace(destination / relative)
            installed.append(relative)
    except (OSError, KeyboardInterrupt):
        for relative in reversed(installed):
            (previous / relative).replace(destination / relative)
        raise


def StageSharedModels(model_root: Path, shared_root: Path) -> tuple[ModelInspection, ModelInspection, tuple[Path, ...]]:
    """Copy only verified original bytes and check the candidate before touching any prior files."""
    source = _external_input(model_root, "--model-root")
    shared = _external_input(shared_root, "--shared-root")
    if not source.is_dir() or not shared.is_dir():
        raise ModelHandoffError("isolated_directory_required")
    if source.is_relative_to(shared) or shared.is_relative_to(source):
        raise ModelHandoffError("overlapping_model_roots")
    destination = shared / "models"
    existing = destination.exists()
    if existing or destination.is_symlink():
        SharedModelPairs(destination)
    original = _inspect(source)
    changed = _changes(destination, original)
    with TemporaryDirectory(prefix=".model-handoff-", dir=shared.parent) as temporary:
        candidate = Path(temporary) / "models"
        if changed:
            _stage(source, candidate, original)
        received = _inspect(candidate if changed else destination)
        if received.heads != original.heads or received.worker_pid == original.worker_pid:
            raise ModelHandoffError("model_evidence_mismatch")
        if destination.exists() != existing or destination.is_symlink():
            raise ModelHandoffError("staging_directory_changed")
        if existing:
            SharedModelPairs(destination)
        if _changes(destination, original) != changed:
            raise ModelHandoffError("staging_directory_changed")
        _install(candidate, destination, changed)
    return original, received, changed


def VerifyModelAdoption(
    inspection: ModelInspection, record: CommittedFreezeRecord, trade_date: date,
    *, expected_adopted_at: datetime | None = None,
) -> dict[str, object]:
    """Match an independently supplied formal record without inferring use from a file or process time."""
    freeze = record.freeze
    use = freeze.model_use
    if use is None or not freeze.is_formal:
        raise ModelHandoffError("formal_adoption_unverified")
    if freeze.trade_date != trade_date:
        raise ModelHandoffError("trade_date_mismatch")
    if expected_adopted_at is not None and (
        expected_adopted_at.utcoffset() is None or use.adopted_at != expected_adopted_at
    ):
        raise ModelHandoffError("adoption_time_mismatch")
    versions = dict(freeze.input_versions)
    matching = tuple(
        row for row in inspection.heads
        if row["strategy"] == freeze.strategy.value and row["profile"] == versions.get("scoring_profile")
    )
    if len(matching) != 1 or matching[0]["model_hash"] != use.model_hash:
        raise ModelHandoffError("adoption_model_identity_mismatch")
    if matching[0]["target"] != versions.get("prediction_target"):
        raise ModelHandoffError("adoption_target_mismatch")
    if (
        matching[0]["quality_hash"] != ContentHash(use.quality)
        or not use.quality.trained_at <= use.adopted_at <= use.generated_at <= record.committed_at
    ):
        raise ModelHandoffError("formal_adoption_mismatch")
    return {
        "profile": matching[0]["profile"], "strategy": freeze.strategy.value, "trade_date": trade_date.isoformat(),
        "model_hash": use.model_hash, "target": matching[0]["target"], "adopted_at": use.adopted_at.isoformat(),
        "generated_at": use.generated_at.isoformat(), "record_hash": record.payload_hash,
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--shared-root", required=True, type=Path, help="Existing private external shared directory")
    parser.add_argument("--model-root", type=Path, help="Export an isolated model copy. Omit to verify only")
    parser.add_argument("--adoption-record", type=Path, help="Read one separate original formal record in verify mode")
    parser.add_argument("--trade-date", type=date.fromisoformat, help="Expected market date of the formal record")
    parser.add_argument("--expected-adopted-at", type=datetime.fromisoformat, help="Expected first use, including offset")
    args = parser.parse_args()
    if (args.adoption_record is None) != (args.trade_date is None) or args.adoption_record and args.model_root:
        parser.error("use --adoption-record with --trade-date and without --model-root")
    if args.expected_adopted_at is not None and (
        args.adoption_record is None or args.expected_adopted_at.utcoffset() is None
    ):
        parser.error("--expected-adopted-at requires a UTC offset and --adoption-record")
    try:
        summary: dict[str, object] = {"quality_acceptance": "not_evaluated", "formal_adoption": "not_observed"}
        if args.model_root is not None:
            original, received, changed = StageSharedModels(args.model_root, args.shared_root)
            summary.update(
                source_worker_pid=original.worker_pid, identical_evidence=True,
                changed_files=[path.as_posix() for path in changed],
            )
        else:
            received = VerifySharedModels(args.shared_root)
        if args.adoption_record is not None:
            path = _external_input(args.adoption_record, "--adoption-record")
            record = CommittedRecordFromBytes(ReadRegularFile(path, maximum_bytes=16 * 1024**2))
            summary["formal_adoption"] = VerifyModelAdoption(
                received, record, args.trade_date, expected_adopted_at=args.expected_adopted_at,
            )
        summary.update(
            receiver_worker_pid=received.worker_pid, probe_finished_at=received.probe_finished_at,
            loaded=len(received.heads), heads=received.heads,
        )
    except ModelHandoffError as exc:
        EmitReport({"status": "failed", "summary": {"reason": str(exc)}})
        return 1
    except (OSError, ValueError, OverflowError, RecursionError):
        EmitReport({"status": "failed", "summary": {"reason": "invalid_or_unreadable_handoff"}})
        return 1
    EmitReport({"status": "passed", "summary": summary})
    return 0
