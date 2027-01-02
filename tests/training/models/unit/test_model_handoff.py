"""Isolated transfer, receiver rejection and actual model-use observations."""

import hashlib
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from scripts.training.models import model_handoff
from tests.helpers.recommendation.publication.freeze_records import BuildCommittedRecord
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.model_use import ModelUse
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes, CommittedRecordFromBytes
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration


def _pair_digests(root: Path, pid: int) -> model_handoff.ModelInspection:
    return model_handoff.ModelInspection(pid, "synthetic", tuple(
        {
            f"{Path(name).stem}_sha256": hashlib.sha256((root / pair / name).read_bytes()).hexdigest()
            for name in ("metadata.json", "model.json")
        }
        for pair in model_handoff._PAIRS
    ))


def _file_identities(root: Path) -> dict[Path, tuple[int, int, bytes]]:
    return {
        path.relative_to(root): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes())
        for path in root.rglob("*") if path.is_file()
    }


def test_preview_allows_whole_pairs_only_and_handoff_stays_complete(tmp_path: Path) -> None:
    shared = tmp_path / "share"
    models = shared / "models"
    pair = Path("v3/d25")
    (models / pair).mkdir(parents=True)
    (models / pair / "model.json").write_bytes(b"{}")
    with pytest.raises(model_handoff.ModelHandoffError, match="invalid_shared_model_layout"):
        model_handoff.SharedModelPairs(models, allow_subset=True)
    (models / pair / "metadata.json").write_bytes(b"{}")
    assert model_handoff.SharedModelPairs(models, allow_subset=True) == (pair,)
    with pytest.raises(model_handoff.ModelHandoffError, match="invalid_shared_model_layout"):
        model_handoff.VerifySharedModels(shared)
    (models / "v3" / "other").mkdir()
    with pytest.raises(model_handoff.ModelHandoffError, match="invalid_shared_model_layout"):
        model_handoff.SharedModelPairs(models, allow_subset=True)


def test_only_validated_changed_bytes_reach_private_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, shared = tmp_path / "source", tmp_path / "shared"
    shared.mkdir()
    for relative in model_handoff._PAIRS:
        (source / relative).mkdir(parents=True)
        for name in ("metadata.json", "model.json"):
            (source / relative / name).write_bytes(b'{ "whitespace": 1 }\n')
    (source / "history.sqlite").write_bytes(b"never transfer")
    monkeypatch.setattr(model_handoff, "_inspect", lambda root: _pair_digests(root, 1 if root == source else 2))
    assert len(model_handoff.StageSharedModels(source, shared)[2]) == 16
    before = _file_identities(shared / "models")
    assert len(before) == 16 and all(raw == b'{ "whitespace": 1 }\n' for _, _, raw in before.values())
    assert not model_handoff.StageSharedModels(source, shared)[2]
    assert before == _file_identities(shared / "models")
    changed = Path("v3/d25/model.json")
    (source / changed).write_bytes(b'{"changed": true}')
    with monkeypatch.context() as rejected:
        rejected.setattr(
            model_handoff, "_inspect",
            lambda root: _pair_digests(source, 1) if root == source else _pair_digests(shared / "models", 2),
        )
        with pytest.raises(model_handoff.ModelHandoffError, match="model_evidence_mismatch"):
            model_handoff.StageSharedModels(source, shared)
    assert before == _file_identities(shared / "models")
    assert model_handoff.StageSharedModels(source, shared)[2] == (changed,)
    after = _file_identities(shared / "models")
    assert {key for key in before if after[key] != before[key]} == {changed}
    assert after[changed][2] == (source / changed).read_bytes()


@pytest.mark.parametrize("link", ["shared", "models", "v1"])
def test_shared_directory_links_are_never_followed(tmp_path: Path, link: str) -> None:
    shared, other = tmp_path / "shared", tmp_path / "other"
    other.mkdir()
    path = {"shared": shared, "models": shared / "models", "v1": shared / "models/v1"}[link]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(other, target_is_directory=True)
    with pytest.raises(model_handoff.ModelHandoffError):
        model_handoff.VerifySharedModels(shared)
    assert not list(other.iterdir())


def test_same_named_symlink_is_rejected_before_receiver_runs(tmp_path: Path) -> None:
    outside = tmp_path / "not-a-model"
    outside.write_bytes(b"outside")
    shared = tmp_path / "shared"
    for pair in model_handoff._PAIRS:
        folder = shared / "models" / pair
        folder.mkdir(parents=True)
        (folder / "model.json").write_bytes(b"model")
        if pair == Path("v5/d25"):
            (folder / "metadata.json").symlink_to(outside)
        else:
            (folder / "metadata.json").write_bytes(b"metadata")
    with pytest.raises(model_handoff.ModelHandoffError, match="invalid_shared_model_file"):
        model_handoff.VerifySharedModels(shared)
    assert outside.read_bytes() == b"outside"


def _formal_record(
    *, profile: str = "v3", threshold: int = 500, adopted_day_offset: int = 0,
) -> CommittedFreezeRecord:
    template = BuildCommittedRecord().freeze
    close = template.observed_at.replace(hour=15, minute=0)
    day = close.date() - timedelta(days=3)
    adopted = close.replace(hour=9, minute=32) + timedelta(days=adopted_day_offset)
    quality = ModelQuality(
        close - timedelta(days=2), day, day, ProbabilityCalibration("fitted", 1., 0., 1., 2, 1, 0.5, False),
        day, day, 10, 0.23, 0.22, True,
    )
    use = ModelUse("a" * 64, quality, close, adopted, close, ())
    item = template.items[0]
    assert item.quote is not None
    freeze = replace(
        template, is_formal=True, observed_at=close, items=(replace(item, quote=replace(item.quote, source_time=close)),),
        input_versions=(
            ("scoring_profile", profile), ("score_model", f"fixture:{use.model_hash}"),
            ("prediction_target", PredictionTarget(Strategy.TOMORROW, threshold).identity),
            ("native", "input"), ("tomorrow_close_evidence", "official-close:input"),
        ),
        model_use=use,
    )
    return CommittedRecordFromBytes(CommittedRecordBytes(CommittedFreezeRecord(freeze, close, "scheduled")))


def test_only_matching_formal_adoption_proves_first_use() -> None:
    record = _formal_record()
    use = record.freeze.model_use
    assert use is not None
    inspection = model_handoff.ModelInspection(1, "synthetic", ({
        "profile": "v3", "strategy": "tomorrow", "model_hash": use.model_hash,
        "quality_hash": ContentHash(use.quality), "target": PredictionTarget(Strategy.TOMORROW, 500).identity,
    },))
    day = record.freeze.trade_date
    result = model_handoff.VerifyModelAdoption(inspection, record, day)
    assert result["adopted_at"] == use.adopted_at.isoformat() != result["generated_at"]
    reused = _formal_record(adopted_day_offset=-1)
    previous = use.adopted_at - timedelta(days=1)
    retained = model_handoff.VerifyModelAdoption(inspection, reused, day, expected_adopted_at=previous)
    assert retained["adopted_at"] == previous.isoformat() and retained["trade_date"] == day.isoformat()
    with pytest.raises(model_handoff.ModelHandoffError, match="adoption_time_mismatch"):
        model_handoff.VerifyModelAdoption(inspection, reused, day, expected_adopted_at=use.adopted_at)
    with pytest.raises(model_handoff.ModelHandoffError, match="trade_date_mismatch"):
        model_handoff.VerifyModelAdoption(inspection, record, day + timedelta(days=1))
    for invalid, reason in (
        (BuildCommittedRecord(), "formal_adoption_unverified"),
        (_formal_record(profile="v2"), "adoption_model_identity_mismatch"),
        (_formal_record(threshold=501), "adoption_target_mismatch"),
        (_formal_record(adopted_day_offset=1), "formal_adoption_mismatch"),
    ):
        with pytest.raises(model_handoff.ModelHandoffError, match=reason):
            model_handoff.VerifyModelAdoption(inspection, invalid, day)
