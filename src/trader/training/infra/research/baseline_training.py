"""Read one completed joint train --diagnostics file without opening live models."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import cast

from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import ContentHash
from trader.infra.serialization.fields import IsFiniteNumber, IsInteger, IsNonEmptyText, IsSha256Text, IsTextSequence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    WEIGHTED_EVIDENCE_SCORE_SCALE,
    D25ScoreScale,
    ParseScoringProfile,
    RankingSource,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.evaluation.baseline_training import BaselineModel, BaselineProfiles, BaselineTraining
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment
from trader.training.domain.training_input_identity import TRAINING_INDUSTRY_POLICY, BuildTrainingInputHash
from trader.training.infra.d25.probability_model import DecodeD25Checkpoints
from trader.training.infra.probability_calibration import DecodeProbabilityCalibration
from trader.training.infra.tomorrow.dates import PRODUCTION_CALIBRATION_DAYS, TomorrowEarlyStoppingDays
from trader.training.infra.tomorrow.probability_model import DecodeTomorrowCheckpoints
from trader.training.infra.tomorrow.settings import TomorrowAlgorithm

_Row = dict[str, object]


def ReadBaselineTraining(path: Path, targets: PredictionTargets) -> BaselineTraining:
    try:
        raw = ReadRegularFile(path, maximum_bytes=32 * 1024**2)
        document = _object(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_number))
        reports = document["reports"]
        if set(document) != {"reports"} or not isinstance(reports, list) or not reports:
            raise ValueError("baseline_training_reports_invalid")
        summary = _object(reports[-1])
        labels = summary["profiles"]
        if not IsTextSequence(labels):
            raise ValueError("baseline_training_profiles_invalid")
        profiles = BaselineProfiles(labels)
        d25 = _profiles(reports[:-1], profiles)
        _require_completed(summary, d25)
        tomorrow = _profiles(summary["tomorrow_probability"], profiles)
        snapshot = _text(tomorrow["v1"]["history_snapshot_hash"])
        industry = _object(summary["industry"])
        if industry["policy"] != TRAINING_INDUSTRY_POLICY:
            raise ValueError("baseline_training_industry_policy_invalid")
        industry_hash = _text(industry["industry_content_hash"])
        input_hash = BuildTrainingInputHash(snapshot, industry_hash)
        models = tuple(
            _tomorrow(profile, tomorrow[profile], targets.for_profile(profile, Strategy.TOMORROW), snapshot)
            for profile in profiles
        ) + tuple(
            _d25(profile, d25[profile], targets.for_profile(profile, Strategy.D25), input_hash)
            for profile in profiles
        )
        return BaselineTraining(_number(summary["elapsed_seconds"]), snapshot, industry_hash, models)
    except (KeyError, OverflowError, RecursionError) as exc:
        raise ValueError("baseline_training_report_invalid") from exc


def _require_completed(summary: _Row, reports: dict[ScoringProfileId, _Row]) -> None:
    profiles = tuple(reports)
    shutdown = _object(summary["shutdown"])
    if (
        summary["strategy"] is not None or summary["status"] != "completed" or summary["training_status"] != "completed"
        or summary["not_started"] != []
        or "shutdown_diagnostic" in summary or shutdown["failure"] is not None or shutdown["watchdog_failure"] is not None
    ):
        raise ValueError("baseline_training_incomplete")
    _require_shutdown(shutdown, "training_executor")
    results = _profiles(summary["results"], profiles)
    progress = _profiles(summary["progress_shutdown"], profiles)
    for profile, report in reports.items():
        _require_shutdown(progress[profile], "progress_heartbeat")
        result = results[profile]
        if (
            _integer(result["exit_code"]) != 0 or report["status"] != "engineering_ready"
            or "maintenance_failure" in report or not IsSha256Text(report["run_id"])
            or any(row[field] != [] for row in (report, result) for field in ("post_commit_issues", "delivery_issues"))
        ):
            raise ValueError("baseline_training_profile_failed")


def _require_shutdown(row: _Row, name: str) -> None:
    if (
        row["name"] != name or row["completed"] is not True or row["timed_out"] is not False
        or _integer(row["cancelled_count"]) != 0
    ):
        raise ValueError("baseline_training_shutdown_incomplete")


def _tomorrow(profile: ScoringProfileId, row: _Row, target: PredictionTarget, snapshot: str) -> BaselineModel:
    local = TomorrowScoreScale(profile) == WEIGHTED_EVIDENCE_SCORE_SCALE
    diagnostic = _object(row["diagnostic"])
    proxy = _object(diagnostic["daily_close_proxy"])
    if (
        row["ready"] is not True or row["failure"] is not None or row["history_snapshot_hash"] != snapshot
        or row["algorithm"] != TomorrowAlgorithm(profile) or row["target"] != target.identity
        or _integer(row["threshold_bps"]) != target.threshold_bps
        or row["ranking_source"] != RankingSource(TomorrowScoreScale(profile))
        or diagnostic["seat_assessment_unavailable_reason"] != ("local_score_unavailable" if local else None)
        or any((proxy[key] is None) != local for key in ("hits", "seats", "unsettled"))
    ):
        raise ValueError("baseline_training_tomorrow_contract_invalid")
    evidence = TomorrowDiagnosticAssessment(
        _text(diagnostic["model_identity"]), _dates(diagnostic["fitting_dates"]),
        _dates(diagnostic["early_stopping_dates"]), _dates(diagnostic["calibration_dates"]),
        _dates(diagnostic["assessment_dates"]), _integer(diagnostic["rows"]), _integer(diagnostic["positive_rows"]),
        _number(diagnostic["brier"]), None if local else _integer(proxy["hits"]),
        None if local else _integer(proxy["seats"]), None if local else _integer(proxy["unsettled"]),
        DecodeProbabilityCalibration(diagnostic["calibration_evidence"]), _number(diagnostic["baseline_brier"]),
        _number(diagnostic["downside_brier"]), _number(diagnostic["neutral_brier"]), _number(diagnostic["log_loss"]),
        DecodeTomorrowCheckpoints(diagnostic["checkpoints"]),
    )
    # Production and validation fit separate models and therefore have separate calibrators.
    production = DecodeProbabilityCalibration(row["calibration_evidence"])
    fitting, early, calibration = (_dates(row[name]) for name in ("fitting_dates", "early_stopping_dates", "calibration_dates"))
    dates = fitting + early + calibration
    overlap = min(PRODUCTION_CALIBRATION_DAYS, len(evidence.assessment_dates))
    if (
        production.downside is None or bool(evidence.checkpoints) != (profile == "v5")
        or len(fitting) != len(evidence.fitting_dates) or dates != tuple(sorted(set(dates)))
        or len(early) != TomorrowEarlyStoppingDays(profile) or len(early) != len(evidence.early_stopping_dates)
        or len(calibration) != PRODUCTION_CALIBRATION_DAYS or calibration[-overlap:] != evidence.assessment_dates[-overlap:]
        or _integer(row["assessment_rows"]) != evidence.rows or _integer(row["assessment_positive_rows"]) != evidence.positive_rows
        or _number(row["assessment_brier"]) != evidence.brier or row["assessment_daily_close_proxy"] != proxy
    ):
        raise ValueError("baseline_training_tomorrow_diagnostic_invalid")
    # Tomorrow requires labeled samples on each assessment date but reports no population denominator.
    quality = ModelQuality(
        _timestamp(row["trained_at"]), _date(row["source_cutoff"]), calibration[-1], production,
        evidence.assessment_dates[0], evidence.assessment_dates[-1], evidence.rows, evidence.brier,
        evidence.baseline_brier, True, evidence.calibration_evidence, evidence.hits, evidence.seats, evidence.unsettled,
    )
    return BaselineModel(
        profile, Strategy.TOMORROW, target, _text(row["model_identity"]), _boolean(row["reused"]), quality,
        evidence.assessment_dates, evidence.positive_rows, None, evidence.model_identity,
    )


def _d25(profile: ScoringProfileId, row: _Row, target: PredictionTarget, input_hash: str) -> BaselineModel:
    ranking = RankingSource(D25ScoreScale(profile))
    event = _object(row["d25_target"])
    heads = row["heads"]
    if (
        not isinstance(heads, list) or len(heads) != 1 or row["training_input_hash"] != input_hash
        or event["identity"] != target.identity or _integer(event["threshold_bps"]) != target.threshold_bps
    ):
        raise ValueError("baseline_training_d25_input_invalid")
    head = _object(heads[0])
    model_count = _integer(head["model_count"])
    identity = _text(head["model_hash"])
    if (
        head["strategy"] != "d25" or head["status"] != "engineering_ready" or head["ranking_source"] != ranking
        or head["probability_model_hash"] != identity or model_count < 1 or profile in ("v1", "v3") and model_count != 1
        or (row if profile == "v1" else head)["failure_reasons"] != []
        or profile != "v1" and head["probability_calibration_failed"] is not False
    ):
        raise ValueError("baseline_training_d25_model_invalid")
    assessment = _assessment(_object(head["probability_assessment"]))
    calibration = DecodeProbabilityCalibration(head["probability_calibration"])
    if (
        calibration.downside is None or bool(assessment.checkpoints) != (profile == "v5" and assessment.scored_rows > 0)
        or ContentHash(assessment) != head["report_hash"] or _integer(head["training_rows"]) != assessment.training_rows
        or _integer(head["validation_rows"]) != assessment.scored_rows or _integer(head["diagnostic_maturity_sessions"]) != 5
        or _date(head["label_cutoff"]) != assessment.validation_dates[-1]
        or _date(head["diagnostic_validation_end"]) != assessment.validation_dates[-1]
        or _date(head["diagnostic_validation_start"]) != assessment.validation_dates[0]
        or not (_date(head["diagnostic_fit_start"]) <= _date(head["diagnostic_fit_end"]) < _date(head["calibration_start"])
                <= _date(head["calibration_end"]) < assessment.validation_dates[0])
    ):
        raise ValueError("baseline_training_d25_assessment_mismatch")
    quality = ModelQuality(
        _timestamp(head["probability_trained_at"]), _date(head["source_cutoff"]), assessment.validation_dates[-1],
        calibration, assessment.validation_dates[0],
        assessment.validation_dates[-1], assessment.scored_rows, assessment.brier, assessment.baseline_brier,
        assessment.unavailable_reason is None,
    )
    return BaselineModel(
        profile, Strategy.D25, target, identity, _boolean(row["reused"]), quality, assessment.validation_dates,
        assessment.positive_rows, assessment.labeled_rows, identity,
    )


def _assessment(row: _Row) -> D25ProbabilityAssessment:
    evidence = D25ProbabilityAssessment(
        _dates(row["validation_dates"]), _dates(row["scored_dates"]), _integer(row["sample_rows"]),
        _integer(row["labeled_rows"]), _integer(row["scored_rows"]), _integer(row["positive_rows"]),
        _integer(row["training_rows"]), _integer(row["training_positive_rows"]),
        _optional_number(row["brier"]), _optional_number(row["baseline_brier"]),
        _optional_number(row["downside_brier"]), _optional_number(row["neutral_brier"]), _optional_number(row["log_loss"]),
        DecodeD25Checkpoints(row["checkpoints"]),
    )
    coverage = evidence.scored_rows / evidence.labeled_rows if evidence.labeled_rows else None
    prevalence = evidence.training_positive_rows / evidence.training_rows
    if (
        row["scope"] != "daily_close_event_validation" or row["unavailable_reason"] != evidence.unavailable_reason
        or _integer(row["pending_labels"]) != evidence.sample_rows - evidence.labeled_rows
        or _integer(row["uncovered_labeled_rows"]) != evidence.labeled_rows - evidence.scored_rows
        or _optional_number(row["labeled_row_coverage"]) != coverage or _number(row["training_prevalence"]) != prevalence
    ):
        raise ValueError("baseline_training_d25_coverage_invalid")
    return evidence


def _profiles(values: object, expected: tuple[ScoringProfileId, ...]) -> dict[ScoringProfileId, _Row]:
    if not isinstance(values, list) or len(values) != len(expected):
        raise ValueError("baseline_training_profiles_invalid")
    rows = tuple(_object(item) for item in values)
    result = {ParseScoringProfile(_text(row["profile"])): row for row in rows}
    if len(result) != len(rows):
        raise ValueError("baseline_training_profiles_duplicate")
    if set(result) != set(expected):
        raise ValueError("baseline_training_profiles_invalid")
    return result


def _object(value: object) -> _Row:
    if not isinstance(value, dict):
        raise ValueError("baseline_training_object_invalid")
    return cast(_Row, value)


def _unique_fields(items: list[tuple[str, object]]) -> _Row:
    row = dict(items)
    if len(row) != len(items):
        raise ValueError("baseline_training_duplicate_field")
    return row


def _invalid_number(_value: str) -> None:
    raise ValueError("baseline_training_nonfinite_number")


def _text(value: object) -> str:
    if not IsNonEmptyText(value):
        raise ValueError("baseline_training_text_invalid")
    return value


def _date(value: object) -> date:
    day = date.fromisoformat(_text(value))
    if day.isoformat() != value:
        raise ValueError("baseline_training_date_invalid")
    return day


def _dates(value: object) -> tuple[date, ...]:
    if not isinstance(value, list):
        raise ValueError("baseline_training_dates_invalid")
    return tuple(_date(day) for day in value)


def _timestamp(value: object) -> datetime:
    moment = datetime.fromisoformat(_text(value))
    if moment.isoformat() != value:
        raise ValueError("baseline_training_timestamp_invalid")
    return moment


def _integer(value: object) -> int:
    if not IsInteger(value):
        raise ValueError("baseline_training_integer_invalid")
    return value


def _boolean(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("baseline_training_boolean_invalid")
    return value


def _number(value: object) -> float:
    if not IsFiniteNumber(value):
        raise ValueError("baseline_training_number_invalid")
    return float(value)


def _optional_number(value: object) -> float | None:
    return None if value is None else _number(value)
