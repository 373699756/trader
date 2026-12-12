from __future__ import annotations

from pathlib import Path

import pytest

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.scoring.profile_factory import LoadProductionD25Profile, ScoringModelsUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_profile_factory_fails_closed_without_target_artifact(tmp_path: Path, profile: str) -> None:
    with pytest.raises(ScoringModelsUnavailableError) as error:
        LoadProductionD25Profile(tmp_path, profile, PredictionTarget(Strategy.D25, 100))
    assert error.value.code == "d25_target_model_missing"
