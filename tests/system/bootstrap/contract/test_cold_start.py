from __future__ import annotations

import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.publication.freeze_records import BuildCommittedRecord
from tests.helpers.shared.bootstrap import LoadD25Fixture, ShareBootstrapModels, TomorrowPredictor
from tests.helpers.shared.cold_start import BuildColdStartConfig
from tests.helpers.training.profiles.v3.profile import _publish_profile
from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from trader.bootstrap import BuildProfiledSystem, BuildSystem
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.unavailable_model import UnavailableModelCapability
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.tomorrow import settings as tomorrow_settings
from trader.training.infra.tomorrow.probability_model import PublishTomorrowProbabilityModel


@pytest.mark.parametrize(
    "profiles",
    (*((profile,) for profile in SCORING_PROFILE_IDS), ("v1", "v5"), SCORING_PROFILE_IDS),
    ids=lambda profiles: ",".join(profiles),
)
@pytest.mark.parametrize("hour,minute", ((8, 0), (10, 0), (12, 0), (14, 59), (15, 10), (20, 30)))
def test_empty_clone_keeps_web_readable_and_models_inactive(tmp_path, monkeypatch, caplog, profiles, hour, minute):
    config = BuildColdStartConfig(tmp_path)
    now = datetime(2026, 10, 9, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: now)
    started = []
    monkeypatch.setattr(threading.Thread, "start", lambda thread: started.append(thread.name))

    system = BuildProfiledSystem(config, profiles=profiles)

    client = system.app.test_client()
    assert client.get("/").status_code == 200
    for selected in profiles:
        payload = client.get(f"/api/status?profile={selected}").get_json()
        scoring = payload["scoring_profile"]
        assert scoring["profile_id"] == selected
        assert set(scoring["heads"]) == {"tomorrow", "d25"}
        for strategy, head in scoring["heads"].items():
            assert head["is_enable"] is False
            assert head["production_authority"] is True
            assert head["model_hash"] == ""
            reason = "tomorrow_probability_model_unavailable" if strategy == "tomorrow" else "d25_target_model_missing"
            assert head["historical_failure_reasons"] == [reason]
        assert "./run.sh train" in caplog.text
    assert "./run.sh sync history" in caplog.text
    assert "缺少已发布完整历史" in caplog.text
    assert "缺少行情短窗口" not in caplog.text
    assert started == []
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / ".runtime").exists()


def test_startup_uses_only_delivered_models_even_with_valid_local_pairs(tmp_path):
    config = BuildColdStartConfig(tmp_path)
    models = tmp_path / "data/train"
    _publish_profile(models, V3_D25_PROFILE)
    PublishTomorrowProbabilityModel(models, TomorrowV3ModelFixture(tmp_path))

    def enabled():
        system = BuildSystem(config, scoring_profile="v3")
        heads = system.app.test_client().get("/api/status").get_json()["scoring_profile"]["heads"]
        return {key for key, head in heads.items() if head["is_enable"]}

    assert enabled() == set()
    assert not (tmp_path / "data/share").exists()
    ShareBootstrapModels(tmp_path)
    assert enabled() == {"tomorrow", "d25"}
    assert not tuple((tmp_path / "data/share").rglob("*.lock"))


def test_missing_profile_does_not_disable_a_complete_other_profile(tmp_path, monkeypatch, caplog):
    config = BuildColdStartConfig(tmp_path)
    _publish_profile(tmp_path / "data/train", V3_D25_PROFILE)
    ShareBootstrapModels(tmp_path)
    seen = []

    def load_target(model_root, profile, target):
        loaded = LoadD25Fixture(model_root, profile)
        seen.append((loaded.profile_id, target.threshold_bps))
        return loaded

    monkeypatch.setattr("trader.training.infra.d25.probability_model.LoadD25ScoringProfile", load_target)
    system = BuildProfiledSystem(config, profiles=("v2", "v3"))
    client = system.app.test_client()

    for profile, is_enabled in (("v2", False), ("v3", True)):
        scoring = client.get(f"/api/status?profile={profile}").get_json()["scoring_profile"]
        assert scoring["heads"]["d25"]["is_enable"] is is_enabled
        assert not scoring["heads"]["tomorrow"]["is_enable"]
    assert "V2 D25 模型工件缺失" in caplog.text
    assert "V3 D25 模型工件缺失" not in caplog.text
    assert seen == [("v3", 100)]


def test_default_tomorrow_profiles_load_independently_from_shared_models(tmp_path, monkeypatch):
    calls = []

    def load(model_root, profile, target, *, project_root):
        assert model_root == tmp_path / "data/share/models"
        calls.append((profile, target.threshold_bps))
        return TomorrowPredictor(profile, profile[-1] * 64)

    monkeypatch.setattr("trader.training.infra.tomorrow.probability_model.LoadTomorrowProbabilityModel", load)
    system = BuildProfiledSystem(BuildColdStartConfig(tmp_path))
    client = system.app.test_client()
    assert sorted(calls) == [(profile, 500) for profile in SCORING_PROFILE_IDS]
    for profile in SCORING_PROFILE_IDS:
        heads = client.get(f"/api/status?profile={profile}").get_json()["scoring_profile"]["heads"]
        assert heads["tomorrow"]["is_enable"]
        assert heads["tomorrow"]["model_hash"] == profile[-1] * 64
        assert not heads["d25"]["is_enable"]
    assert all(lane.scheduler._dependencies.scored_strategies == (Strategy.TOMORROW,) for lane in system.systems)


def test_changing_one_tomorrow_target_does_not_disable_other_profiles(tmp_path, monkeypatch):
    config = BuildColdStartConfig(tmp_path)
    path = config.with_name("selection.json")
    document = json.loads(path.read_text())
    document["prediction_targets"]["v1"]["tomorrow_bps"] = 600
    path.write_text(json.dumps(document))
    loaded = []

    def load(model_root, profile, target, *, project_root):
        loaded.append((profile, target.threshold_bps))
        if profile == "v1":
            raise FileNotFoundError
        return TomorrowPredictor(profile, "a" * 64)

    monkeypatch.setattr("trader.training.infra.tomorrow.probability_model.LoadTomorrowProbabilityModel", load)
    system = BuildProfiledSystem(config, profiles=("v1", "v5", "v3", "v2"))
    assert sorted(loaded) == [("v1", 600), ("v2", 500), ("v3", 500), ("v5", 500)]
    client = system.app.test_client()
    for profile in ("v1", "v2", "v3", "v5"):
        payload = client.get(f"/api/status?profile={profile}").get_json()
        assert payload["scoring_profile"]["heads"]["tomorrow"]["is_enable"] is (profile != "v1")


@pytest.mark.parametrize(("profile", "error"), (("v2", FileNotFoundError), ("v3", PermissionError)))
def test_unreadable_tomorrow_source_isolated_at_startup_and_observation(tmp_path, monkeypatch, profile, error):
    config = BuildColdStartConfig(tmp_path)
    models = tmp_path / "data/train"
    _publish_profile(models, V3_D25_PROFILE)
    PublishTomorrowProbabilityModel(models, TomorrowV3ModelFixture(tmp_path))
    ShareBootstrapModels(tmp_path)
    identity = tomorrow_settings.LaneTrainingImplementationIdentity

    def read_source(strategy, selected):
        if selected == profile:
            raise error("training source unavailable")
        return identity(strategy, selected)

    with monkeypatch.context() as startup:
        startup.setattr(tomorrow_settings, "LaneTrainingImplementationIdentity", read_source)
        system = BuildProfiledSystem(config, profiles=("v2", "v3"))
    client = system.app.test_client()

    def check_status():
        scoring = client.get(f"/api/status?profile={profile}").get_json()["scoring_profile"]
        assert not scoring["heads"]["tomorrow"]["is_enable"]
        head = next(row for row in scoring["maintenance"] if row["owned"] and row["strategy"] == "tomorrow")
        assert head["publication_observation_failure"] == f"model_observation:{error.__name__}"
        assert head["disk"] is None and head["loaded"] is None and not head["restart_required"]
        heads = client.get("/api/status?profile=v3").get_json()["scoring_profile"]["heads"]
        assert heads["d25"]["is_enable"]
        assert heads["tomorrow"]["is_enable"] is (profile != "v3")

    check_status()
    for initialize in system.systems[0].input_preloader._startup_observers:
        initialize(lambda: False)
    check_status()


def test_partial_or_corrupt_profile_keeps_web_readable_with_classified_model_failure(tmp_path, monkeypatch):
    now = datetime(2026, 10, 20, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: now)
    config = BuildColdStartConfig(tmp_path)
    _publish_profile(tmp_path / "data/train", V3_D25_PROFILE)
    ShareBootstrapModels(tmp_path)
    metadata = tmp_path / "data/share/models/v3/d25/metadata.json"
    document = json.loads(metadata.read_text(encoding="utf-8"))
    metadata.unlink()
    system = BuildSystem(config, scoring_profile="v3")
    scoring = system.app.test_client().get("/api/status").get_json()["scoring_profile"]
    assert all(head["is_enable"] is False for head in scoring["heads"].values())
    original = BuildCommittedRecord()
    system.records.shared_history.initialize()
    system.records.shared_history.commit(original)
    route = f"/api/freezes/tomorrow/history?date={original.trade_date.isoformat()}"

    def read_history(application):
        worker, = application.history_runtimes
        assert worker.start()
        try:
            reader = application.app.test_client()
            for _ in range(40):
                view = reader.get(route).get_json()
                if not {"history_pending", "outcome_summary_pending", "settlement_pending"}.intersection(view["read_reasons"]):
                    return view
            pytest.fail("formal history did not become ready")
        finally:
            assert worker.stop(wait=True).completed

    before = read_history(system)

    document["metadata_hash"] = "0" * 64
    metadata.write_text(json.dumps(document), encoding="utf-8")
    degraded = BuildSystem(config, scoring_profile="v3")
    client = degraded.app.test_client()
    assert client.get("/").status_code == 200
    scoring = client.get("/api/status").get_json()["scoring_profile"]
    assert scoring["profile_id"] == "v3"
    assert not scoring["heads"]["tomorrow"]["is_enable"]
    assert scoring["heads"]["tomorrow"]["historical_failure_reasons"] == ["tomorrow_probability_model_unavailable"]
    assert not scoring["heads"]["d25"]["is_enable"]
    assert scoring["heads"]["d25"]["historical_failure_reasons"] == ["d25_target_model_invalid"]
    after = read_history(degraded)
    assert after == before
    assert after["items"][0]["code"] == original.freeze.items[0].code


@pytest.mark.parametrize("profile,sessions", (("v2", 36), ("v3", 61)))
def test_unavailable_model_cannot_admit_or_fabricate_predictions(application_feature_factory, profile, sessions):
    capability = UnavailableModelCapability(profile, sessions)
    router = ModelScoringRouter(profile, {strategy: capability for strategy in (Strategy.TOMORROW, Strategy.D25)})
    feature = application_feature_factory("600001", datetime(2026, 10, 9, 10, tzinfo=ZoneInfo("Asia/Shanghai")))
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        assert router.uses_model(strategy) is True
        assert router.history_required_sessions(strategy) == sessions
        assert router.is_input_eligible(strategy, feature) is False
        with pytest.raises(RuntimeError, match="production_model_missing"):
            router.score(strategy, (feature,))
