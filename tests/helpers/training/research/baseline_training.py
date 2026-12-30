"""Synthetic joint training receipts for baseline integration tests."""

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.training.application.learned_rank_training import V1TrainingResult
from trader.training.application.profile_training import HeadTrainingResult, TrainingRunResult
from trader.training.domain.d25_assessment import D25Checkpoint, D25ProbabilityAssessment, D25ProbabilityReceipt
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import BuildProductionDiagnosticDatePlan, V2EvaluationWindow
from trader.training.domain.tomorrow_probability import (
    TomorrowDiagnosticAssessment,
    TomorrowEpochAssessment,
    TomorrowProbabilityProfileResult,
    TomorrowProbabilityTrainingResult,
)
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import LearnedRankDateSplit
from trader.training.entrypoints.profile_training import ProjectLearnedRankTrainingResult, ProjectProfileTrainingResult
from trader.training.entrypoints.selected_training import _project_tomorrow
from trader.training.infra.tomorrow.settings import TomorrowAlgorithm

_TRAINED = datetime(2026, 8, 14, 18, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAYS = tuple(day for i in range(600, -1, -1) if (day := _TRAINED.date() - timedelta(days=i)).weekday() < 5)
_LOSS = ProbabilityCalibration("fitted", 1., 0., 1., 160, 80, 0.5, False)
_DIAGNOSTIC = ProbabilityCalibration("fixed_negative", -0.25, -0.1, 1.0, 200, 40, 0.2, False, _LOSS)


def BaselineModelIdentity(profile: ScoringProfileId, strategy: Strategy) -> str:
    return ContentHash(("synthetic_baseline", profile, strategy.value))


def _tomorrow(profile: ScoringProfileId, target: PredictionTarget) -> dict[str, object]:
    days = _DAYS[:-1]
    early = profile == "v3"
    diagnostic = TomorrowDiagnosticAssessment(
        ContentHash(("synthetic_diagnostic", profile)), days[-136:-75], days[-70:-50] if early else (),
        days[-45:-25], days[-20:], 200, 40, 0.14, None if profile == "v1" else 30,
        None if profile == "v1" else 120, None if profile == "v1" else 0, _DIAGNOSTIC, 0.16,
        0.23, 0.21, 0.95,
        tuple(TomorrowEpochAssessment(e, 0.23, 0.21, 0.14, 0.95, 30, 120, 0, 0.01)
              for e in (6, 12, 18)) if profile == "v5" else (),
    )
    result = TomorrowProbabilityTrainingResult(
        "a" * 64, BaselineModelIdentity(profile, Strategy.TOMORROW), TomorrowAlgorithm(profile),
        diagnostic=diagnostic, fitting_dates=days[-111:-50], early_stopping_dates=days[-45:-25] if early else (),
        calibration_dates=days[-20:],
        calibration_evidence=ProbabilityCalibration("fitted", 0.8, 0.0, 0.8, 200, 40, 0.2, False, _LOSS),
        source_cutoff=_TRAINED.date(), trained_at=_TRAINED,
    )
    return _project_tomorrow(TomorrowProbabilityProfileResult(target, profile, result))


def _d25(profile: ScoringProfileId, target: PredictionTarget) -> dict[str, object]:
    split = BuildProductionDiagnosticDatePlan(
        _DAYS, source_cutoff=_TRAINED.date(), fit_sessions=61, early_stopping_sessions=20 if profile == "v3" else 0,
        history_sessions={"v1": 251, "v2": 36, "v3": 61, "v5": 61}[profile], history_excludes_signal=True,
        v2_window=V2EvaluationWindow(5, 18, 5, 18) if profile == "v2" else None,
    )
    validation = split.validation_dates
    evidence = D25ProbabilityAssessment(
        validation, validation, 240, 220, 200, 40, 1000, 200, 0.14, 0.16, 0.23, 0.21, 0.95,
        tuple(D25Checkpoint(e, 0.23, 0.21, 0.14, 0.95, 30, 120) for e in (6, 12, 18)) if profile == "v5" else (),
    )
    receipt = D25ProbabilityReceipt(BaselineModelIdentity(profile, Strategy.D25), evidence, _DIAGNOSTIC, _TRAINED)
    input_hash = BuildTrainingInputHash("a" * 64, "b" * 64)
    run_id = ContentHash(("synthetic_run", profile))
    if profile == "v1":
        partition = LearnedRankDateSplit(
            split.fitting_dates, split.calibration_dates, validation, validation[-1], validation[-2], 5, 5,
        )
        result = ProjectLearnedRankTrainingResult(V1TrainingResult(
            "engineering_ready", run_id, input_hash, 4096, (partition,), probability=receipt, source_cutoff=_TRAINED.date(),
        ))
    else:
        head = HeadTrainingResult(
            Strategy.D25, "engineering_ready", "complete_manifest", run_id, input_hash, 12, 12, ContentHash(evidence),
            receipt.probability_hash, 1, 1000, 200, (), label_cutoff=validation[-1], source_cutoff=_TRAINED.date(),
            diagnostic_plan=split, probability=receipt,
        )
        result = ProjectProfileTrainingResult(profile, TrainingRunResult(run_id, input_hash, 4096, (head,)))
    return {
        **result, "d25_target": {"identity": target.identity, "threshold_bps": target.threshold_bps},
        "delivery_issues": [], "stage_seconds": {"event_model_fit": 5.0},
    }


def BaselineTrainingDocument(
    targets: PredictionTargets, profiles: tuple[ScoringProfileId, ...] = SCORING_PROFILE_IDS,
) -> dict[str, object]:
    reports = [_d25(profile, targets.for_profile(profile, Strategy.D25)) for profile in profiles]
    clean = {"completed": True, "timed_out": False, "cancelled_count": 0}
    reports.append({
        "profiles": list(profiles), "strategy": None, "status": "completed", "training_status": "completed",
        "not_started": [], "elapsed_seconds": 12.5,
        "industry": {"policy": "latest_snapshot", "industry_content_hash": "b" * 64},
        "shutdown": {"name": "training_executor", **clean, "failure": None, "watchdog_failure": None},
        "progress_shutdown": [{"name": "progress_heartbeat", "profile": profile, **clean} for profile in profiles],
        "results": [
            {"profile": profile, "exit_code": 0, "post_commit_issues": [], "delivery_issues": []} for profile in profiles
        ],
        "tomorrow_probability": [_tomorrow(profile, targets.for_profile(profile, Strategy.TOMORROW)) for profile in profiles],
    })
    return {"reports": reports}


def WriteBaselineTraining(path: Path, targets: PredictionTargets) -> Path:
    path.write_text(json.dumps(BaselineTrainingDocument(targets)), encoding="utf-8")
    return path
