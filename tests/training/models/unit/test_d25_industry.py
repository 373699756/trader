"""Exercise the industry tool's sample, prediction and reporting boundaries."""

import json
import sys
from datetime import date
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import numpy as np
import pytest

from scripts.core.cli import ParseArguments
from scripts.core.contracts import DiagnosticResult
from scripts.core.projections import BuildReport
from scripts.training.models import d25_industry as study
from scripts.training.models.d25_industry_metrics import IndustryScores
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from tests.helpers.training.synthetic_history import BuildHistoryPoint, BuildTrainingHistory
from trader.recommendation.application.ports.loaded_profile import ModelInput, ModelPrediction
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.labels import D25HitLabel
from trader.training.infra.d25.probability_model import D25ProbabilityModelInvalidError


@pytest.mark.parametrize("profile", ("v2", "v5"))
def test_industry_rebuild_checks_original_dates_and_probability_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, profile: Literal["v2", "v5"],
) -> None:
    history = BuildTrainingHistory(tmp_path / "history")
    calendar = history.snapshot.calendar.open_dates
    contract = StandardD25Profile(profile)
    plan = BuildProfileDiagnosticPlan(
        calendar, source_cutoff=calendar[-1], fit_sessions=120,
        history_sessions=contract.history_sessions, algorithm=contract.algorithm,
    )
    model = Mock()
    model.features = contract.heads[0].feature_manifest.names
    model.industry_models = (("capco:J66货币金融服务", Mock()),)
    model.calibration_dates = plan.calibration_dates
    model.fitting_dates = plan.fitting_dates
    model.binding.training_calendar = calendar
    model.binding.input_hash = history.snapshot.training_input_hash
    model.assessment.validation_dates = model.assessment.scored_dates = plan.validation_dates
    model.assessment.sample_rows = model.assessment.labeled_rows = model.assessment.scored_rows = 120
    model.assessment.unavailable_reason = None
    model.assessment.brier = 0.25
    model.calibration.rows = 120
    model.calibration.mean_probability = 0.5
    target = PredictionTarget(Strategy.D25, 100)
    for dates, record in ((plan.calibration_dates, model.calibration), (plan.validation_dates, model.assessment)):
        hits = 0
        for day in dates:
            start = calendar.index(day)
            for stock in range(6):
                prices = [BuildHistoryPoint(calendar[i], i, stock).qfq_close_price for i in range(start, start + 6)]
                hits += int(D25HitLabel(target, prices[0], prices[2:]) == 1)
        record.positive_rows = hits

    calls = 0

    def predict(inputs: tuple[ModelInput, ...]) -> tuple[ModelPrediction, ...]:
        nonlocal calls
        assert len(inputs) == 6
        assert all(len(item.alpha_features) == (5 if profile == "v5" else 9) for item in inputs)
        for item in inputs:
            if profile == "v5":
                day = (plan.calibration_dates + plan.validation_dates)[calls]
                assert item.sequence is not None and item.sequence.dates[-1] == calendar[calendar.index(day) - 1]
            else:
                assert item.sequence is None
        calls += 1
        return tuple(ModelPrediction(item.code, 0.5) for item in inputs)

    head = Mock()
    head.predictor.predict = predict
    loaded = Mock(heads={Strategy.D25: head}, publications=(Mock(),))
    monkeypatch.setattr(study, "LoadD25ScoringProfile", Mock(return_value=loaded))
    monkeypatch.setattr(study, "ReadD25ProbabilityModel", Mock(return_value=model))
    monkeypatch.setattr(study.SQLiteHistoryTrainingInputSnapshot, "open", Mock(return_value=history))
    report = study._replay(RuntimeSettingsFixture(), profile, tmp_path / "samples.sqlite3")
    assert calls == 40 and report["validation_scored_settled"] == 120
    assert report["production_authority"] is report["terminal_holdout_opened"] is False
    model.binding.input_hash = "0" * 64
    with pytest.raises(ValueError, match="industry_replay_input_mismatch"):
        study._replay(RuntimeSettingsFixture(), profile, tmp_path / "unused.sqlite3")
    assert not (tmp_path / "unused.sqlite3").exists()


def test_replay_rejects_missing_settled_day_even_with_matching_aggregate_metrics() -> None:
    days = (date(2025, 1, 2), date(2025, 1, 3))
    rows = IndustryScores(
        days, ("000001", "000001"), ("A", "A"), ("main", "main"),
        np.full(2, 0.5), np.array([1, -1], dtype=np.int8),
    )
    calibration = IndustryScores(
        (date(2024, 12, 5),) * 2, ("000001", "000002"), ("A", "A"), ("main", "main"),
        np.full(2, 0.5), np.array([1, 0], dtype=np.int8),
    )
    model = Mock()
    model.calibration_dates = calibration.dates[:1]
    model.calibration.rows = 2
    model.calibration.positive_rows = 1
    model.calibration.mean_probability = 0.5
    model.assessment.scored_dates = days
    model.assessment.unavailable_reason = None
    model.assessment.scored_rows = model.assessment.positive_rows = 1
    model.assessment.brier = 0.25
    with pytest.raises(ValueError, match="industry_replay_assessment_mismatch"):
        study._verify(model, calibration, rows)


def test_industry_worker_preserves_the_rejection_without_internal_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    action = ["training", "models", "d25-industry"]
    args = ["--config", str(tmp_path / "runtime.json"), "--profile", "v5"]
    definition, parsed = ParseArguments([*action, "--", *args])
    assert definition.worker == study.__name__ and parsed.command_timeout_seconds == 5460
    monkeypatch.setattr(sys, "argv", ["worker", *parsed.native_arguments])
    monkeypatch.setattr(study, "LoadRuntimeSettings", Mock(return_value=RuntimeSettingsFixture()))
    monkeypatch.setattr(study, "RequireHistoryRepackIdle", Mock())
    monkeypatch.setattr(study, "_replay", Mock(side_effect=D25ProbabilityModelInvalidError("private")))
    assert study.Main() == 1
    output = capsys.readouterr().out
    assert "private" not in output
    result = DiagnosticResult(definition.identity, 1, 1.0, json.loads(output), None)
    checks = BuildReport(result.name, (result,))["checks"]
    assert isinstance(checks, list) and checks[0]["status"] == "failed"
    assert checks[0]["summary"] == {"profile": "v5", "reason": "D25ProbabilityModelInvalidError"}
