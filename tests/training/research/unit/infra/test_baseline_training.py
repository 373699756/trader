"""The C baseline consumes one coherent receipt and never recomputes a fit."""

import json
from datetime import date

import pytest

from tests.helpers.training.research.baseline_training import (
    BaselineModelIdentity,
    BaselineTrainingDocument,
    WriteBaselineTraining,
)
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.outcomes.prediction_target import (
    PredictionTarget,
    PredictionTargets,
    ProfilePredictionTargets,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.infra.research.baseline_training import ReadBaselineTraining


@pytest.fixture
def targets():
    def pair(index):
        return ProfilePredictionTargets(
            PredictionTarget(Strategy.TOMORROW, 500 + index), PredictionTarget(Strategy.D25, 100 + index),
        )

    return PredictionTargets(pair(0), pair(1), pair(2), pair(3))


def test_baseline_reads_one_wall_clock_and_uses_the_assessed_model(tmp_path, targets):
    path = WriteBaselineTraining(tmp_path / "report.json", targets)
    before = path.read_bytes()
    result = ReadBaselineTraining(path, targets)
    assert path.read_bytes() == before and tuple(tmp_path.iterdir()) == (path,)
    assert result.elapsed_seconds == 12.5 and result.history_snapshot_hash == "a" * 64
    assert result.industry_content_hash == "b" * 64 and len(result.models) == 8
    for model in result.models:
        assert model.target == targets.for_profile(model.profile, model.strategy)
        assert model.model_identity == BaselineModelIdentity(model.profile, model.strategy)
        calibration = model.quality.diagnostic_calibration or model.quality.calibration
        assert calibration.method == "fixed_negative" and calibration.raw_slope == -0.25
        assert model.quality.source_cutoff == date(2026, 8, 14) and not model.reused
        assert model.quality.coverage_complete and (model.quality.scored_rows, model.positive_rows) == (200, 40)
        assert (model.quality.brier, model.quality.baseline_brier) == (0.14, 0.16)
        if model.strategy is Strategy.D25:
            assert model.model_identity == model.diagnostic_model_identity and model.labeled_rows == 220
        else:
            assert model.model_identity != model.diagnostic_model_identity and model.labeled_rows is None


def test_zero_coverage_and_reused_models_are_explicit(tmp_path, targets):
    document = BaselineTrainingDocument(targets)
    reports = document["reports"]
    reports[-1]["tomorrow_probability"][0]["reused"] = True
    reports[1]["reused"] = True
    head = reports[1]["heads"][0]
    assessment = head["probability_assessment"]
    dates = tuple(date.fromisoformat(day) for day in assessment["validation_dates"])
    assessment.update(
        scored_dates=[], scored_rows=0, positive_rows=0, brier=None, baseline_brier=None, labeled_row_coverage=0,
        downside_brier=None, neutral_brier=None, log_loss=None,
        unavailable_reason="validation_model_coverage_missing", uncovered_labeled_rows=220,
    )
    head["report_hash"] = ContentHash(D25ProbabilityAssessment(dates, (), 240, 220, 0, 0, 1000, 200, None, None))
    head["validation_rows"] = 0
    path = tmp_path / "report.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    result = ReadBaselineTraining(path, targets)
    assert {(model.profile, model.strategy) for model in result.models if model.reused} == {
        ("v1", Strategy.TOMORROW), ("v2", Strategy.D25),
    }
    missing, = (model for model in result.models if not model.quality.coverage_complete)
    assert missing.labeled_rows == 220 and missing.quality.scored_rows == 0
    assert missing.quality.brier is None and missing.quality.baseline_brier is None


@pytest.mark.parametrize(("location", "value"), (
    ((-1, "elapsed_seconds"), True),
    ((-1, "elapsed_seconds"), float("nan")),
    ((-1, "elapsed_seconds"), -1),
    ((-1, "strategy"), "d25"),
    ((-1, "status"), "failed"),
    ((-1, "results", 0, "exit_code"), False),
    ((-1, "progress_shutdown", 1, "completed"), False),
    ((-1, "shutdown", "timed_out"), True),
    ((-1, "industry", "industry_content_hash"), "c" * 64),
    ((-1, "tomorrow_probability", 0, "ranking_source"), "target_probability"),
    ((-1, "tomorrow_probability", 0, "target"), "next_close_gain_at_least_501_bps"),
    ((-1, "tomorrow_probability", 0, "diagnostic", "calibration_evidence", "slope"), -1),
    ((-1, "tomorrow_probability", 1, "calibration_evidence", "downside", "rows"), 999),
    ((-1, "tomorrow_probability", 3, "diagnostic", "checkpoints"), []),
    ((-1, "tomorrow_probability", 3, "diagnostic", "checkpoints", 2, "brier"), 0.16),
    ((-1, "tomorrow_probability", 1, "history_snapshot_hash"), "c" * 64),
    ((-1, "tomorrow_probability", 1, "assessment_rows"), 199),
    ((-1, "tomorrow_probability", 2, "diagnostic", "model_identity"), BaselineModelIdentity("v3", Strategy.TOMORROW)),
    ((-1, "tomorrow_probability", 2, "diagnostic", "model_identity"), BaselineModelIdentity("v2", Strategy.TOMORROW)),
    ((-1, "tomorrow_probability", 2, "trained_at"), "2026-08-14T18:00:00"),
    ((-1, "tomorrow_probability", 2, "trained_at"), "2026-08-14x18:00:00+08:00"),
    ((-1, "tomorrow_probability", 3, "profile"), "v1"),
    ((-1, "tomorrow_probability", 3, "diagnostic", "assessment_dates"), []),
    ((-1, "tomorrow_probability", 3, "diagnostic", "assessment_dates", 0), "2026-07-16"),
    ((0, "heads", 0, "model_hash"), "d" * 64),
    ((0, "heads", 0, "label_cutoff"), "2026-08-08"),
    ((1, "profile"), "v3"),
    ((1, "training_input_hash"), "a" * 64),
    ((1, "heads", 0, "report_hash"), "d" * 64),
    ((2, "heads", 0, "ranking_source"), "d25_target_probability_percentile"),
    ((2, "heads", 0, "probability_assessment", "positive_rows"), 201),
    ((2, "heads", 0, "probability_assessment", "brier"), 0.13),
    ((3, "d25_target", "threshold_bps"), 100),
    ((3, "heads", 0, "probability_calibration", "rows"), True),
    ((3, "heads", 0, "probability_assessment", "labeled_row_coverage"), 1),
    ((3, "heads", 0, "probability_assessment", "checkpoints", 2, "epoch"), 12),
    ((3, "heads", 0, "source_cutoff"), "2026-08-13"),
))
def test_reject_incomplete_or_mixed_training_evidence(tmp_path, targets, location, value):
    document = BaselineTrainingDocument(targets)
    row = document["reports"]
    for key in location[:-1]:
        row = row[key]
    row[location[-1]] = value
    path = tmp_path / "report.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError):
        ReadBaselineTraining(path, targets)


@pytest.mark.parametrize("profiles", (("v1", "v2"), ("v1", "v2", "v5"), ("v1", "v3", "v3")))
def test_joint_training_requires_a_complete_profile_set(tmp_path, targets, profiles):
    path = tmp_path / "report.json"
    path.write_text(json.dumps(BaselineTrainingDocument(targets, profiles)), encoding="utf-8")
    with pytest.raises(ValueError, match="baseline_training_profiles_invalid"):
        ReadBaselineTraining(path, targets)


@pytest.mark.parametrize("section", ("profiles", "results", "progress_shutdown", "tomorrow_probability", "d25"))
def test_joint_training_rejects_a_profile_missing_from_one_section(tmp_path, targets, section):
    document = BaselineTrainingDocument(targets)
    reports = document["reports"]
    if section == "d25":
        reports.pop(-2)
    else:
        reports[-1][section].pop()
    path = tmp_path / "report.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError, match="baseline_training_profiles_invalid"):
        ReadBaselineTraining(path, targets)


def test_file_must_be_one_existing_diagnostics_document(tmp_path, targets):
    path = tmp_path / "report.json"
    with pytest.raises(OSError):
        ReadBaselineTraining(path, targets)
    for malformed in ('{"reports": [], "reports": []}', '{"reports": [', '{} {}', '{"reports": [{}]}'):
        path.write_text(malformed, encoding="utf-8")
        with pytest.raises(ValueError):
            ReadBaselineTraining(path, targets)
