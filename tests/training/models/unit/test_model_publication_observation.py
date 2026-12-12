"""Publication observation reads declared metadata identities, never model payloads."""

import json
import os
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import lightgbm as lgb
import numpy as np
import pytest

from tests.helpers.training.configuration import V1TrainingSettingsFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.profiles.v3.profile import _publish_profile
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from trader.infra.cache import BoundedLruCache
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.probability_calibration import ProbabilityCalibration
from tests.helpers.training.history_training_due import HistoryTrainingExpectationFixture
from trader.download.domain.baostock_daily import BaoStockCalendar
from trader.infra.regular_file import ReadRegularFile
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.infra.research.close_return.scoring import LoadDiagnosticScoringProfile
from trader.training.domain.final_fit import BuildFinalFitDatePlan
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import (
    BuildLearnedRankDateSplit,
    LearnedRankContractHash,
    LearnedRankFinalContractHash,
    LearnedRankFinalHead,
    LearnedRankFinalPair,
    LearnedRankHead,
    LearnedRankPredictionMetrics,
)
from trader.training.infra.model_bundles import bundle_snapshot
from trader.training.infra.model_bundles.bundle_codec import ModelBundleContractError, ModelBundleIntegrityError
from trader.training.infra.model_bundles.profile_publication import (
    ProfilePublicationBusyError,
    ProfilePublicationLock,
    ReadPublishedProfileIdentities,
)
from trader.training.infra.d25.v1 import models as v1_models
from trader.training.infra.research.close_return.v3_contracts import V3_TRAINING_PROFILE
from trader.training.infra.history.history_training_due import PublishedTrainingState
from trader.training.infra.history.profile_inspection import StartupProfileInspections
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.d25.artifact import (
    D25ProbabilityArtifact, D25ProbabilityBinding, LoadD25ScoringProfile, StageD25Probability,
)
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.d25.model_document import D25_MAXIMUM_METADATA_BYTES
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget


@pytest.mark.skipif(os.name != "posix", reason="sharing requires POSIX change-time semantics")
def test_shared_startup_inspects_one_generation_once_and_rechecks_changed_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from trader.training.infra.d25 import model_document

    profile = StandardD25Profile("v3")
    _publish_profile(tmp_path, profile)
    root = tmp_path / "v3"
    cache = StartupProfileInspections()
    reads = []

    def read(path, *, maximum_bytes):
        reads.append(path.name)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(model_document, "ReadRegularFile", read)
    ready = Barrier(4)

    def inspect(_):
        ready.wait(timeout=5)
        return cache.inspect(root, profile)

    with ThreadPoolExecutor(max_workers=4) as workers:
        receipts = tuple(workers.map(inspect, range(4)))
    assert len(set(receipts)) == 1
    assert sorted(reads) == ["metadata.json", "model.json"]
    model = root / "d25" / "model.json"
    previous = model.read_bytes()
    before = model.stat()
    model.write_bytes(b"!" + previous[1:])
    os.utime(model, ns=(before.st_atime_ns, before.st_mtime_ns))
    with pytest.raises(ValueError):
        cache.inspect(root, profile)
    model.write_bytes(previous)
    assert cache.inspect(root, profile) == receipts[0]
    (root / "d25" / "unexpected").touch()
    with pytest.raises(ValueError):
        cache.inspect(root, profile)
    model.unlink()
    with pytest.raises(FileNotFoundError):
        cache.inspect(root, profile)


def test_standard_observation_matches_loaded_identity_without_reading_model_payload(tmp_path, monkeypatch):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    expected = LoadDiagnosticScoringProfile("v3", training_root=tmp_path).publications
    reads = []

    def metadata_only(path, *, maximum_bytes):
        assert path.name == "metadata.json"
        assert maximum_bytes == (D25_MAXIMUM_METADATA_BYTES if path.parent.name == "d25" else 8 * 1024**2)
        reads.append(path)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(bundle_snapshot, "ReadRegularFile", metadata_only)
    monkeypatch.setattr(bundle_snapshot, "LoadHeadBundle", lambda *args: pytest.fail("no model payload loading"))
    # Its declared metadata identity is observable even if payload validation
    # would fail; observation never signs model integrity or production readiness.
    (tmp_path / "v3/tomorrow/model.json").write_text("{", encoding="utf-8")
    actual = ReadPublishedProfileIdentities(
        tmp_path / "v3", V3_TRAINING_PROFILE, cancel_requested=lambda: False,
    )
    assert actual == expected
    assert reads == [tmp_path / "v3/tomorrow/metadata.json", tmp_path / "v3/d25/metadata.json"]


def test_production_observation_tracks_probability_changes_and_absence_without_reloading(tmp_path, monkeypatch):
    import shutil
    from trader.training.infra.d25 import model_document
    from trader.training.infra.model_bundles.profile_publication import PublishStrategyModelDirectory, RecoverProfileBundles

    profile = StandardD25Profile("v3")
    _publish_profile(tmp_path, profile)
    root = tmp_path / "v3"
    utility, = ReadPublishedProfileIdentities(root, profile, cancel_requested=lambda: False)
    original = {path.name: path.read_bytes() for path in (root / "d25").iterdir()}
    target = PredictionTarget(Strategy.D25, 100)
    features = profile.head_for_strategy(Strategy.D25).feature_manifest.names
    width = len(features)
    tree = lgb.train(
        {"objective": "lambdarank", "min_data_in_leaf": 1, "min_data_in_bin": 1, "num_threads": 1, "verbosity": -1},
        lgb.Dataset(np.arange(4 * width).reshape(4, width).astype(float), label=[0, 1, 0, 1], group=[2, 2]),
        num_boost_round=1,
    )
    artifact = D25ProbabilityArtifact(
        "v3", D25ProbabilityBinding(target, utility.model_hash, utility.training_history_hash, utility.metadata_hash),
        features, (date(2026, 8, 1),), (date(2026, 8, 2),),
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 2, 1, 0.5, False),
        (("", D25TreeModel(tree.model_to_string())),),
        D25ProbabilityAssessment((date(2026, 8, 3),), (), 0, 0, 0, 0, 2, 1, None, None),
        datetime(2026, 9, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )

    def publish(model):
        staging = tmp_path / "new-d25"
        staging.mkdir()
        for name, payload in original.items():
            (staging / name).write_bytes(payload)
        if model is not None:
            StageD25Probability(staging, model)
        PublishStrategyModelDirectory(root, Strategy.D25, staging)
        if staging.exists():
            shutil.rmtree(staging)

    head = root / "d25"
    backup = tmp_path / (".v3.d25.replaced." + "1" * 32)
    for unrelated in (
        replace(artifact.binding, input_hash="b" * 64),
        replace(artifact.binding, utility_metadata_hash="b" * 64),
    ):
        publish(replace(artifact, binding=unrelated))
        head.rename(backup)
        with pytest.raises(ValueError, match="d25_probability_publication_identity_conflict"):
            RecoverProfileBundles(root, profile)
        assert not head.exists()
        backup.rename(head)
    publish(artifact)
    head.rename(backup)
    RecoverProfileBundles(root, profile)
    reads = []
    def read(path, *, maximum_bytes):
        reads.append(path.name)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(model_document, "ReadRegularFile", read)
    loaded = LoadD25ScoringProfile(tmp_path, "v3", target)
    assert reads == ["model.json", "metadata.json"]
    assert ReadPublishedProfileIdentities(root, profile, cancel_requested=lambda: False) == loaded.publications
    with monkeypatch.context() as scope:
        scope.setattr("trader.training.infra.d25.artifact.LaneTrainingImplementationIdentity", lambda *_args: "f" * 64)
        with pytest.raises(ValueError, match="artifact_contract_mismatch"):
            LoadD25ScoringProfile(tmp_path, "v3", target)
    def new_state(publications):
        return PublishedTrainingState(
            tmp_path / "history", tmp_path, publications, owned_profile="v3", d25_only=True,
            prediction_targets=LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path),
            tomorrow_settings=LoadTomorrowFitSettings(RuntimeSettingsFixture().project_root, "v3"),
            maintenance_path=tmp_path / "maintenance.sqlite3", load_expectation=HistoryTrainingExpectationFixture,
            wall_clock=lambda: datetime(2026, 11, 25, tzinfo=ZoneInfo("Asia/Shanghai")), sqlite_policy=SQLitePolicyFixture(),
        )

    state = new_state(loaded.publications)
    state.initialize()
    initial = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert initial.disk == initial.loaded and not initial.restart_required
    publish(replace(artifact, calibration=replace(artifact.calibration, intercept=0.2)))
    state.observe_publication(lambda: False)
    updated = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert updated.loaded == initial.loaded and updated.disk != initial.disk and updated.restart_required
    assert updated.disk == LoadD25ScoringProfile(tmp_path, "v3", target).publications[0]
    other_target = PredictionTarget(Strategy.D25, 200)
    publish(replace(artifact, binding=replace(artifact.binding, target=other_target)))
    state.observe_publication(lambda: False)
    mismatch = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert mismatch.disk is None and mismatch.loaded == initial.loaded and mismatch.restart_required
    assert mismatch.publication_observation_failure == "d25_probability_target_mismatch"
    state.refresh()
    mismatch = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert mismatch.disk is None and mismatch.restart_required
    assert mismatch.publication_observation_failure == "d25_probability_target_mismatch"
    with pytest.raises(ValueError, match="artifact_contract_mismatch"):
        LoadD25ScoringProfile(tmp_path, "v3", target)
    restarted = new_state(())
    restarted.initialize()
    unavailable = next(item for item in restarted.status() if item.owned and item.strategy is Strategy.D25)
    assert unavailable.loaded is None and unavailable.disk is None and not unavailable.restart_required
    assert unavailable.publication_observation_failure == "d25_probability_target_mismatch"
    publish(artifact)
    state.observe_publication(lambda: False)
    restored = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert restored.disk == initial.disk and restored.publication_observation_failure is None
    publish(None)
    state.observe_publication(lambda: False)
    missing = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert missing.disk is None and missing.loaded == initial.loaded and missing.restart_required
    (root / "d25").rename(tmp_path / "withdrawn")
    state.observe_publication(lambda: False)
    withdrawn = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert withdrawn.disk is None and withdrawn.loaded == initial.loaded and withdrawn.restart_required
    assert withdrawn.publication_observation_failure is None


def test_tomorrow_observation_uses_the_loaded_target_and_keeps_startup_model(tmp_path, monkeypatch):
    from trader.training.infra.tomorrow.artifact import (
        LoadTomorrowProbabilityModel, PublishTomorrowProbabilityModel,
    )
    from tests.helpers.training.tomorrow_probability import TomorrowV3ArtifactFixture
    from pathlib import Path

    target = PredictionTarget(Strategy.TOMORROW, 500)
    project = Path(__file__).resolve().parents[4]
    artifact = TomorrowV3ArtifactFixture(project)
    PublishTomorrowProbabilityModel(tmp_path, artifact)
    loaded = LoadTomorrowProbabilityModel(tmp_path, "v3", target, project_root=project)
    assert loaded is not None
    with monkeypatch.context() as scope:
        scope.setattr("trader.training.infra.tomorrow.settings.LaneTrainingImplementationIdentity", lambda *_args: "f" * 64)
        with pytest.raises(ValueError, match="training_contract_mismatch"):
            LoadTomorrowProbabilityModel(tmp_path, "v3", target, project_root=project)
    state = PublishedTrainingState(
        tmp_path / "history", tmp_path, (loaded.publication,), owned_profile="v3", d25_only=True,
        prediction_targets=LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path),
        tomorrow_settings=LoadTomorrowFitSettings(project, "v3"),
        maintenance_path=tmp_path / "maintenance.sqlite3",
        load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: datetime(2026, 11, 25, tzinfo=ZoneInfo("Asia/Shanghai")), sqlite_policy=SQLitePolicyFixture(),
    )
    state.initialize()
    def head():
        return next(item for item in state.status() if item.owned and item.strategy is Strategy.TOMORROW)
    assert head().loaded == head().disk == loaded.publication and not head().restart_required
    with ProfilePublicationLock(tmp_path / "v3"):
        state.observe_publication(lambda: False)
    assert head().disk == loaded.publication and head().publication_observation_failure == "publication_busy"
    assert not head().restart_required
    def metadata_only(path, *, maximum_bytes):
        assert path.name == "metadata.json"
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr("trader.training.infra.tomorrow.artifact.ReadRegularFile", metadata_only)
    changed = PublishTomorrowProbabilityModel(
        tmp_path, replace(artifact, calibration_evidence=replace(artifact.calibration_evidence, intercept=0.1)),
    )
    with monkeypatch.context() as observation:
        observation.setattr(
            "trader.training.infra.tomorrow.settings.LaneTrainingImplementationIdentity",
            lambda *_args: pytest.fail("a metadata poll must use the contract fixed at startup"),
        )
        state.observe_publication(lambda: False)
    assert head().loaded == loaded.publication and head().disk.model_hash == changed and head().restart_required
    with ProfilePublicationLock(tmp_path / "v3"):
        state.observe_publication(lambda: False)
    assert head().disk.model_hash == changed and head().publication_observation_failure == "publication_busy"
    assert not head().restart_required
    settings = LoadTomorrowFitSettings(project, "v3")
    stale = replace(settings, fit_dates=settings.fit_dates + 1)
    PublishTomorrowProbabilityModel(tmp_path, replace(
        artifact, fit_settings_hash=stale.fitting_identity, training_contract_hash=stale.identity,
    ))
    state.observe_publication(lambda: False)
    assert head().loaded == loaded.publication and head().disk is None
    assert head().publication_observation_failure == "tomorrow_probability_training_contract_mismatch"
    assert not head().restart_required
    state.refresh()
    assert head().disk is None and not head().restart_required
    PublishTomorrowProbabilityModel(tmp_path, artifact)
    state.observe_publication(lambda: False)
    assert head().disk == loaded.publication and head().publication_observation_failure is None
    PublishTomorrowProbabilityModel(tmp_path, replace(artifact, target=PredictionTarget(Strategy.TOMORROW, 600)))
    state.observe_publication(lambda: False)
    assert head().disk is None and head().restart_required
    assert head().failure == "tomorrow_probability_model_unavailable"


@pytest.mark.parametrize("change", ["rewrite", "replace", "symlink", "extra_file", "cancel"])
def test_cached_publication_metadata_reuses_validation_and_rejects_changed_files(tmp_path, monkeypatch, change):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    cache = BoundedLruCache[object](RuntimeSettingsFixture().market_data.cache_policy)
    reads = []
    observed_at = datetime.now(ZoneInfo("Asia/Shanghai"))

    def read_metadata(path, *, maximum_bytes):
        reads.append(path)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(bundle_snapshot, "ReadRegularFile", read_metadata)

    def observe(cancelled=lambda: False):
        return ReadPublishedProfileIdentities(
            tmp_path / "v3", V3_TRAINING_PROFILE, cancel_requested=cancelled,
            metadata_cache=cache, observed_at=observed_at,
        )

    expected = observe()
    assert observe() == expected
    assert len(reads) == 2
    path = tmp_path / "v3/tomorrow/metadata.json"
    if change == "cancel":
        with pytest.raises(InterruptedError):
            observe(lambda: True)
        assert len(reads) == 2
        return
    if change == "extra_file":
        (path.parent / "unexpected.json").write_text("{}", encoding="utf-8")
    elif change == "symlink":
        target = tmp_path / "saved.json"
        path.rename(target)
        path.symlink_to(target)
    else:
        previous = path.stat()
        document = path.read_text(encoding="utf-8")
        # Same size and restored mtime still change ctime or inode.
        corrupt = document.replace('"v3"', '"xx"', 1)
        assert corrupt != document and len(corrupt) == len(document)
        if change == "replace":
            replacement = path.with_name("replacement.json")
            replacement.write_text(corrupt, encoding="utf-8")
            replacement.replace(path)
        else:
            path.write_text(corrupt, encoding="utf-8")
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    with pytest.raises(ValueError):
        observe()
    cache.stop()


def test_metadata_mutation_during_validation_is_not_cached(tmp_path, monkeypatch):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    cache = BoundedLruCache[object](RuntimeSettingsFixture().market_data.cache_policy)
    original = bundle_snapshot.DecodeHeadPublicationIdentity

    def mutate(document, strategy, profile):
        result = original(document, strategy, profile)
        path = tmp_path / "v3" / strategy.value / "metadata.json"
        path.write_text("{}", encoding="utf-8")
        return result

    monkeypatch.setattr(bundle_snapshot, "DecodeHeadPublicationIdentity", mutate)
    with pytest.raises(ModelBundleContractError, match="changed while"):
        ReadPublishedProfileIdentities(
            tmp_path / "v3", V3_TRAINING_PROFILE, cancel_requested=lambda: False,
            metadata_cache=cache, observed_at=datetime.now(ZoneInfo("Asia/Shanghai")),
        )
    assert cache.status().datasets.get("model_publication_metadata", {})["published_models"].entries == 0
    cache.stop()


def test_cached_metadata_still_rejects_a_different_requested_head(tmp_path):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    cache = BoundedLruCache[object](RuntimeSettingsFixture().market_data.cache_policy)
    options = {"metadata_cache": cache, "observed_at": datetime.now(ZoneInfo("Asia/Shanghai")),
               "cancel_requested": lambda: False}
    path = tmp_path / "v3/tomorrow"
    bundle_snapshot.ReadPublishedHeadIdentity(path, Strategy.TOMORROW, V3_TRAINING_PROFILE, **options)
    with pytest.raises(ModelBundleContractError):
        bundle_snapshot.ReadPublishedHeadIdentity(path, Strategy.D25, V3_TRAINING_PROFILE, **options)
    cache.stop()


@pytest.mark.parametrize("resign", [False, True])
def test_standard_observation_rejects_tampered_or_resigned_wrong_contract(tmp_path, resign):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    path = tmp_path / "v3/tomorrow/metadata.json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["model_id"] = "wrong-head"
    if resign:
        metadata.pop("content_hash")
        metadata["content_hash"] = ContentHash(metadata)
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ModelBundleContractError if resign else ModelBundleIntegrityError):
        ReadPublishedProfileIdentities(tmp_path / "v3", V3_TRAINING_PROFILE, cancel_requested=lambda: False)


@pytest.mark.parametrize("unsafe", ["size", "symlink"])
def test_observation_rejects_nonregular_or_oversized_metadata_before_decoding(tmp_path, unsafe):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    path = tmp_path / "v3/tomorrow/metadata.json"
    if unsafe == "size":
        with path.open("wb") as stream:
            stream.seek(8 * 1024 * 1024)
            stream.write(b" ")
    else:
        target = tmp_path / "saved-metadata.json"
        path.rename(target)
        path.symlink_to(target)
    with pytest.raises(ValueError, match="regular_file"):
        ReadPublishedProfileIdentities(tmp_path / "v3", V3_TRAINING_PROFILE, cancel_requested=lambda: False)


def test_publication_observation_lock_wait_is_bounded_and_cancellable(tmp_path):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    profile_root = tmp_path / "v3"
    with ProfilePublicationLock(profile_root):
        with pytest.raises(ProfilePublicationBusyError):
            ReadPublishedProfileIdentities(
                profile_root, V3_TRAINING_PROFILE, cancel_requested=lambda: False, timeout_seconds=0.01,
            )
        checks = 0

        def cancelled():
            nonlocal checks
            checks += 1
            return checks >= 3

        with pytest.raises(InterruptedError, match="observation_cancelled"):
            ReadPublishedProfileIdentities(
                profile_root, V3_TRAINING_PROFILE, cancel_requested=cancelled,
            )
    assert checks == 3


def _v1_pair() -> LearnedRankFinalPair:
    calendar = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(300))
    settings = V1TrainingSettingsFixture(
        fit_dates=2, early_stopping_dates=1, calibration_dates=1, validation_dates=1,
    )
    industry = CurrentIndustrySnapshotFixture(("600001",))
    width = len(LEARNED_RANK_FEATURE_IDS)
    metrics = LearnedRankPredictionMetrics(1, 1, 1, 1, 1, 0.1, 0.1, 0.0, 0.5)

    def head(strategy):
        maturity = 1 if strategy is Strategy.TOMORROW else 5
        split = BuildLearnedRankDateSplit(calendar, settings, maturity_sessions=maturity)
        diagnostic = LearnedRankHead(
            strategy,
            LearnedRankContractHash(settings),
            split,
            (0.0,) * width,
            (1.0,) * width,
            (0.0,) * width,
            0.0,
            0.0,
            1.0,
            "fixture-native-model-never-instantiated",
            1,
            1,
            1,
            1,
            (industry.members[0].reference.industry_id,),
            metrics,
        )
        return LearnedRankFinalHead(
            strategy,
            LearnedRankFinalContractHash(settings),
            split,
            diagnostic.transformer_means,
            diagnostic.transformer_scales,
            diagnostic.ridge_coefficients,
            diagnostic.ridge_intercept,
            diagnostic.calibration_intercept,
            diagnostic.calibration_slope,
            diagnostic.rank_model,
            diagnostic.rank_iterations,
            diagnostic.training_rows,
            diagnostic.early_stopping_rows,
            diagnostic.calibration_rows,
            diagnostic.industries,
            diagnostic.validation,
            BuildFinalFitDatePlan(
                calendar, source_cutoff=calendar[-1], fit_sessions=settings.fit_dates, maturity_sessions=maturity,
            ),
            diagnostic,
        )

    heads = (head(Strategy.TOMORROW), head(Strategy.D25))
    arguments = (
        BuildTrainingInputHash("a" * 64, industry.content_hash),
        "b" * 64,
        BaoStockCalendar(calendar).content_hash,
        calendar[-1],
        settings,
        heads,
        "c" * 64,
    )
    return LearnedRankFinalPair(*arguments, calendar, price_snapshot_hash="a" * 64, industry_snapshot=industry)


def test_v1_metadata_observation_keeps_its_actual_loaded_identity_without_native_models(tmp_path, monkeypatch):
    from trader.training.infra.d25 import model_document
    monkeypatch.setattr(v1_models, "LearnedRankPredictor", lambda head: None)
    v1_models.PublishLearnedRankPair(tmp_path, _v1_pair())
    expected = v1_models.LoadV1ScoringProfile(tmp_path).publications
    reads = []

    def metadata_only(path, *, maximum_bytes):
        assert path.name == "metadata.json"
        assert maximum_bytes == (D25_MAXIMUM_METADATA_BYTES if path.parent.name == "d25" else 8 * 1024**2)
        reads.append(path)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(v1_models, "ReadRegularFile", metadata_only)
    monkeypatch.setattr(model_document, "ReadRegularFile", metadata_only)
    monkeypatch.setattr(v1_models, "ReadLearnedRankPair", lambda *args: pytest.fail("no V1 model pair loading"))
    monkeypatch.setattr(v1_models, "LearnedRankPredictor", lambda head: pytest.fail("no V1 native predictors"))
    actual = v1_models.ReadV1PublicationIdentities(tmp_path, cancel_requested=lambda: False)
    assert actual == expected
    assert reads == [tmp_path / "v1/tomorrow/metadata.json", tmp_path / "v1/d25/metadata.json"]


def test_v1_current_nested_diagnostics_load_but_retired_top_level_never_loads_or_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(v1_models, "LearnedRankPredictor", lambda head: None)
    pair = _v1_pair()
    v1_models.PublishLearnedRankPair(tmp_path, pair)
    loaded = v1_models.ReadLearnedRankPair(tmp_path)
    assert loaded == pair
    assert all(type(head.diagnostic) is LearnedRankHead for head in loaded.heads)
    assert v1_models.ReadV1PublicationIdentities(tmp_path, cancel_requested=lambda: False) == (
        v1_models.LoadV1ScoringProfile(tmp_path).publications
    )
    # Keep legitimate nested diagnostic payloads intact while retiring only the envelope.
    for strategy in ("tomorrow", "d25"):
        directory = tmp_path / "v1" / strategy
        document = json.loads((directory / "model.json").read_text(encoding="utf-8"))
        model = document["utility"] if strategy == "d25" else document
        metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        model["schema_version"] = "learned_rank_head_model"
        model.pop("content_hash")
        model["content_hash"] = ContentHash(model)
        metadata.update(schema_version="learned_rank_head_metadata", model_hash=model["content_hash"])
        metadata.pop("content_hash")
        metadata["content_hash"] = ContentHash(metadata)
        (directory / "model.json").write_text(json.dumps(document), encoding="utf-8")
        (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    for read in (
        lambda: v1_models.ReadLearnedRankPair(tmp_path),
        lambda: v1_models.ReadV1PublicationIdentities(tmp_path, cancel_requested=lambda: False),
        lambda: v1_models.LoadV1ScoringProfile(tmp_path),
    ):
        with pytest.raises(ModelBundleContractError, match="identity"):
            read()
    previous = tmp_path / (".v1.previous." + "a" * 32)
    (tmp_path / "v1").rename(previous)
    before = {path.relative_to(previous): path.read_bytes() for path in previous.rglob("*.json")}
    with pytest.raises(ModelBundleContractError, match="identity"):
        v1_models.RecoverLearnedRankPublication(tmp_path)
    assert not (tmp_path / "v1").exists()
    assert {path.relative_to(previous): path.read_bytes() for path in previous.rglob("*.json")} == before


def test_v1_observation_rejects_self_hash_conflicts_and_pre_cancelled_read(tmp_path, monkeypatch):
    monkeypatch.setattr(v1_models, "LearnedRankPredictor", lambda head: None)
    v1_models.PublishLearnedRankPair(tmp_path, _v1_pair())
    path = tmp_path / "v1/tomorrow/metadata.json"
    metadata = json.loads(path.read_text(encoding="utf-8"))
    metadata["head_content_hash"] = "f" * 64
    path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ModelBundleIntegrityError):
        v1_models.ReadV1PublicationIdentities(tmp_path, cancel_requested=lambda: False)
    monkeypatch.setattr(v1_models, "ReadRegularFile", lambda *args, **kwargs: pytest.fail("no cancelled read"))
    with pytest.raises(InterruptedError):
        v1_models.ReadV1PublicationIdentities(tmp_path, cancel_requested=lambda: True)


@pytest.mark.parametrize("initial_busy", [False, True])
def test_model_observation_updates_restart_hint_and_preserves_loaded_identity_on_busy(tmp_path, monkeypatch, initial_busy):
    _publish_profile(tmp_path, V3_TRAINING_PROFILE)
    loaded = LoadDiagnosticScoringProfile("v3", training_root=tmp_path).publications
    state = PublishedTrainingState(
        tmp_path / "history", tmp_path, loaded, owned_profile="v3",
        maintenance_path=tmp_path / "maintenance.sqlite3",
        load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai")),
        sqlite_policy=SQLitePolicyFixture(),
    )
    if initial_busy:
        with ProfilePublicationLock(tmp_path / "v3"):
            state.initialize()
        assert all(item.disk is None and item.failure == "publication_busy"
                   for item in state.status() if item.profile_id == "v3")
    else:
        state.initialize()
    assert not any(item.restart_required for item in state.status())
    changed = tuple(replace(item, metadata_hash="f" * 64) for item in loaded)

    def observe(root, profile, **kwargs):
        return changed if profile.profile_id == "v3" else ()

    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadPublishedProfileIdentities", observe)
    state.observe_publication(lambda: False)
    heads = tuple(item for item in state.status() if item.profile_id == "v3")
    assert tuple(item.loaded for item in heads) == loaded
    assert tuple(item.disk for item in heads) == changed
    assert all(item.restart_required for item in heads)

    def busy(*args, **kwargs):
        raise ProfilePublicationBusyError("publication busy")

    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadPublishedProfileIdentities", busy)
    state.observe_publication(lambda: False)
    heads = tuple(item for item in state.status() if item.profile_id == "v3")
    assert tuple(item.disk for item in heads) == changed
    assert all(item.restart_required and item.publication_observation_failure for item in heads)
    state.observe_publication(lambda: True)
    assert tuple(item for item in state.status() if item.profile_id == "v3") == heads


def test_startup_maintenance_cancels_between_profiles_without_publishing_partial_status(tmp_path, monkeypatch):
    from trader.training.infra.history import history_training_due

    cancelled = [False]
    inspected = []

    class Control:
        def load_published_state(self):
            return None

    def inspect(root, profile):
        inspected.append(profile.profile_id)
        cancelled[0] = True
        return (), None

    monkeypatch.setattr(history_training_due, "HistoryControlIndex", lambda *a, **k: Control())
    monkeypatch.setattr(history_training_due, "_inspect_profile", inspect)
    state = PublishedTrainingState(
        tmp_path / "history", tmp_path / "models", (), maintenance_path=tmp_path / "maintenance.sqlite3",
        owned_profile="v5", load_expectation=lambda *args: pytest.fail("maintenance continued after cancel"),
        wall_clock=lambda: datetime.now(ZoneInfo("Asia/Shanghai")), sqlite_policy=SQLitePolicyFixture(),
    )
    before = state.status()
    state.initialize(lambda: cancelled[0])
    assert inspected == ["v2"] and state.status() == before
    state.initialize(lambda: True)
    assert inspected == ["v2"]
