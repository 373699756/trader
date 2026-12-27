#!/usr/bin/env python3
"""Measure a fenced D25 V3 event fit and verify repeat model values."""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import tempfile
from pathlib import Path

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.core.paths import ExternalPath
from scripts.training.output_paths import RequireIndependentOutput
from trader.infra.serialization.canonical import ContentHash
from trader.infra.settings.data_paths import DataPaths
from trader.training.application.tomorrow_training import (
    TOMORROW_TRAINING_COMPUTE_THREADS,
    TOMORROW_TRAINING_PEAK_RSS_MIB,
)


def _configure_resources() -> None:
    for name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        os.environ[name] = str(TOMORROW_TRAINING_COMPUTE_THREADS)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--history-root", type=Path, required=True)
    parser.add_argument("--train-root", type=Path, required=True)
    parser.add_argument("--sample-root", type=Path, required=True)
    parser.add_argument("--expected-history-snapshot-hash", required=True, type=_sha256)
    parser.add_argument("--max-rss-mib", type=int, default=TOMORROW_TRAINING_PEAK_RSS_MIB)
    parser.add_argument("--output", type=Path, required=True, help="New evidence file outside all input and work directories")
    return parser


def _isolated_path(value: Path, option: str, protected: tuple[Path, ...]) -> Path:
    path = ExternalPath(value, option)
    if path is None:
        raise ValueError(f"{option} requires an external path")
    for root in protected:
        try:
            RequireIndependentOutput(path, root)
        except ValueError as exc:
            raise ValueError(f"{option} overlaps a protected input or work path") from exc
    return path


def Main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    from trader.infra.settings import LoadRuntimeSettings
    from trader.training.infra.resource_settings import LoadTrainingResourceSettings

    runtime = LoadRuntimeSettings(TOOL_ROOT / "config/runtime.json")
    sample_settings = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").samples
    try:
        protected = (runtime.project_root, runtime.data_paths.root, runtime.runtime_dir)
        history_root = _isolated_path(args.history_root, "--history-root", protected)
        reference = _isolated_path(
            DataPaths(history_root.parent).reference, "industry metadata", (*protected, history_root),
        )
        inputs = (*protected, history_root, reference, history_root.with_name(".history.lock"))
        train_root = _isolated_path(args.train_root, "--train-root", inputs)
        sample_root = _isolated_path(args.sample_root, "--sample-root", (*inputs, train_root))
        output = _isolated_path(args.output, "--output", (*inputs, train_root, sample_root))
        if args.output.expanduser().is_symlink() or output.exists():
            raise ValueError("--output requires a new file")
        if any(parent.exists() and not parent.is_dir() for parent in output.parents):
            raise ValueError("--output requires a directory parent")
        if args.max_rss_mib <= 0:
            raise ValueError("--max-rss-mib must be positive")
    except ValueError as exc:
        parser.error(str(exc))
    _configure_resources()
    from scripts.training.models.model_fingerprints import BuildModelFingerprints, LoadModelEvidence
    from trader.training.application.profile_training import TrainingRunResult
    from trader.training.entrypoints.training_progress import TrainingProgressPrinter
    from trader.training.infra.d25.contracts import StandardD25Profile
    from trader.training.infra.engine import ProfileTrainingRequest, RunRepackProfileTraining
    from trader.training.infra.training_settings import LoadD25TrainingSettings
    from trader.recommendation.domain.publication.models import Strategy
    from trader.recommendation.infra.settings.loading import LoadPredictionTargets

    from trader.bootstrap import BuildSQLitePolicy, ReadIndustrySnapshot
    from datetime import datetime
    from zoneinfo import ZoneInfo
    sqlite_policy = BuildSQLitePolicy(runtime)
    industry = ReadIndustrySnapshot(reference, datetime.now(ZoneInfo("Asia/Shanghai")), sqlite_policy)
    os.nice(10)
    before = _peak_rss_bytes()
    settings = LoadD25TrainingSettings(runtime.project_root, "v3")
    profile = StandardD25Profile("v3")
    target = LoadPredictionTargets(runtime.strategy_config_path).for_profile("v3", Strategy.D25)

    def fingerprint(run: TrainingRunResult) -> tuple[dict[str, object], ...] | None:
        if run.status != "engineering_ready":
            return None
        head, = run.heads
        identities, values = LoadModelEvidence(runtime, train_root, ("v3",), d25_only=True)
        identity, = identities
        if (
            head.strategy is not Strategy.D25 or identity["target"] != target.identity
            or identity["input_hash"] != run.training_input_hash
            or identity["model_hash"] != head.model_hash or identity["report_hash"] != head.report_hash
        ):
            return None
        return BuildModelFingerprints(("v3",), values, d25_only=True)

    with TrainingProgressPrinter() as progress:
        request = ProfileTrainingRequest(
            history_root,
            train_root,
            profile, profile.heads, settings,
            sample_root=sample_root,
            sample_settings=sample_settings,
            progress=progress,
            expected_history_snapshot_hash=args.expected_history_snapshot_hash,
            industry_snapshot=industry,
            d25_target=target,
        )
        result = RunRepackProfileTraining(request, sqlite_policy=sqlite_policy)
        stage_durations = progress.stage_durations
        first_values = fingerprint(result)
        repeated = RunRepackProfileTraining(request, sqlite_policy=sqlite_policy)
        repeated_values = fingerprint(repeated)
    peak = _peak_rss_bytes()
    budget = args.max_rss_mib * 1024 * 1024
    # Each independent fit publishes its own timestamp. The proof must name the surviving generation.
    event, = repeated.heads
    passed = (
        result.status == repeated.status == "engineering_ready"
        and result.training_input_hash == repeated.training_input_hash
        and first_values is not None and first_values == repeated_values
        and result.heads[0].report_hash == event.report_hash
        and peak <= budget
    )
    payload: dict[str, object] = {
        "status": "passed" if passed else "failed",
        "training_status": result.status,
        "repeat_training_status": repeated.status,
        "training_input_hash": repeated.training_input_hash,
        "strategy": event.strategy.value,
        "target": target.identity,
        "model_hash": event.model_hash,
        "report_hash": event.report_hash,
        "peak_rss_bytes": peak,
        "starting_peak_rss_bytes": before,
        "max_rss_bytes": budget,
        "sample_database_peak_bytes": max(result.sample_database_peak_bytes, repeated.sample_database_peak_bytes),
        "stage_durations_ms": {name: round(seconds * 1_000.0, 1) for name, seconds in stage_durations},
        "failure_reasons": [reason for run in (result, repeated) for head in run.heads for reason in head.failure_reasons],
    }
    payload["content_hash"] = ContentHash(payload)
    rendered = json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2) + "\n"
    _write_result(output, rendered)
    print(rendered, end="")
    return 0 if payload["status"] == "passed" else 1


def _peak_rss_bytes() -> int:
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)


def _sha256(value: str) -> str:
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise argparse.ArgumentTypeError("expected history snapshot hash must be lowercase SHA-256")
    return value


def _write_result(path: Path, rendered: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        # Publish the complete file only if no other writer has claimed this name during the two fits.
        os.link(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
