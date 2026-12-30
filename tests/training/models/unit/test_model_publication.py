"""Atomic D25 publication, target admission and integrity of the input-bound generation."""

import json
from dataclasses import replace

import pytest

from tests.helpers.training.profiles.v3.profile import D25_TARGET, TreeModelFixture, _publish_profile
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.infra.scoring.profile_factory import LoadProductionD25Profile, ScoringModelsUnavailableError
from trader.training.infra.d25.probability_model import (
    D25ProbabilityModelInvalidError,
    LoadD25ScoringProfile,
    PublishD25Probability,
    ReadD25Metadata,
    ReadD25ProbabilityReceipt,
    RecoverD25ProbabilityModel,
)
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE


@pytest.mark.parametrize("damage", ("missing", "malformed", "wrong_target", "unknown_component", "wrong_features"))
def test_loading_classifies_document_failures(tmp_path, damage):
    model = TreeModelFixture(V3_D25_PROFILE)
    target = D25_TARGET
    if damage != "missing":
        _publish_profile(tmp_path, V3_D25_PROFILE)
    directory = tmp_path / "v3/d25"
    if damage == "wrong_target":
        target = replace(target, threshold_bps=250)
    elif damage == "malformed":
        (directory / "model.json").write_text("not a model")
    elif damage in {"unknown_component", "wrong_features"}:
        metadata = json.loads((directory / "metadata.json").read_text())
        if damage == "unknown_component":
            metadata["utility"] = {}
        else:
            metadata["features"] = list(reversed(model.features))
        metadata.pop("metadata_hash")
        metadata["metadata_hash"] = ContentHash(metadata)
        (directory / "metadata.json").write_text(json.dumps(metadata))
    with pytest.raises(ScoringModelsUnavailableError) as raised:
        LoadProductionD25Profile(tmp_path, "v3", target, history_sessions=61)
    assert raised.value.reason == ("d25_target_model_missing" if damage == "missing" else "d25_target_model_invalid")
    assert ReadD25ProbabilityReceipt(tmp_path, "v3", replace(model.binding, target=target)) is None


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_installed_old_pair_cannot_load_observe_recover_or_reuse(tmp_path, profile):
    directory = tmp_path / profile / "d25"
    directory.mkdir(parents=True)
    (directory / "model.json").write_text('{"utility": {}, "probability": {}}')
    (directory / "metadata.json").write_text('{"probability_publication": {}, "content_hash": "old"}')
    with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
        ReadD25Metadata(tmp_path, profile, cancel_requested=lambda: False)
    if profile == "v5":
        pytest.importorskip("torch")
    with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
        LoadD25ScoringProfile(tmp_path, profile, D25_TARGET)
    assert ReadD25ProbabilityReceipt(tmp_path, profile, TreeModelFixture(V3_D25_PROFILE).binding) is None
    backup = tmp_path / (f".{profile}.d25.replaced." + "1" * 32)
    directory.rename(backup)
    with pytest.raises(ValueError):
        RecoverD25ProbabilityModel(tmp_path, profile)
    assert backup.exists() and not directory.exists()


def test_d25_publication_replaces_only_its_two_files_and_keeps_loaded_predictor_immutable(tmp_path):
    original = TreeModelFixture(V3_D25_PROFILE)
    identity = PublishD25Probability(tmp_path, original)
    sibling = tmp_path / "v3/tomorrow"
    sibling.mkdir()
    (sibling / "model.json").write_bytes(b"sibling")
    loaded = LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET)
    changed = replace(original, calibration=replace(original.calibration, intercept=0.1))
    updated = PublishD25Probability(tmp_path, changed)
    assert identity != updated and loaded.publications[0].model_hash == identity
    assert LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications[0].model_hash == updated
    assert (sibling / "model.json").read_bytes() == b"sibling"
    assert {item.name for item in (tmp_path / "v3/d25").iterdir()} == {"metadata.json", "model.json"}
