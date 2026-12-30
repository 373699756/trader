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
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.synthetic_history import BuildHistoryPoint, BuildTrainingHistory
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from tests.helpers.recommendation.scoring.class_probabilities import PredictionFixture
from trader.recommendation.application.ports.loaded_profile import ModelInput, ModelPrediction
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.infra.d25 import probability_model
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.labels import D25ReturnClass
from trader.training.infra.d25.probability_model import D25ProbabilityModelInvalidError
from trader.training.infra.sample_cache import TrainingSampleCache
from trader.training.infra.training_settings import LoadD25TrainingSettings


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
        v2_window=LoadD25TrainingSettings(RuntimeSettingsFixture().project_root, profile).v2_window,
    )
    model = Mock()
    model.features = contract.heads[0].feature_manifest.names
    model.industry_models = (("capco:J66货币金融服务", Mock()),)
    model.calibration_dates = plan.calibration_dates
    model.fitting_dates = plan.fitting_dates
    model.binding.training_calendar = calendar
    model.binding.input_hash = history.snapshot.training_input_hash
    model.assessment.validation_dates = model.assessment.scored_dates = plan.validation_dates
    model.assessment.sample_rows = model.assessment.labeled_rows = model.assessment.scored_rows = 6 * len(plan.validation_dates)
    model.assessment.unavailable_reason = None
    model.assessment.brier = 0.25
    model.calibration.rows = 6 * len(plan.calibration_dates)
    model.calibration.mean_probability = 0.5
    target = PredictionTarget(Strategy.D25, 100)
    for dates, record in ((plan.calibration_dates, model.calibration), (plan.validation_dates, model.assessment)):
        hits = 0
        for day in dates:
            start = calendar.index(day)
            for stock in range(6):
                prices = [BuildHistoryPoint(calendar[i], i, stock).qfq_close_price for i in range(start, start + 6)]
                hits += int(D25ReturnClass(target, prices[0], prices[2:]) == 2)
        record.positive_rows = hits

    calls = 0

    def predict(inputs: tuple[ModelInput, ...]) -> tuple[ModelPrediction, ...]:
        nonlocal calls
        assert len(inputs) == 6
        assert all(len(item.alpha_features) == (5 if profile == "v5" else 6) for item in inputs)
        for item in inputs:
            if profile == "v5":
                day = (plan.calibration_dates + plan.validation_dates)[calls]
                assert item.sequence is not None and item.sequence.dates[-1] == calendar[calendar.index(day) - 1]
            else:
                assert item.sequence is None
        calls += 1
        return tuple(PredictionFixture(item.code, 0.5) for item in inputs)

    head = Mock()
    head.predictor.predict = predict
    loaded = Mock(heads={Strategy.D25: head}, publications=(Mock(),))
    monkeypatch.setattr(probability_model, "LoadD25ScoringProfile", Mock(return_value=loaded))
    monkeypatch.setattr(probability_model, "ReadD25ProbabilityModel", Mock(return_value=model))
    monkeypatch.setattr(study.SQLiteHistoryTrainingInputSnapshot, "open", Mock(return_value=history))
    report = study._replay(RuntimeSettingsFixture(), profile, tmp_path / "samples.sqlite3")
    assert calls == len(plan.calibration_dates) + len(plan.validation_dates)
    assert report["validation_scored_settled"] == model.assessment.scored_rows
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
    monkeypatch.setattr(study, "_replay", Mock(side_effect=study.HistoryCoverageError("sealed_sample_market_model_mismatch")))
    assert study.Main() == 1
    assert json.loads(capsys.readouterr().out)["summary"]["reason"] == "sealed_sample_market_model_mismatch"


def test_market_model_requires_raw_ranks_for_all_industries(monkeypatch: pytest.MonkeyPatch) -> None:
    day = date(2026, 12, 1)
    model = Mock(profile="v3", industry_models=(("", Mock()),), features=("first",))
    model.binding.training_calendar = (day,)
    monkeypatch.setattr(probability_model, "ReadD25ProbabilityModel", Mock(return_value=model))
    connection = Mock()
    connection.run.return_value = [("000001", "A", "main", 0.1, 0), ("000002", "B", "main", 0.2, -1)]
    head = Mock()
    loaded = Mock(heads={Strategy.D25: head})
    head.predictor.predict.return_value = (PredictionFixture("000001", 0.5, -1), PredictionFixture("000002", 0.5, 1))
    result = study._score(connection, loaded, (day,), None, study._Progress())
    assert result.industries == ("A", "B") and result.labels.tolist() == [0, -1]
    assert result.rank_raw is not None and result.rank_raw.tolist() == [-1, 1]
    head.predictor.predict.return_value = (PredictionFixture("000001", 0.5, -1), PredictionFixture("000002", 0.5))
    with pytest.raises(ValueError, match="industry_replay_rank_missing"):
        study._score(connection, loaded, (day,), None, study._Progress())


def test_sealed_replay_checks_bytes_and_rejects_manifest_changes(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    contract = StandardD25Profile("v3")
    calendar = BuildTrainingHistory(tmp_path / "history").snapshot.calendar.open_dates
    plan = BuildProfileDiagnosticPlan(
        calendar, source_cutoff=calendar[-1], fit_sessions=30,
        history_sessions=contract.history_sessions, algorithm=contract.algorithm,
    )
    cache = TrainingSampleCache(
        tmp_path / "sealed", "input", ("signal",), plan.content_hash,
        sample_settings=TrainingSampleSettingsFixture(), sqlite_policy=policy,
    )
    with cache.open() as samples:
        samples.prepare_for_model_fitting(plan)
        cache.seal(samples)
    with pytest.raises(ValueError, match="industry_replay_sample_changed"):
        with study._verified_samples(cache, policy):
            cache.manifest.write_bytes(cache.manifest.read_bytes() + b" ")
    before = cache.manifest.read_bytes()
    with cache.path.open("ab") as stream:
        stream.write(b"tampered")
    with pytest.raises(ValueError, match="industry_replay_sample_seal_invalid"):
        with study._verified_samples(cache, policy):
            pytest.fail("invalid cache opened")
    assert cache.manifest.read_bytes() == before and cache.path.read_bytes().endswith(b"tampered")
