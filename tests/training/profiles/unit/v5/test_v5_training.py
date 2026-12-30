from __future__ import annotations

import math
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.configuration import TraFittingParametersFixture
from tests.helpers.training.synthetic_history import (
    ROOT,
    BuildTrainingHistory,
)
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.profile_training import TrainingRunResult
from trader.training.application.training_progress import TrainingProgressPort
from trader.training.domain.d25_assessment import D25Checkpoint
from trader.training.domain.tomorrow_probability import TomorrowEpochAssessment
from trader.training.infra.d25.calibration import D25ProbabilityCalibrationError
from trader.training.infra.d25.probability_model import DecodeD25Checkpoints, LoadD25ScoringProfile
from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
from trader.training.infra.engine import ProfileTrainingRequest, RunProfileTraining
from trader.training.infra.tomorrow.probability_model import DecodeTomorrowCheckpoints
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.tra.settings import TraFittingParameters
from trader.training.infra.tra.tensors import DecodeTraNetwork, DecodeTraTensors, TensorShapes
from trader.training.infra.training_settings import LoadD25TrainingSettings, ProfileTrainingSettings


def _run_v5_training(
    history: SimpleNamespace,
    models: Path,
    settings: ProfileTrainingSettings,
    progress: TrainingProgressPort | None = None,
) -> TrainingRunResult:
    return RunProfileTraining(
        ProfileTrainingRequest(
            history.history_root,
            models,
            V5_D25_PROFILE,
            V5_D25_PROFILE.heads,
            settings,
            progress,
            sample_root=models.parent / "samples",
            sample_settings=TrainingSampleSettingsFixture(),
            d25_target=PredictionTarget(Strategy.D25, 100),
            industry_snapshot=history.snapshot.industry_snapshot,
        ),
        sqlite_policy=SQLitePolicyFixture(),
    )


def test_v5_default_training_settings_and_checkpoint_readback():
    d25 = LoadD25TrainingSettings(ROOT, "v5")
    tomorrow = LoadTomorrowFitSettings(ROOT, "v5")
    assert d25.fit_dates == tomorrow.fit_dates == 250
    assert isinstance(d25.fitting, TraFittingParameters) and isinstance(tomorrow.parameters, TraFittingParameters)
    assert d25.fitting == tomorrow.parameters
    assert d25.fitting.epochs == 10 and d25.fitting.batch_size == 256
    assert d25.fitting.hidden_channels == 16 and d25.fitting.experts == 3
    assert d25.fitting.temperature == d25.fitting.transport_weight == 1.0
    assert d25.fitting.transport_epsilon == 0.1 and d25.fitting.transport_iterations == 10
    d25_points = tuple(D25Checkpoint(epoch, 0.23, 0.21, 0.14, 0.95, 30, 120) for epoch in (6, 10))
    tomorrow_points = tuple(
        TomorrowEpochAssessment(epoch, 0.23, 0.21, 0.14, 0.95, 30, 120, 0, 0.01) for epoch in (6, 10)
    )
    assert DecodeD25Checkpoints([asdict(point) for point in d25_points]) == d25_points
    assert DecodeTomorrowCheckpoints([asdict(point) for point in tomorrow_points]) == tomorrow_points


def test_missing_future_label_reports_exact_partition_and_signal_day(tmp_path, monkeypatch):
    from trader.training.domain.production_diagnostic_dates import BuildProductionDiagnosticDatePlan

    history = BuildTrainingHistory(tmp_path / "history")
    settings = LoadD25TrainingSettings(ROOT, "v5")
    split = BuildProductionDiagnosticDatePlan(
        history.snapshot.calendar.open_dates,
        source_cutoff=history.snapshot.source_cutoff,
        fit_sessions=settings.fit_dates,
        early_stopping_sessions=0,
        history_sessions=61,
        history_excludes_signal=True,
    )
    signal = split.fitting_dates[len(split.fitting_dates) // 2]
    absent = history.snapshot.calendar.open_dates[history.snapshot.calendar.open_dates.index(signal) + 2]
    original = history.iter_training_rows

    def rows(allowed, progress=None):
        for row in original(allowed, progress):
            yield (replace(row, point=None, cell_status="unknown_missing") if row.trade_date == absent else row)

    history.iter_training_rows = rows
    monkeypatch.setattr("trader.training.infra.engine.SQLiteHistoryTrainingInputSnapshot.open", lambda _p, *, industry_snapshot, sqlite_policy: history)
    result = _run_v5_training(history, tmp_path / "models", settings)
    assert result.status == "blocked"
    d25 = next(head for head in result.heads if head.strategy is Strategy.D25)
    coverage = next(item for item in d25.coverage if item.partition == "training")
    gap = next(item for item in coverage.missing if item.trade_date == signal)
    assert gap.sample_rows == gap.candidates == 6
    assert gap.missing_future_returns == (6, 0, 0, 0)
    assert coverage.sample_rows > coverage.target_rows > 0
    assert d25.training_rows == 0
    assert not tuple((tmp_path / "models").rglob("model.json"))


def test_v5_event_fit_publish_reload_and_calibration_failure_preserves_model(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    from trader.training.infra.tra.network import ConfigureTraRuntime

    ConfigureTraRuntime(training=True)
    history = BuildTrainingHistory(tmp_path / "history")
    monkeypatch.setattr("trader.training.infra.engine.SQLiteHistoryTrainingInputSnapshot.open", lambda _p, *, industry_snapshot, sqlite_policy: history)
    settings = replace(
        LoadD25TrainingSettings(ROOT, "v5"),
        fitting=TraFittingParametersFixture(
            minimum_industry_training_rows=10,
            hidden_channels=8,
            compute_dtype="float32",
        ),
    )
    models = tmp_path / "models"
    updates = []

    class Progress:
        def publish(self, update):
            updates.append(update)

    result = _run_v5_training(history, models, settings, Progress())
    assert result.status == "engineering_ready", result.heads
    head, = result.heads
    assert head.strategy is Strategy.D25
    assert head.model_hash == head.probability.probability_hash
    assert head.training_rows == head.probability.assessment.training_rows == settings.fit_dates * len(history.snapshot.training_codes)
    assert tuple(item.epoch for item in head.probability.assessment.checkpoints) == (6, 10)
    assert any(item.stage == "event_model_fit" for item in updates)
    assert not (tmp_path / "samples").exists()
    directory = models / "v5" / "d25"
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert set(before) == {"metadata.json", "model.json"}
    assert not (directory.parent / "tomorrow").exists()
    loaded = LoadD25ScoringProfile(models, "v5", PredictionTarget(Strategy.D25, 100))
    assert loaded is not None

    def reject_calibration(*_args, **_kwargs):
        raise D25ProbabilityCalibrationError("d25_probability_calibration_labels_insufficient")

    monkeypatch.setattr("trader.training.infra.engine.FitD25Probability", reject_calibration)
    failed = _run_v5_training(history, models, settings)
    assert failed.status == "blocked"
    blocked, = failed.heads
    assert blocked.probability_calibration_failed and not blocked.model_hash
    assert blocked.probability is None
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_v5_tensor_codec_rejects_duplicate_wrong_shape_and_nonfinite():
    from trader.training.infra.tra.settings import TraArchitecture

    architecture = TraArchitecture(8, "float32", 3)
    weights = [
        {"name": name, "shape": list(shape), "values": [0.0] * math.prod(shape)}
        for name, shape in TensorShapes(6, architecture)
    ]
    assert DecodeTraTensors(weights, 6, architecture)
    with pytest.raises(ValueError):
        DecodeTraTensors([weights[0]] * len(weights), 6, architecture)
    weights[0]["values"][0] = float("nan")
    with pytest.raises(ValueError):
        DecodeTraTensors(weights, 6, architecture)


@pytest.mark.parametrize("suffix", ("", "_v1", "_v999"))
def test_v5_network_accepts_only_the_current_architecture_description(suffix):
    from trader.recommendation.domain.market.v5.features import SEQUENCE_CONTRACT
    from trader.training.infra.tra.settings import TRA_NETWORK_CONTRACT, TraArchitecture

    architecture = TraArchitecture(8, "float32", 3)
    network = {
        "contract": SEQUENCE_CONTRACT,
        "architecture": TRA_NETWORK_CONTRACT + suffix,
        "hidden_channels": 8,
        "experts": architecture.experts,
        "compute_dtype": "float32",
        "dropout": 0.1,
        "weights": [
            {"name": name, "shape": list(shape), "values": [0.0] * math.prod(shape)}
            for name, shape in TensorShapes(6, architecture)
        ],
    }
    if suffix:
        with pytest.raises(ValueError, match="architecture"):
            DecodeTraNetwork(network, 6)
    else:
        assert DecodeTraNetwork(network, 6)[2] == architecture
        without_experts = {name: value for name, value in network.items() if name != "experts"}
        with pytest.raises(ValueError):
            DecodeTraNetwork(without_experts, 6)
        with pytest.raises(ValueError):
            DecodeTraNetwork({**network, "experts": 2}, 6)
    network["architecture"] = "different-network" + suffix
    with pytest.raises(ValueError, match="architecture"):
        DecodeTraNetwork(network, 6)
