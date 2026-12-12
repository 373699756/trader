"""Measure fit and controlled sample preparation after the product checkout is selected."""

from __future__ import annotations

import io
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, redirect_stdout
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, NoReturn

from scripts.core.reporting import ReadJsonReports
from scripts.training.models.model_fingerprints import BuildModelFingerprints, LoadModelEvidence
from scripts.training.resources.training_process_measurement import TrainingProcessMeasurement

if TYPE_CHECKING:
    from trader.download.domain.current_industry import CurrentIndustrySnapshot
    from trader.infra.settings import RuntimeSettings
    from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
    from trader.training.infra.sample_index import SQLiteTrainingSampleIndex


def MeasureTrainingRun(
    runtime: RuntimeSettings, history: Path, work: Path, profiles: tuple[ScoringProfileId, ...],
    *, industry_snapshot: CurrentIndustrySnapshot, d25_only: bool = False,
) -> dict[str, object]:
    from scripts.training.jobs.training_performance import TrainingArtifactEvidence, TrainingSuccessfulReceipt
    from trader.bootstrap import ExecuteSelectedTraining
    from trader.recommendation.domain.publication.models import Strategy
    from trader.training.entrypoints.report_output import TrainingReportOutput

    captured = io.StringIO()
    started = time.monotonic()
    with TrainingProcessMeasurement(disk_root=work) as measurement, redirect_stdout(captured):
        code = ExecuteSelectedTraining(
            runtime, profiles, history_root=history, training_root=work, industry_snapshot=industry_snapshot,
            report_output=TrainingReportOutput(json_output=True), strategy=Strategy.D25 if d25_only else None,
        )
    seconds = time.monotonic() - started
    reports = ReadJsonReports(captured.getvalue())
    results = [item for item in reports if "profile" in item]
    execution = next((item for item in reports if "profiles" in item and "training_status" in item), None)
    result: dict[str, object] = {
        "complete": False,
        "exit_code": code,
        "profiles": results,
        "execution": execution,
        "artifacts": [],
        "reloaded_heads": 0,
        "seconds": seconds,
        "resources": measurement.result,
        "numeric_fingerprints": (),
    }
    if code != 0 or not TrainingSuccessfulReceipt(results, execution, profiles):
        return result
    model_evidence, event_values = LoadModelEvidence(runtime, work, profiles, d25_only=d25_only)
    result["artifacts"] = model_evidence
    result["reloaded_heads"] = len(model_evidence)
    if TrainingArtifactEvidence(result, profiles, d25_only=d25_only) is not None:
        result["complete"] = True
        result["numeric_fingerprints"] = BuildModelFingerprints(
            work, profiles, event_values, d25_only=d25_only,
        )
    return result


def MeasureSamplePreparation(
    runtime: RuntimeSettings,
    history: Path,
    work: Path,
    profiles: tuple[ScoringProfileId, ...],
    *,
    industry_snapshot: CurrentIndustrySnapshot,
    measure_sample_components: bool = False,
) -> dict[str, object]:
    """Exercise the normal failed-fit cache retention path in an isolated preparation run."""
    from scripts.training.jobs.training_performance import SAMPLE_PREPARATION_CONTROLLED_CAUSE
    from trader.bootstrap import ExecuteSelectedTraining
    from trader.recommendation.domain.publication.models import Strategy
    from trader.training.entrypoints.report_output import TrainingReportOutput
    from trader.training.infra import engine

    if work.exists() or work.is_symlink():
        raise ValueError("training_sample_probe_preparation_exists")
    work.mkdir(parents=True)
    expected = {(work / "samples" / profile).resolve(): profile for profile in profiles}
    calls = dict.fromkeys(profiles, 0)
    unexpected_workspaces = 0
    lock = Lock()
    original_fit = engine.FitIndustryModels

    def stop_before_fit(samples: SQLiteTrainingSampleIndex, *_args: object, **_kwargs: object) -> NoReturn:
        nonlocal unexpected_workspaces
        with lock:
            profile = expected.get(samples.workspace.resolve())
            if profile is None:
                unexpected_workspaces += 1
            else:
                calls[profile] += 1
        raise ValueError(SAMPLE_PREPARATION_CONTROLLED_CAUSE)

    captured = io.StringIO()
    started = time.monotonic()
    timing_scope: AbstractContextManager[Callable[[], dict[str, object]] | None] = nullcontext(None)
    if measure_sample_components:
        from scripts.training.samples.sample_component_timing import MeasureSampleComponents

        timing_scope = MeasureSampleComponents()
    try:
        engine.FitIndustryModels = stop_before_fit
        with (
            timing_scope as project_timing,
            TrainingProcessMeasurement(disk_root=work) as measurement,
            redirect_stdout(captured),
        ):
            code = ExecuteSelectedTraining(
                runtime, profiles, history_root=history, training_root=work, industry_snapshot=industry_snapshot,
                report_output=TrainingReportOutput(json_output=True), strategy=Strategy.D25,
            )
    finally:
        engine.FitIndustryModels = original_fit
    reports = ReadJsonReports(captured.getvalue())
    report: dict[str, object] = {
        "method": "controlled_failure_before_fit",
        "fault_injected": True,
        "scope": "isolated_sample_preparation_only; not_a_training_workload_result",
        "fitter_restored": engine.FitIndustryModels is original_fit,
        "fit_entry_counts": calls,
        "unexpected_workspaces": unexpected_workspaces,
        "model_files_created": sum(1 for profile in profiles for _ in (work / profile).glob("*/*.json")),
        "exit_code": code,
        "seconds": time.monotonic() - started,
        "resources": measurement.result,
        "profiles": [item for item in reports if "profile" in item],
        "execution": next((item for item in reports if "profiles" in item and "training_status" in item), None),
        "cache_conditions": "preparation_scans_history_and_warms_operating_system_cache",
    }
    if project_timing is not None:
        report["sample_components"] = project_timing()
    return report


def PeakProcessRssBytes() -> int | None:
    try:
        import resource

        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value if sys.platform == "darwin" else value * 1024)
    except ImportError:
        return None
