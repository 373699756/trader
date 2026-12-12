"""Train all alignment contracts against an explicitly external frozen history copy."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict
from zoneinfo import ZoneInfo

from scripts.core.paths import PROJECT_ROOT as TOOL_ROOT
from scripts.core.reporting import EmitReport
from scripts.training.jobs.history_inputs import InspectHistoryInputs, PublishedInputSignature, RequireHistoryCopyReference
from scripts.training.jobs.workload_measurement import MeasureSamplePreparation, MeasureTrainingRun, PeakProcessRssBytes
from scripts.training.output_paths import RequireIndependentOutput
from scripts.training.resources.execution_selection import (
    CpuCandidate, ExecutionCandidate, ExecutionComponent, FanoutCandidate, ParseExecutionComponents,
)

if TYPE_CHECKING:
    from scripts.training.resources.execution_candidates import TrainingExecutionExperiment
    from scripts.training.samples.computation_candidates import ComputationCandidate
    from scripts.training.samples.computation_candidates import ComputationCandidateCounts
    from scripts.training.resources.scheduling_candidates import SchedulingCandidate
    from scripts.training.resources.scheduling_candidates import SchedulingExperiment
    from trader.download.domain.current_industry import CurrentIndustrySnapshot
    from trader.infra.settings import RuntimeSettings
    from trader.infra.sqlite_policy import SqliteIoPolicy
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId


class _MeasurementOptions(TypedDict, total=False):
    published_history_read_only: bool
    sample_cache_transfer: Literal["copy", "hardlink"]
    scheduling_candidate: SchedulingCandidate
    scheduling_evidence: Path
    computation_candidate: ComputationCandidate
    execution_candidate: ExecutionCandidate
    cpu_candidate: CpuCandidate
    execution_components: tuple[ExecutionComponent, ...]
    fanout_candidate: FanoutCandidate
    measure_sample_components: bool


def _probe(
    history: Path,
    work: Path,
    profiles: tuple[ScoringProfileId, ...] | None = None,
    *,
    runtime_config: Path | None = None, sqlite_policy: SqliteIoPolicy,
    require_reuse: bool = True,
    published_history_read_only: bool = False,
    sample_cache_transfer: Literal["copy", "hardlink"] = "copy",
    scheduling_candidate: SchedulingCandidate = "baseline",
    scheduling_evidence: Path | None = None,
    computation_candidate: ComputationCandidate = "baseline",
    execution_candidate: ExecutionCandidate = "baseline",
    cpu_candidate: CpuCandidate = "baseline",
    execution_components: tuple[ExecutionComponent, ...] = (),
    fanout_candidate: FanoutCandidate = "baseline",
    measure_sample_components: bool = False,
) -> dict[str, object]:
    # Load diagnostic types only after main selects the measured product checkout.
    from scripts.training.jobs.training_performance import TrainingReuseFailures
    from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource

    from trader.bootstrap import ReadIndustrySnapshot
    from trader.infra.settings import LoadRuntimeSettings
    from trader.infra.settings.data_paths import DataPaths
    from trader.recommendation.domain.market.history_alignment import HISTORY_ALIGNMENT_CONTRACT
    from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
    from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
    from trader.training.infra.implementation_identity import TrainingImplementationIdentity

    project = TOOL_ROOT
    history, work = history.resolve(), work.resolve()
    if (history.is_relative_to(project) and not published_history_read_only) or work.is_relative_to(project) or work == history:
        raise ValueError("training_alignment_requires_external_history_copy")
    if work.exists() or history.is_relative_to(work) or work.is_relative_to(history):
        raise ValueError("training_alignment_requires_new_separate_output")
    config = (runtime_config or project / "config/runtime.json").resolve()
    runtime = LoadRuntimeSettings(config)
    if published_history_read_only and history != runtime.data_paths.history.resolve():
        raise ValueError("training_alignment_requires_configured_published_history")
    if not published_history_read_only and history == runtime.data_paths.history.resolve():
        raise ValueError("training_alignment_published_history_requires_explicit_read_only_mode")
    if published_history_read_only:
        RequireHistoryCopyReference(history, sqlite_policy)
    if work.is_relative_to(runtime.data_paths.root.resolve()) or work.is_relative_to(runtime.project_root.resolve()):
        raise ValueError("training_alignment_requires_external_output")
    source_files = PublishedInputSignature(history) if published_history_read_only else ()
    industry = ReadIndustrySnapshot(DataPaths(history.parent).reference, datetime.now(ZoneInfo("Asia/Shanghai")), sqlite_policy)
    source = SQLiteHistoryTrainingInputSnapshot.open(history, industry_snapshot=industry, sqlite_policy=sqlite_policy)
    identity = source.snapshot.snapshot_hash
    training_identity = source.snapshot.training_input_hash
    work.mkdir(parents=True)
    started = time.monotonic()
    profiles = SCORING_PROFILE_IDS if profiles is None else profiles
    configuration_hash = hashlib.sha256(
        b"".join(
            hashlib.sha256((runtime.project_root / "config" / name).read_bytes()).digest()
            for name in ("training.json", "features.json")
        )
    ).hexdigest()
    schedule_scope: AbstractContextManager[SchedulingExperiment | None] = nullcontext(None)
    scheduling_report: dict[str, object] = {"name": "baseline", "production_enabled": False, "performance_evidence": False}
    if scheduling_candidate != "baseline":
        if scheduling_evidence is None:
            raise ValueError("training_scheduling_requires_measured_evidence")
        from scripts.training.resources.scheduling_candidates import LoadSchedulingEvidence
        from scripts.training.resources.scheduling_candidates import ProjectSchedulingExperiment
        from scripts.training.resources.scheduling_candidates import UseSchedulingCandidate
        from trader.infra.disk_probe import DiskProbe

        medium = runtime.disk_medium or DiskProbe().inspect(runtime.data_paths.root).kind
        evidence = LoadSchedulingEvidence(
            scheduling_evidence,
            source_hash=identity,
            configuration_hash=configuration_hash,
            implementation_hash=TrainingImplementationIdentity(),
            profiles=profiles,
            medium=medium,
        )
        schedule_scope = UseSchedulingCandidate(scheduling_candidate, evidence)
    elif scheduling_evidence is not None:
        raise ValueError("training_scheduling_evidence_requires_candidate")
    computation_scope: AbstractContextManager[ComputationCandidateCounts | None] = nullcontext(None)
    computation_report: dict[str, object] = {"name": "baseline", "production_enabled": False, "performance_evidence": False}
    if computation_candidate != "baseline":
        from scripts.training.samples.computation_candidates import ProjectComputationCandidate
        from scripts.training.samples.computation_candidates import UseComputationCandidate

        computation_scope = UseComputationCandidate(computation_candidate)
    execution_scope: AbstractContextManager[TrainingExecutionExperiment | None] = nullcontext(None)
    execution_report: dict[str, object] = {"execution": "baseline", "cpu": "baseline", "production_enabled": False, "performance_evidence": False}
    if execution_candidate != "baseline" or cpu_candidate != "baseline" or fanout_candidate != "baseline" or execution_components:
        if not (runtime.project_root / "src/trader/training/infra/execution_options.py").is_file():
            raise ValueError("training_execution_candidate_unsupported_checkout")
        from scripts.training.resources.execution_candidates import ProjectTrainingExecutionExperiment, UseTrainingExecutionCandidate

        execution_scope = UseTrainingExecutionCandidate(
            execution_candidate, cpu_candidate, components=execution_components, fanout=fanout_candidate,
        )
    with (
        execution_scope as execution,
        schedule_scope as schedule,
        computation_scope as computation,
        ReadOnlyTrainingSource(history) if published_history_read_only else nullcontext(),
    ):
        initial = MeasureTrainingRun(runtime, history, work, profiles, industry_snapshot=industry)
        _write_workload_checkpoint(work, "initial", initial)
        repeat = MeasureTrainingRun(runtime, history, work, profiles, industry_snapshot=industry) if initial["complete"] else None
        if repeat is not None:
            _write_workload_checkpoint(work, "all_artifacts_reuse", repeat)
        sample_reuse = (
            _sample_reuse(
                runtime,
                history,
                work,
                profiles,
                initial,
                industry_snapshot=industry,
                transfer=sample_cache_transfer,
                measure_sample_components=measure_sample_components,
            )
            if initial["complete"] else None
        )
        if sample_reuse is not None:
            _write_workload_checkpoint(work, "sample_reuse", sample_reuse)
    if schedule is not None:
        scheduling_report = ProjectSchedulingExperiment(schedule)
    if computation is not None:
        computation_report = ProjectComputationCandidate(computation)
    if execution is not None:
        execution_report = ProjectTrainingExecutionExperiment(execution)
    elif initial["complete"] and repeat is not None and sample_reuse is not None:
        baseline_runs = _baseline_execution_runs(initial, repeat, sample_reuse)
        if baseline_runs is not None:
            execution_report["runs"] = baseline_runs
    after = SQLiteHistoryTrainingInputSnapshot.open(history, industry_snapshot=industry, sqlite_policy=sqlite_policy).snapshot
    unchanged = after.snapshot_hash == identity and after.training_input_hash == training_identity
    files_unchanged = not published_history_read_only or source_files == PublishedInputSignature(history)
    released = scheduling_report.get("pending_requests", 0) == scheduling_report.get("reserved_threads", 0) == 0
    complete = bool(initial["complete"] and repeat is not None and repeat["complete"] and unchanged and files_unchanged and released)
    equal = repeat is not None and initial["numeric_fingerprints"] == repeat["numeric_fingerprints"]
    reuse_failures = TrainingReuseFailures(initial, repeat, profiles)
    return {
        "status": "passed" if complete and equal and sample_reuse is not None
        and not sample_reuse["failures"] and (not require_reuse or not reuse_failures) else "degraded",
        "summary": {
            "alignment_contract": HISTORY_ALIGNMENT_CONTRACT,
            "profiles": initial["profiles"],
            "execution": initial["execution"],
            "initial": initial,
            "repeat": repeat,
            "sample_reuse": sample_reuse,
            "scheduling_candidate": scheduling_report,
            "computation_candidate": computation_report,
            "execution_candidate": execution_report,
            "repeat_model_values_equal": equal,
            "repeat_reuse_verified": not reuse_failures,
            "repeat_reuse_required": require_reuse,
            "repeat_reuse_failures": reuse_failures,
            "source_codes": len(source.snapshot.training_codes),
            "snapshot_hash": identity,
            "training_input_hash": training_identity,
            "industry_snapshot_hash": source.snapshot.industry_snapshot.content_hash,
            "industry_publication_hash": industry.publication_hash,
            "source_identity_unchanged": unchanged,
            "input_mode": "published_history_read_only" if published_history_read_only else "external_history_copy",
            "source_files_unchanged": files_unchanged,
            "source_data_writes": 0,
            "published_source_guard": "sqlite_mode_ro; due_projection_persist_false; fitter_unmodified"
            if published_history_read_only else "not_required_for_isolated_copy",
            "reloaded_heads": initial["reloaded_heads"],
            "process_peak_rss_bytes": PeakProcessRssBytes(),
            "seconds": initial["seconds"],
            "total_seconds": round(time.monotonic() - started, 6),
            "settings": "configured_unmodified",
            "training_configuration_sha256": configuration_hash,
            "training_implementation_sha256": TrainingImplementationIdentity(),
            "production_authority": False,
            "return_validation": "not_evaluated",
            "prediction_comparison": "persisted_model_values_and_validation_metrics; no separate input replay",
            "cache_conditions": "operating_system_cache_uncontrolled; sample_copy_verification_precedes_refit",
        },
    }


def _write_workload_checkpoint(
    work: Path,
    name: Literal["initial", "all_artifacts_reuse", "sample_preparation", "sample_refit", "sample_reuse"],
    result: dict[str, object],
) -> None:
    from trader.infra.atomic_files.json import AtomicWriteJson

    directory = work / "workload-checkpoints"
    if directory.is_symlink() or directory.exists() and not directory.is_dir():
        raise ValueError("training_workload_checkpoint_directory_invalid")
    path = directory / (name + ".json")
    if path.exists() or path.is_symlink():
        raise FileExistsError("training_workload_checkpoint_output_exists")
    AtomicWriteJson(path, {
        "workload": name,
        "audit_state": "pending_final_source_and_reuse_audit",
        "performance_acceptance": False,
        "production_authority": False,
        "result": result,
    })


def _sample_reuse(
    runtime: RuntimeSettings,
    history: Path,
    work: Path,
    profiles: tuple[ScoringProfileId, ...],
    initial: dict[str, object],
    *,
    industry_snapshot: CurrentIndustrySnapshot,
    transfer: Literal["copy", "hardlink"] = "copy",
    measure_sample_components: bool = False,
) -> dict[str, object]:
    from scripts.training.jobs.training_performance import TrainingSamplePreparationFailures
    from scripts.training.jobs.training_performance import TrainingSampleReuseFailures

    selected = tuple(profile for profile in profiles if profile != "v1")
    result: dict[str, object] = {
        "profiles": selected,
        "not_applicable_profiles": tuple(profile for profile in profiles if profile == "v1"),
        "run": None,
        "preparation": None,
        "preparation_seconds": None,
        "copy_verification_seconds": None,
        "copied_bytes": 0,
        "linked_bytes": 0,
        "cache_transfer_method": transfer,
        "preparation_cache_released_after_verification": False,
        "cache_verified": False,
        "model_files_copied": 0,
        "source_cache_unchanged": None,
        "target_cache_cleared": None,
        "failures": (),
    }
    if not selected:
        return result
    target = work / "sample-reuse"
    preparation_root = work / "sample-preparation"
    started = time.monotonic()
    try:
        if target.exists() or target.is_symlink():
            raise ValueError("training_sample_probe_output_exists")
        preparation = MeasureSamplePreparation(
            runtime,
            history,
            preparation_root,
            selected,
            industry_snapshot=industry_snapshot,
            measure_sample_components=measure_sample_components,
        )
        _write_workload_checkpoint(work, "sample_preparation", preparation)
        result["preparation"] = preparation
        failures = TrainingSamplePreparationFailures(initial, preparation, selected)
        if failures:
            result["failures"] = failures
            result["preparation_seconds"] = time.monotonic() - started
            return result
        copy_started = time.monotonic()
        before = _sample_signatures(preparation_root, selected)
        result["source_cache_signatures_before"] = before
        copied = 0
        for profile in selected:
            source = preparation_root / "samples" / profile
            destination = target / "samples" / profile
            if source.is_symlink() or not source.is_dir():
                raise ValueError("training_sample_probe_cache_missing")
            destination.mkdir(parents=True)
            for name in ("samples.sqlite3", "complete.json"):
                path = source / name
                if path.is_symlink() or not path.is_file():
                    raise ValueError("training_sample_probe_cache_missing")
                if transfer == "hardlink":
                    os.link(path, destination / name)
                else:
                    shutil.copy2(path, destination / name)
                copied += path.stat().st_size
            manifest = json.loads((destination / "complete.json").read_text(encoding="utf-8"))
            database = destination / "samples.sqlite3"
            if (not isinstance(manifest, dict) or manifest.get("sha256") != _file_sha256(database)
                    or manifest.get("size_bytes") != database.stat().st_size
                    or manifest.get("modified_ns") != database.stat().st_mtime_ns):
                raise ValueError("training_sample_probe_cache_invalid")
        result["cache_verified"] = True
        result["copy_verification_seconds"] = time.monotonic() - copy_started
        result["preparation_seconds"] = time.monotonic() - started
        result["linked_bytes" if transfer == "hardlink" else "copied_bytes"] = copied
        refit = MeasureTrainingRun(runtime, history, target, selected, industry_snapshot=industry_snapshot, d25_only=True)
        result["run"] = refit
        _write_workload_checkpoint(work, "sample_refit", refit)
        after = _sample_signatures(preparation_root, selected)
        result["source_cache_signatures_after"] = after
        result["source_cache_unchanged"] = before == after
        result["target_cache_cleared"] = all(
            not (target / "samples" / profile).exists() and not (target / "samples" / profile).is_symlink()
            for profile in selected
        )
        result["failures"] = TrainingSampleReuseFailures(initial, result, profiles)
        if transfer == "hardlink" and not result["failures"]:
            _release_prepared_samples(preparation_root, selected)
            result["preparation_cache_released_after_verification"] = True
    except (OSError, ValueError) as exc:
        result["failures"] = (str(exc) if isinstance(exc, ValueError) and str(exc).startswith("training_sample_probe_")
                              else "training_sample_probe_" + type(exc).__name__,)
    return result


def _baseline_execution_runs(
    initial: dict[str, object], repeat: dict[str, object], sample_reuse: dict[str, object],
) -> list[dict[str, object]] | None:
    """Project actual completed runs; older checkouts lack this resource evidence."""
    runs: list[dict[str, object]] = []
    for run in (initial, repeat, sample_reuse.get("preparation"), sample_reuse.get("run")):
        if not isinstance(run, dict) or not isinstance(result := run.get("execution"), dict):
            return None
        fanout = result.get("fanout")
        if not isinstance(fanout, dict) or any(
            key not in result for key in ("profiles", "fitting_cpu_capacity", "native_threads", "profile_threads", "memory_capacity_bytes")
        ) or any(key not in fanout for key in ("batch_rows", "queue_batches")):
            return None
        runs.append({
            "profiles": result["profiles"], "cpu_capacity": result["fitting_cpu_capacity"],
            "native_threads": result["native_threads"], "profile_threads": result["profile_threads"],
            "memory_capacity_bytes": result["memory_capacity_bytes"],
            "batch_rows": fanout["batch_rows"], "queue_batches": fanout["queue_batches"],
        })
    return runs


def _release_prepared_samples(work: Path, profiles: tuple[ScoringProfileId, ...]) -> None:
    root = work / "samples"
    if root.is_symlink() or {path.name for path in root.iterdir()} != set(profiles):
        raise ValueError("training_sample_probe_preparation_cleanup_unowned")
    directories = tuple(root / profile for profile in profiles)
    for directory in directories:
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("training_sample_probe_preparation_cleanup_unowned")
        if {path.name for path in directory.iterdir()} != {"samples.sqlite3", "complete.json"} or any(
            path.is_symlink() or not path.is_file() for path in directory.iterdir()
        ):
            raise ValueError("training_sample_probe_preparation_cleanup_unowned")
    for directory in directories:
        for path in directory.iterdir():
            path.unlink()
        directory.rmdir()
    root.rmdir()


def _sample_signatures(
    work: Path, profiles: tuple[ScoringProfileId, ...]
) -> tuple[tuple[str, str, int, int, str], ...]:
    return tuple(
        (
            profile,
            hashlib.sha256((work / "samples" / profile / "complete.json").read_bytes()).hexdigest(),
            (work / "samples" / profile / "samples.sqlite3").stat().st_size,
            (work / "samples" / profile / "samples.sqlite3").stat().st_mtime_ns,
            _file_sha256(work / "samples" / profile / "samples.sqlite3"),
        )
        for profile in profiles
    )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _select_product(checkout: Path | None) -> Path:
    project = TOOL_ROOT
    expected = (checkout or project).resolve(strict=True)
    if not (expected / "src/trader").is_dir():
        raise ValueError("training_alignment_product_checkout_invalid")
    if checkout is not None:
        sys.path.insert(0, str(expected / "src"))
    import trader

    if trader.__file__ is None or Path(trader.__file__).resolve().parents[2] != expected:
        raise ValueError("training_alignment_product_import_mismatch")
    return expected


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-root", type=Path, required=True)
    parser.add_argument("--work-root", type=Path)
    parser.add_argument("--inputs-only", action="store_true")
    parser.add_argument("--profiles")
    parser.add_argument("--runtime-config", type=Path)
    parser.add_argument("--product-checkout", type=Path)
    parser.add_argument("--published-history-read-only", action="store_true")
    parser.add_argument("--sample-cache-transfer", choices=("copy", "hardlink"), default="copy")
    parser.add_argument("--measure-sample-components", action="store_true")
    parser.add_argument("--scheduling-candidate", choices=("baseline", "fixed", "long_task_first", "borrowing"), default="baseline")
    parser.add_argument("--scheduling-evidence", type=Path)
    parser.add_argument("--execution-candidate", choices=("baseline", "resources", "ram_matrices", "shared_validation", "normalized_tcn", "combined", "selected"), default="baseline")
    parser.add_argument("--execution-components")
    parser.add_argument("--fanout-candidate", choices=("baseline", "batch_double", "queue_double"), default="baseline")
    parser.add_argument("--cpu-candidate", choices=("baseline", "two_plus_one", "three_single"), default="baseline")
    parser.add_argument(
        "--computation-candidate", choices=("baseline", "indexed_anchors", "schema_cache", "combined"), default="baseline"
    )
    parser.add_argument(
        "--benchmark-mode",
        choices=("serial_before", "parallel", "serial_after", "baseline_before", "candidate", "baseline_after"),
    )
    args = parser.parse_args()
    try:
        if args.measure_sample_components and (args.inputs_only or args.benchmark_mode is not None):
            raise ValueError("sample_component_measurement_requires_diagnostic_training_mode")
        components = ParseExecutionComponents(args.execution_components) if args.execution_components is not None else ()
        if (args.execution_candidate == "selected") != bool(components):
            raise ValueError("training_execution_components_require_selected")
        if args.inputs_only and (args.scheduling_candidate != "baseline" or args.scheduling_evidence is not None):
            raise ValueError("training_scheduling_requires_training_mode")
        if args.inputs_only and args.computation_candidate != "baseline":
            raise ValueError("training_computation_requires_training_mode")
        if args.inputs_only and (args.execution_candidate != "baseline" or args.cpu_candidate != "baseline" or args.fanout_candidate != "baseline"):
            raise ValueError("training_execution_requires_training_mode")
        product = _select_product(args.product_checkout)
        if args.work_root is not None:
            RequireIndependentOutput(args.work_root, product)
        from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
        from trader.recommendation.domain.scoring.profile_selection import ParseProfileSelection

        runtime_config = args.runtime_config or product / "config/runtime.json"
        from trader.bootstrap import BuildSqlitePolicy
        from trader.infra.settings import LoadRuntimeSettings

        sqlite_policy = BuildSqlitePolicy(LoadRuntimeSettings(runtime_config))
        profiles = ParseProfileSelection(args.profiles) if args.profiles is not None else SCORING_PROFILE_IDS
        if args.inputs_only:
            report = InspectHistoryInputs(args.history_root, runtime_config, sqlite_policy=sqlite_policy)
        elif args.work_root is not None:
            measurement_options: _MeasurementOptions = {}
            if args.published_history_read_only:
                measurement_options["published_history_read_only"] = True
            if args.sample_cache_transfer != "copy":
                measurement_options["sample_cache_transfer"] = args.sample_cache_transfer
            if args.scheduling_candidate != "baseline":
                measurement_options["scheduling_candidate"] = args.scheduling_candidate
            if args.scheduling_evidence is not None:
                measurement_options["scheduling_evidence"] = args.scheduling_evidence
            if args.computation_candidate != "baseline":
                measurement_options["computation_candidate"] = args.computation_candidate
            if args.execution_candidate != "baseline":
                measurement_options["execution_candidate"] = args.execution_candidate
            if components:
                measurement_options["execution_components"] = components
            if args.fanout_candidate != "baseline":
                measurement_options["fanout_candidate"] = args.fanout_candidate
            if args.cpu_candidate != "baseline":
                measurement_options["cpu_candidate"] = args.cpu_candidate
            if args.measure_sample_components:
                measurement_options["measure_sample_components"] = True
            report = _probe(
                args.history_root, args.work_root, profiles, runtime_config=runtime_config, sqlite_policy=sqlite_policy,
                require_reuse=args.benchmark_mode not in {"baseline_before", "baseline_after"},
                **measurement_options,
            )
            report["benchmark_mode"] = args.benchmark_mode
            report["product_checkout"] = str(product)
        else:
            raise ValueError("training_alignment_requires_output")
    except (OSError, RuntimeError, ValueError) as exc:
        report = {
            "status": "failed",
            "summary": {"failure": type(exc).__name__},
        }
    EmitReport(report)
    return int(report["status"] == "failed")
