from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.scoring.profile_factory import LoadProductionD25Profile, ScoringModelsUnavailableError
from trader.training.infra.d25 import probability_model
from trader.training.infra.d25.contracts import D25ProfileForFeatures
from trader.training.infra.training_settings import LoadD25TrainingSettings


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_profile_factory_fails_closed_without_target_model(tmp_path: Path, profile: str) -> None:
    with pytest.raises(ScoringModelsUnavailableError) as error:
        LoadProductionD25Profile(
            tmp_path, profile, PredictionTarget(Strategy.D25, 100),
            history_sessions={"v1": 251, "v2": 36, "v3": 61, "v5": 61}[profile],
        )
    assert error.value.code == "d25_target_model_missing"


def test_configured_v2_window_is_bound_to_artifact_and_scoring(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "training.json").write_bytes(Path("config/training.json").read_bytes())
    features = json.loads(Path("config/features.json").read_text(encoding="utf-8"))
    v2 = next(profile for profile in features["model_contracts"] if profile["profile"] == "v2")
    v2["history_sessions"] = 31
    (config / "features.json").write_text(json.dumps(features), encoding="utf-8")
    settings = LoadD25TrainingSettings(tmp_path, "v2")
    assert settings.history_sessions == 31
    assert settings.momentum_horizons == settings.market_state_momentum_horizons == (20, 30)
    contract = D25ProfileForFeatures("v2", settings.d25_feature_ids)
    settings.require_profile(contract)
    with pytest.raises(ValueError):
        D25ProfileForFeatures("v2", settings.d25_feature_ids[::-1])
    head = Mock()
    head.predictor.feature_ids = settings.d25_feature_ids
    loaded = Mock(heads={Strategy.D25: head})
    monkeypatch.setattr(probability_model, "LoadD25ScoringProfile", Mock(return_value=loaded))
    target = PredictionTarget(Strategy.D25, 100)
    assert LoadProductionD25Profile(tmp_path, "v2", target, history_sessions=31) is loaded
    with pytest.raises(ScoringModelsUnavailableError, match="d25_target_model_invalid"):
        LoadProductionD25Profile(tmp_path, "v2", target, history_sessions=36)
    for invalid in (21, 37, True):
        v2["history_sessions"] = invalid
        (config / "features.json").write_text(json.dumps(features), encoding="utf-8")
        with pytest.raises(ValueError):
            LoadD25TrainingSettings(tmp_path, "v2")
