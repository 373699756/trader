"""Synthetic TRA-LR compute checks and isolated V5 sample comparison or reload diagnostics."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import sqlite3
import statistics
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import cast

import numpy as np

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.infra.atomic_files.json import AtomicReadJson, AtomicWriteJson
from trader.infra.settings.parser import Integer, ProfileMapping, ReadJsonObject, RequireExactKeys, RequireMapping
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.training.application.resources import TrainingSampleSettings
from trader.training.application.training_progress import TrainingFitDetail
from trader.training.domain.evaluation.baseline import MeanRankIc, PopulationSpearman
from trader.training.infra.d25.calibration import (
    AssessD25Probabilities,
    CalibrateD25Outcomes,
    HasD25ProbabilityLabels,
)
from trader.training.infra.d25.v5.contracts import V5_D25_HEAD
from trader.training.infra.d25.v5.probability import DecodeD25Tra, EncodeD25Tra, FitD25Tra
from trader.training.infra.probability_calibration import CalibratedOutcomes
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex, TrainingIndustryCounts
from trader.training.infra.sample_schema import SampleFormatId
from trader.training.infra.tra.configuration import ParseTraParameters, TraConfigurationDocument
from trader.training.infra.tra.settings import TraFittingParameters


def ProbeLiteKernels(parameters: TraFittingParameters) -> dict[str, object]:
    import torch

    from trader.training.infra.tra.network import ConfigureTraRuntime, PreserveTraRuntime, TraNetwork

    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    widths = sorted({parameters.hidden_channels, 8, 4}, reverse=True)
    cases = [(width, threads) for width in widths for threads in (1, 2, 4) if threads <= available]
    measurements: dict[str, list[float]] = {f"channels_{width}_threads_{threads}": [] for width, threads in cases}
    for repetition in range(5):
        with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
            for width, threads in cases if repetition % 2 else reversed(cases):
                options = replace(parameters, hidden_channels=width, compute_threads=threads)
                ConfigureTraRuntime(training=True, compute_threads=threads)
                torch.manual_seed(options.seed + repetition)
                values = torch.randn(options.batch_size, len(V5_D25_HEAD.feature_manifest.names), dtype=torch.float64)
                labels = torch.randint(3, (options.batch_size,))
                model = TraNetwork(V5_SAMPLE_LAYOUT.auxiliary, options.dropout, options.architecture)
                optimizer = torch.optim.AdamW(
                    model.parameters(), lr=options.learning_rate, weight_decay=options.weight_decay,
                )
                for step in range(7):
                    if step == 2:
                        started = time.perf_counter()
                    optimizer.zero_grad(set_to_none=True)
                    loss = model.training_loss(values.to(model.compute_dtype), labels, options)
                    loss.backward()
                    optimizer.step()
                measurements[f"channels_{width}_threads_{threads}"].append((time.perf_counter() - started) / 5)
    return {
        "seconds_per_batch": measurements,
        "median_seconds_per_batch": {name: statistics.median(values) for name, values in measurements.items()},
        "quality_evidence": False,
        "batch_size": parameters.batch_size,
        "experts": parameters.experts,
        "dtype": parameters.compute_dtype,
        "torch_version": torch.__version__,
    }


def QualityPassed(reference: dict[str, object], candidate: dict[str, object]) -> bool:
    baseline_rmse, trial_rmse = reference.get("root_mean_squared_error"), candidate.get("root_mean_squared_error")
    baseline_ic, trial_ic = reference.get("mean_daily_rank_ic"), candidate.get("mean_daily_rank_ic")
    if any(
        type(value) not in (int, float) or not math.isfinite(cast(float, value))
        for value in (baseline_rmse, trial_rmse, baseline_ic, trial_ic)
    ):
        return False
    return (
        cast(float, trial_rmse) <= cast(float, baseline_rmse) * 1.05
        and cast(float, trial_ic) >= cast(float, baseline_ic) - 0.01
    )


def _digest(path: Path, deadline: float) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024**2):
            _check(deadline)
            digest.update(chunk)
    return digest.hexdigest()


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("v5_lite_comparison_budget_exhausted")


def _peak_rss_mib() -> float | None:
    try:
        import resource
    except ImportError:
        return None
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / (1024**2 if sys.platform == "darwin" else 1024)


def _sample_signature(source: Path) -> tuple[tuple[int, int, int, int, int], ...]:
    stamps = tuple((source / name).stat() for name in ("complete.json", "samples.sqlite3"))
    return tuple((stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns) for stamp in stamps)


def _prepare(source: Path, work: Path, deadline: float, fit_dates: int, *, sqlite_policy: SQLiteIoPolicy) -> tuple[Path, Path]:
    if source.is_symlink() or any((source / name).is_symlink() for name in ("complete.json", "samples.sqlite3")):
        raise ValueError("V5 comparison source must not contain symbolic links")
    source_files = (source / "complete.json", source / "samples.sqlite3")
    if not all(path.is_file() for path in source_files):
        raise ValueError("V5 comparison source requires regular files")

    before = _sample_signature(source)
    manifest = AtomicReadJson(source / "complete.json")
    if not isinstance(manifest, dict) or manifest.get("sample_format") != SampleFormatId(V5_D25_HEAD.feature_manifest.names, V5_SAMPLE_LAYOUT):
        raise ValueError("V5 comparison requires a sealed compact sample cache")
    database = source / "samples.sqlite3"
    if shutil.disk_usage(work).free < database.stat().st_size * 2 + 512 * 1024**2:
        raise ValueError("V5 comparison snapshot space insufficient")
    baseline, candidate = work / "reference.sqlite3", work / "candidate.sqlite3"
    # Exact external snapshots; source and its manifest are never modified.
    for target in (baseline, candidate):
        with database.open("rb") as reader, target.open("xb") as writer:
            while chunk := reader.read(1024**2):
                _check(deadline)
                writer.write(chunk)
    if before != _sample_signature(source):
        raise ValueError("V5 sample source changed during snapshot")
    if _digest(baseline, deadline) != manifest.get("sha256") or _digest(candidate, deadline) != manifest.get("sha256"):
        raise ValueError("V5 sample snapshot digest mismatch")
    for path in (baseline, candidate):
        with SQLiteSession(path, SQLiteConnectionOptions(timeout_seconds=1), sqlite_policy=sqlite_policy) as connection:
            days = connection.run(
                "SELECT trade_date FROM sample_split_dates WHERE split_name='training' ORDER BY trade_date"
            ).fetchall()
            if fit_dates < 30 or len(days) < fit_dates:
                raise ValueError("V5 sample cache has insufficient fitting dates")
            if len(days) > fit_dates:
                with SQLiteTransaction(connection, immediate=True):
                    connection.run(
                        "DELETE FROM sample_split_dates WHERE split_name='training' AND trade_date<?", (days[-fit_dates][0],)
                    )
                    previous = connection.run("SELECT split_hash FROM sample_contract WHERE singleton=1").require_one()[0]
                    diagnostic_hash = hashlib.sha256(previous + f"diagnostic_tail_{fit_dates}".encode()).digest()
                    connection.run("UPDATE sample_contract SET split_hash=? WHERE singleton=1", (diagnostic_hash,))
    return baseline, candidate


def _sample_evidence(source: Path) -> dict[str, object]:
    manifest = AtomicReadJson(source / "complete.json")
    if not isinstance(manifest, dict):
        raise ValueError("V5 sample manifest is not an object")
    projection = {
        name: manifest[name]
        for name in ("identity", "sha256", "sample_format", "split_hash", "size_bytes", "modified_ns")
        if name in manifest and type(manifest[name]) in (str, int)
    }
    input_path = source / "quality-input.json"
    provenance: dict[str, object] | None = None
    if input_path.is_file():
        value = AtomicReadJson(input_path)
        if not isinstance(value, dict):
            raise ValueError("V5 quality input is not an object")
        provenance = {
            name: value[name]
            for name in (
                "snapshot_hash", "source_identity_hash", "input_descriptor_hash", "source_cutoff", "split_hash",
                "sample_identity", "rows", "source_codes", "fit_dates", "reused", "source_data_writes", "models_published",
            )
            if name in value and type(value[name]) in (str, int, bool)
        }
    return {"sample_manifest": projection, "quality_input": provenance}


def _parameters(path: Path) -> tuple[int, TraFittingParameters]:
    from trader.training.infra.resource_settings import ReadTrainingConfiguration

    document = ReadTrainingConfiguration(path)
    profile = ProfileMapping(document.get("profiles"), "v5", "training.profiles")
    RequireExactKeys(profile, {"fit_dates", "minimum_industry_training_rows", "tra"}, "training.v5")
    parameters = ParseTraParameters(
        RequireMapping(profile, "tra"), Integer(profile, "minimum_industry_training_rows", minimum=1)
    )
    configured = TOOL_ROOT / "config" / "training.json"
    if path.resolve() != configured.resolve():
        active = ProfileMapping(ReadTrainingConfiguration(configured).get("profiles"), "v5", "training.profiles")
        epochs = Integer(RequireMapping(active, "tra"), "epochs", minimum=1)
        if parameters.epochs != epochs:
            raise ValueError(f"V5 D25 diagnostics require exactly {epochs} epochs")
    return Integer(profile, "fit_dates", minimum=30), parameters


@dataclass
class _FitTimer:
    work: Path
    deadline: float
    phase: str = "preparation"
    changed: float = field(default_factory=time.monotonic)
    last_report: float = 0.0
    epoch: int = 0
    seconds: dict[str, float] = field(default_factory=dict)

    def switch(self, phase: str) -> None:
        now = time.monotonic()
        self.seconds[self.phase] = self.seconds.get(self.phase, 0.0) + now - self.changed
        self.phase, self.changed = phase, now

    def progress(self, detail: TrainingFitDetail) -> None:
        _check(self.deadline)
        self.switch(detail.phase)
        self.epoch = max(self.epoch, detail.epoch)
        if time.monotonic() - self.last_report >= 10:
            AtomicWriteJson(self.work / "progress.json", {**asdict(detail), "phase_seconds": self.seconds}, indent=2)
            self.last_report = time.monotonic()


def _quality(
    source: Path,
    work: Path,
    deadline: float,
    baseline: tuple[int, TraFittingParameters],
    candidate: tuple[int, TraFittingParameters], *, sqlite_policy: SQLiteIoPolicy,
    sample_settings: TrainingSampleSettings,
) -> dict[str, object]:
    if baseline[0] != candidate[0] or baseline[1].minimum_industry_training_rows != candidate[1].minimum_industry_training_rows:
        raise ValueError("V5 compute comparison requires identical fit dates and industry thresholds")
    from trader.training.infra.tra.network import PreserveTraRuntime

    prepared = time.monotonic()
    paths = _prepare(source, work, deadline, baseline[0], sqlite_policy=sqlite_policy)
    preparation_seconds = time.monotonic() - prepared
    reference, options = baseline[1], candidate[1]
    summaries: list[dict[str, object]] = []

    split_hashes = []
    for path in paths:
        with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
            split_hashes.append(connection.run("SELECT split_hash FROM sample_contract WHERE singleton=1").require_one()[0].hex())
    feature_names = V5_D25_HEAD.feature_manifest.names
    with (
        PreserveTraRuntime(),
        SQLiteTrainingSampleIndex(
            paths[0], feature_names, prepared_split_hash=split_hashes[0], sequence_layout=V5_SAMPLE_LAYOUT, sqlite_policy=sqlite_policy,
            sample_settings=sample_settings,
        ) as old,
        SQLiteTrainingSampleIndex(
            paths[1], feature_names, prepared_split_hash=split_hashes[1], sequence_layout=V5_SAMPLE_LAYOUT, sqlite_policy=sqlite_policy,
            sample_settings=sample_settings,
        ) as new,
    ):
        by_industry = {count.industry: count for count in new.industry_counts(V5_D25_HEAD)}
        eligible = _eligible_industries(by_industry, options)
        if len(eligible) < 3:
            raise ValueError("V5 needs three eligible industries in the configured fitting window")
        selected = (eligible[0], eligible[len(eligible) // 2], eligible[-1])
        coverage = {
            "fit_dates": baseline[0],
            "eligible_industries": len(eligible),
            "snapshot_and_verification_seconds": preparation_seconds,
            "candidate_industries": len(by_industry),
            "selected": selected,
            "excluded": sorted(set(by_industry) - set(eligible)),
            **_sample_evidence(source),
        }
        AtomicWriteJson(work / "coverage.json", coverage, indent=2)
        for industry in selected:
            pair: dict[str, dict[str, object]] = {}
            cases = (("candidate", new, options), ("reference", old, reference))
            for name, samples, parameters in cases if len(summaries) % 2 == 0 else reversed(cases):
                _check(deadline)
                counts = by_industry[industry]
                AtomicWriteJson(work / "current.json", {"case": name, "head": "d25", "industry": industry}, indent=2)
                started = time.monotonic()
                timer = _FitTimer(work, deadline)
                metrics = _fit_validate_event(samples, counts, parameters, timer, timer.progress)
                timer.switch("completed")
                pair[name] = {
                    **metrics,
                    "seconds": time.monotonic() - started,
                    "training_rows": counts.training,
                    "actual_epochs": timer.epoch,
                    "phase_seconds": timer.seconds,
                    "process_peak_rss_mib": _peak_rss_mib(),
                    "parameters": asdict(parameters),
                }
                AtomicWriteJson(work / "latest_pair.json", pair, indent=2)
            passed = QualityPassed(pair["reference"], pair["candidate"])
            summaries.append({
                "industry": industry, "head": "d25", "passed": passed, "cases": pair,
                "time_ratio": cast(float, pair["candidate"]["seconds"]) / cast(float, pair["reference"]["seconds"]),
            })
            AtomicWriteJson(work / "comparisons.json", {"comparisons": summaries}, indent=2)
            if not passed:
                return {
                    "passed": False,
                    "reason": "quality_gate_failed",
                    "coverage": coverage,
                    "comparisons": summaries,
                    "stopped_after_failure": True,
                }
    return {"passed": True, "coverage": coverage, "comparisons": summaries}


class _FitCancelledError(InterruptedError):
    """Explicit diagnostic cancellation at a completed training batch."""


def _eligible_industries(counts: dict[str, TrainingIndustryCounts], options: TraFittingParameters) -> list[str]:
    return sorted(
        (
            name for name, count in counts.items()
            if count.training >= options.minimum_industry_training_rows and count.calibration and count.validation
        ),
        key=lambda name: (counts[name].training, name),
    )


def _fit_validate_event(
    samples: SQLiteTrainingSampleIndex,
    counts: TrainingIndustryCounts,
    options: TraFittingParameters,
    timer: _FitTimer,
    progress: Callable[[TrainingFitDetail], None],
    *,
    reload_path: Path | None = None,
) -> dict[str, object]:
    """Fit on training rows only and score a held-out industry after calibration."""
    from trader.training.infra.tra.network import ConfigureTraRuntime, TraNetwork

    def check() -> None:
        _check(timer.deadline)

    def report(epoch: int, completed: int, total: int) -> None:
        progress(TrainingFitDetail(
            counts.industry, counts.training, "training", epoch, options.epochs, completed, total,
        ))

    with samples.d25_probability_training_data(counts, V5_D25_HEAD, check) as (training, _):
        if not HasD25ProbabilityLabels(training.labels):
            raise ValueError("V5 industry training lacks one of the three return classes")
        positives = int(np.count_nonzero(training.labels == 2))
        model, logits = FitD25Tra(training, options, options.compute_threads, check, report=report)
    timer.switch("calibration")
    calibration_scores = np.empty((counts.calibration, 3))
    calibration_labels = np.empty(counts.calibration)
    position = 0
    for batch in samples.iter_batches(counts.industry, V5_D25_HEAD, "calibration"):
        check()
        end = position + len(batch.labels)
        calibration_scores[position:end] = logits(batch.features)
        calibration_labels[position:end] = batch.labels
        position = end
    if position != counts.calibration:
        raise ValueError("V5 calibration coverage changed")
    calibration = CalibrateD25Outcomes(calibration_scores, calibration_labels, check)
    timer.switch("reload_and_validation")
    reloaded = None
    if reload_path is not None:
        AtomicWriteJson(reload_path, {"model": EncodeD25Tra(model), "calibration": asdict(calibration)}, indent=2)
        raw = ReadJsonObject(reload_path)
        loaded = DecodeD25Tra(raw["model"], len(V5_D25_HEAD.feature_manifest.names))
        if loaded != model or raw["calibration"] != asdict(calibration):
            raise ValueError("V5 lifecycle tensors, normalization or calibration changed during reload")
        reloaded = TraNetwork(V5_SAMPLE_LAYOUT.auxiliary, loaded.dropout, loaded.architecture)
        reloaded.load_tensors(loaded.tensors)
        reloaded.eval()
    ConfigureTraRuntime(training=False)
    scores = np.empty((counts.validation, 3))
    labels = np.empty(counts.validation)
    dates: list[date] = []
    for batch in samples.iter_batches(counts.industry, V5_D25_HEAD, "validation"):
        check()
        expected = logits(batch.features)
        if reloaded is not None:
            actual = reloaded.predict((batch.features - np.asarray(model.means)) / np.asarray(model.scales))
            if not np.array_equal(expected, actual):
                raise ValueError("V5 lifecycle reload predictions changed")
        start = len(dates)
        dates.extend(batch.trade_dates)
        scores[start:len(dates)], labels[start:len(dates)] = expected, batch.labels
    if len(dates) != counts.validation or not dates:
        raise ValueError("V5 lifecycle validation coverage changed")
    assessment = AssessD25Probabilities(
        scores, labels, calibration, validation_dates=tuple(sorted(set(dates))), scored_dates=set(dates),
        sample_rows=len(dates), labeled_rows=len(dates), training_rows=counts.training, training_positive_rows=positives,
    )
    if assessment.brier is None:
        raise ValueError("V5 validation Brier score unavailable")
    daily: dict[date, list[tuple[float, float]]] = {}
    probabilities = CalibratedOutcomes(scores, calibration)[:, 2]
    for day, probability, hit in zip(dates, probabilities, labels == 2, strict=True):
        daily.setdefault(day, []).append((float(probability), float(hit)))
    return {
        "target": V5_D25_HEAD.target_column,
        "predicted_rows": assessment.scored_rows,
        "brier": assessment.brier,
        "baseline_brier": assessment.baseline_brier,
        "root_mean_squared_error": math.sqrt(assessment.brier),
        "mean_daily_rank_ic": MeanRankIc(tuple(PopulationSpearman(tuple(pairs)) for pairs in daily.values())),
        **({"reload_predictions_exact": True, "model_snapshot_exact": True} if reloaded is not None else {}),
    }


def _largest(
    source: Path,
    work: Path,
    deadline: float,
    configuration: tuple[int, TraFittingParameters],
    *,
    sqlite_policy: SQLiteIoPolicy,
    sample_settings: TrainingSampleSettings,
    cancel_after_batches: int | None = None,
) -> dict[str, object]:
    from trader.training.infra.implementation_identity import TrainingImplementationIdentity
    from trader.training.infra.tra.network import PreserveTraRuntime

    paths = _prepare(source, work, deadline, configuration[0], sqlite_policy=sqlite_policy)
    source_stamps = _sample_signature(source)
    manifest_hash = _digest(source / "complete.json", deadline)
    sample_hash = ReadJsonObject(source / "complete.json")["sha256"]
    with SQLiteSession(paths[1], SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
        split_hash = connection.run("SELECT split_hash FROM sample_contract WHERE singleton=1").require_one()[0].hex()
    options = configuration[1]
    heads: list[dict[str, object]] = []
    try:
        with PreserveTraRuntime(), SQLiteTrainingSampleIndex(
            paths[1], V5_D25_HEAD.feature_manifest.names, prepared_split_hash=split_hash,
            sequence_layout=V5_SAMPLE_LAYOUT, sqlite_policy=sqlite_policy,
            sample_settings=sample_settings,
        ) as samples:
            by_industry = {count.industry: count for count in samples.industry_counts(V5_D25_HEAD)}
            eligible = _eligible_industries(by_industry, options)
            if not eligible:
                raise ValueError("V5 lifecycle requires an eligible D25 industry")
            industry = eligible[-1]
            coverage = {
                "selection": "largest_eligible_by_d25_training_rows",
                "industry": industry,
                "fit_dates": configuration[0],
                "eligible_industries": len(eligible),
                "training_implementation_identity": TrainingImplementationIdentity(),
                **_sample_evidence(source),
            }
            AtomicWriteJson(work / "coverage.json", coverage, indent=2)
            _check(deadline)
            counts = by_industry[industry]
            timer = _FitTimer(work, deadline)

            def progress(detail: TrainingFitDetail) -> None:
                timer.progress(detail)
                if cancel_after_batches is not None and detail.completed_batches >= cancel_after_batches:
                    raise _FitCancelledError("explicit_batch_cancellation")

            AtomicWriteJson(work / "current.json", {"head": "d25", "industry": industry}, indent=2)
            try:
                metrics = _fit_validate_event(
                    samples, counts, options, timer, progress, reload_path=work / "d25-model.json",
                )
            except _FitCancelledError:
                timer.switch("cancelled")
                outcome: dict[str, object] = {"fit_completed": False, "cancellation_observed": True}
            else:
                if cancel_after_batches is not None:
                    raise ValueError("V5 lifecycle cancellation point was not reached")
                outcome = {"fit_completed": True, **metrics}
                timer.switch("completed")
            if tuple(samples.workspace.glob("sample-fit-*")):
                raise ValueError("V5 lifecycle sample workspace was not released")
            heads.append({
                "head": "d25", "industry": industry, "counts": asdict(counts),
                "actual_epochs": timer.epoch, "phase_seconds": timer.seconds,
                "sample_workspaces_released": True, **outcome,
            })
            AtomicWriteJson(work / "heads.json", {"heads": heads}, indent=2)
    finally:
        if (
            _sample_signature(source) != source_stamps
            or _digest(source / "complete.json", deadline) != manifest_hash
            or _digest(source / "samples.sqlite3", deadline) != sample_hash
        ):
            raise ValueError("V5 lifecycle source changed")
    return {
        "passed": True, "coverage": coverage, "heads": heads, "parameters": asdict(options),
        "quality_evidence": False, "performance_evidence": False, "source_unchanged": True,
        "cancellation_only": cancel_after_batches is not None, "models_published": 0,
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--sample-root", type=Path)
    parser.add_argument("--candidate-config", type=Path)
    parser.add_argument("--reference-config", type=Path)
    parser.add_argument("--runtime-config", type=Path)
    parser.add_argument("--quality-only", action="store_true")
    parser.add_argument("--largest-only", action="store_true", help="fit and reload the largest eligible V5 industry")
    parser.add_argument("--cancel-after-batches", type=int, help="largest-only cancellation exercise per head")
    parser.add_argument("--prepare-samples", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    from trader.bootstrap import BuildSQLitePolicy
    from trader.infra.settings import LoadRuntimeSettings
    from trader.training.infra.resource_settings import LoadTrainingResourceSettings
    work = args.work_root.resolve()
    project = TOOL_ROOT
    if args.largest_only and (args.quality_only or args.reference_config is not None or args.prepare_only):
        raise ValueError("V5 largest-only cannot run a quality comparison or prepare-only")
    if args.cancel_after_batches is not None and (not args.largest_only or args.cancel_after_batches < 1):
        raise ValueError("V5 cancellation requires largest-only and a positive batch count")
    if args.quality_only and args.prepare_only:
        raise ValueError("V5 quality-only and prepare-only are mutually exclusive")
    if args.sample_root is not None and args.candidate_config is None:
        raise ValueError("--sample-root requires --candidate-config")
    if args.prepare_only and not args.prepare_samples:
        raise ValueError("V5 prepare-only requires explicit prepare-samples")
    if args.prepare_samples and args.sample_root is None:
        raise ValueError("V5 sample preparation requires an explicit sample root")
    if (args.quality_only or args.largest_only) and (args.sample_root is None or args.candidate_config is None):
        raise ValueError("V5 quality-only/largest-only requires samples and a candidate configuration")
    runtime = LoadRuntimeSettings(args.runtime_config or project / "config/runtime.json")
    sqlite_policy = BuildSQLitePolicy(runtime)
    sample_settings = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").samples
    if work.exists() or work.is_relative_to(project):
        raise ValueError("V5 lite diagnostic requires a new external work directory")
    if args.sample_root is not None and (
        work.is_relative_to(args.sample_root.resolve()) or args.sample_root.resolve().is_relative_to(work)
    ):
        raise ValueError("V5 lite output must be independent of source")
    work.mkdir(parents=True)
    report: dict[str, object] = {
        "status": "degraded",
        "summary": {"full_training": False, "production_authority": False},
    }
    summary = report["summary"]
    assert isinstance(summary, dict)
    try:
        deadline = time.monotonic() + 3 * 3600
        baseline = _parameters(args.reference_config or project / "config" / "training.json")
        if not args.largest_only:
            summary["reference_configuration"] = TraConfigurationDocument(*baseline)
        candidate = _parameters(args.candidate_config) if args.candidate_config is not None else None
        if candidate is not None:
            summary["candidate_configuration"] = TraConfigurationDocument(*candidate)
        AtomicWriteJson(work / "result.json", report, indent=2)
        if args.prepare_samples:
            from scripts.training.samples.v5_quality_samples import PrepareV5QualitySamples

            prepared = PrepareV5QualitySamples(
                runtime,
                project,
                args.sample_root,
                work,
                deadline,
                sqlite_policy=sqlite_policy,
                sample_settings=sample_settings,
            )
            summary["sample_preparation"] = {
                "sample_root": str(prepared.root),
                "snapshot_hash": prepared.snapshot_hash,
                "source_identity_hash": prepared.source_identity_hash,
                "input_descriptor_hash": prepared.input_descriptor_hash,
                "source_cutoff": prepared.source_cutoff,
                "split_hash": prepared.split_hash,
                "sample_identity": prepared.sample_identity,
                "rows": prepared.rows,
                "source_codes": prepared.source_codes,
                "fit_dates": prepared.fit_dates,
                "reused": prepared.reused,
                "source_data_writes": 0,
                "models_published": 0,
            }
            AtomicWriteJson(prepared.root / "quality-input.json", summary["sample_preparation"], indent=2)
        if args.prepare_only:
            summary["reason"] = "sample_preparation_only"
            summary["quality_evidence"] = False
            report["status"] = "passed"
        elif args.quality_only or args.largest_only:
            summary["compute_probe_skipped"] = True
        else:
            summary["compute"] = ProbeLiteKernels(baseline[1])
        AtomicWriteJson(work / "result.json", report, indent=2)
        if args.largest_only:
            if candidate is None:
                raise ValueError("V5 largest-only requires a candidate configuration")
            summary["quality_evidence"] = False
            summary["performance_evidence"] = False
            summary["lifecycle"] = _largest(
                args.sample_root.absolute(), work, deadline, candidate, sqlite_policy=sqlite_policy,
                cancel_after_batches=args.cancel_after_batches,
                sample_settings=sample_settings,
            )
            report["status"] = "passed"
        elif not args.prepare_only and args.sample_root is not None and candidate is not None:
            summary["quality"] = quality = _quality(
                args.sample_root.absolute(), work, deadline, baseline, candidate, sqlite_policy=sqlite_policy,
                sample_settings=sample_settings,
            )
            report["status"] = "passed" if quality["passed"] else "degraded"
        elif not args.prepare_only:
            summary["reason"] = "quality_not_requested"
    except (OSError, ValueError, RuntimeError, sqlite3.Error, ImportError) as exc:
        summary["failure"] = f"{type(exc).__name__}: {exc}"
    except KeyboardInterrupt:
        summary["failure"] = "interrupted"
    finally:
        # Only the two exact diagnostic snapshots are disposable; retain reports.
        for name in ("reference.sqlite3", "candidate.sqlite3"):
            (work / name).unlink(missing_ok=True)
        AtomicWriteJson(work / "result.json", report, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 1
