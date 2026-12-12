"""Loaded D25 tree profiles respect feature widths and target-specific rank semantics."""

import json
from dataclasses import replace

import pytest

from tests.helpers.training.profiles.v3.profile import D25_TARGET, TreeArtifactFixture, _publish_profile
from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.d25.artifact import (
    D25ProbabilityModelInvalidError, D25ProbabilityModelMissingError,
    LoadD25ScoringProfile, PublishD25Probability, ReadD25ProbabilityArtifact,
)
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE


@pytest.mark.parametrize("profile", (V2_D25_PROFILE, V3_D25_PROFILE))
def test_one_published_model_drives_probability_and_optional_raw_rank(tmp_path, profile):
    _publish_profile(tmp_path, profile)
    loaded = LoadD25ScoringProfile(tmp_path, profile.profile_id, D25_TARGET)
    artifact = ReadD25ProbabilityArtifact(loaded)
    assert artifact == TreeArtifactFixture(profile)
    assert tuple(loaded.heads) == (Strategy.D25,)
    predictor = loaded.heads[Strategy.D25].predictor
    assert predictor.model_hash == loaded.publications[0].model_hash == loaded.publications[0].probability_hash
    assert predictor.model_id == profile.heads[0].model_id
    industry = artifact.binding.industry_snapshot.members[0].reference.industry_id
    inputs = tuple(ModelInput(f"{code:06d}", (float(code % 17),) * len(artifact.features), industry)
                   for code in reversed(range(600000, 600258)))
    predictions = predictor.predict(inputs)
    assert tuple(row.code for row in predictions) == tuple(row.code for row in inputs)
    assert all(row.has_valid_probability and row.has_valid_rank == (profile.profile_id == "v3") for row in predictions)
    with pytest.raises(ValueError, match="input_invalid"):
        predictor.predict((replace(inputs[0], alpha_features=(0.0,)),))
    with pytest.raises(ValueError, match="input_invalid"):
        predictor.predict((replace(inputs[0], industry=""),))


@pytest.mark.parametrize("profile", (V2_D25_PROFILE, V3_D25_PROFILE))
@pytest.mark.parametrize("name", ("model.json", "metadata.json"))
def test_missing_or_tampered_file_invalidates_the_strategy(tmp_path, profile, name):
    _publish_profile(tmp_path, profile)
    path = tmp_path / profile.profile_id / "d25" / name
    path.unlink()
    with pytest.raises(D25ProbabilityModelMissingError):
        LoadD25ScoringProfile(tmp_path, profile.profile_id, D25_TARGET)
    path.write_text(json.dumps({"utility": {}, "probability": None}))
    with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
        LoadD25ScoringProfile(tmp_path, profile.profile_id, D25_TARGET)


def test_publication_validates_tree_objective_industry_and_dates_before_replacing_a_model(tmp_path):
    model = TreeArtifactFixture(V3_D25_PROFILE)
    other = TreeArtifactFixture(V2_D25_PROFILE)
    identity = PublishD25Probability(tmp_path, model)
    for invalid in (
        replace(model, features=other.features),
        replace(model, industry_models=(("", other.industry_models[0][1]),)),
        replace(model, industry_models=(("industry", model.industry_models[0][1]),)),
        replace(other, industry_models=(("foreign", other.industry_models[0][1]),)),
        replace(model, calibration_dates=model.fitting_dates),
        replace(model, binding=replace(model.binding, label_cutoff=model.binding.label_cutoff - (model.fitting_dates[1] - model.fitting_dates[0]))),
    ):
        with pytest.raises(ValueError):
            PublishD25Probability(tmp_path, invalid)
    assert LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications[0].model_hash == identity
    assert not (tmp_path / "v2").exists()
