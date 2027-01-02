"""Publication observation reads declared metadata identities without opening numerical payloads."""

import os
from dataclasses import replace
from datetime import datetime
from threading import Event
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.history_training_due import BindDiagnosticRun, HistoryTrainingExpectationFixture
from tests.helpers.training.profiles.v3.profile import D25_TARGET, TreeModelFixture, _publish_profile
from trader.infra.regular_file import ReadRegularFile
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets, ProfilePredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.profile_training import HeadTrainingResult, TrainingRunResult
from trader.training.application.selected_training import SelectedTrainingOutcome
from trader.training.domain.model_publication import TrainingAttempt
from trader.training.infra.d25 import model_document
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import (
    D25ProbabilityModelInvalidError,
    LoadD25ScoringProfile,
    PublishD25Probability,
    ReadD25Metadata,
)
from trader.training.infra.history.history_training_due import PublishedTrainingState
from trader.training.infra.history.profile_inspection import StartupProfileInspections
from trader.training.infra.model_bundles.delivery import DeliverTrainingModels
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError, ProfilePublicationLock
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.training_attempts import WriteTrainingAttempt


def test_single_d25_delivery_keeps_other_models_and_attempts_local(tmp_path):
    share, local = tmp_path / "share", tmp_path / "train"
    target = ProfilePredictionTargets(PredictionTarget(Strategy.TOMORROW, 500), D25_TARGET)
    targets = PredictionTargets(target, target, target, target)

    def publish(profile_id):
        model = TreeModelFixture(StandardD25Profile(profile_id))
        identity = PublishD25Probability(local, model)
        head = HeadTrainingResult(
            Strategy.D25, "engineering_ready", "complete_manifest", None, model.binding.input_hash,
            1, 1, "c" * 64, identity, 1, 12, 40, (), probability=model.receipt(identity),
        )
        result = TrainingRunResult(None, model.binding.input_hash, 0, (head,))
        return SelectedTrainingOutcome(profile_id, result)

    def deliver(outcome):
        return DeliverTrainingModels(share, local, tmp_path, targets, cancelled=lambda: False, d25=(outcome,))

    v2, v3 = publish("v2"), publish("v3")
    assert deliver(v2)
    assert not deliver(v2)
    assert ReadD25Metadata(share / "models", "v3", cancel_requested=lambda: False) is None
    assert set(deliver(v3)) == {"models/v3/d25/model.json", "models/v3/d25/metadata.json", "manifest.json"}
    for outcome in (v2, v3):
        published = LoadD25ScoringProfile(share / "models", outcome.profile, D25_TARGET)
        assert published.publications[0].model_hash == outcome.result.heads[0].model_hash
    now = datetime(2026, 8, 12, tzinfo=ZoneInfo("Asia/Shanghai"))
    attempt = TrainingAttempt(now, None, "trained", None)
    WriteTrainingAttempt(local, "v3", Strategy.D25, attempt)
    state = PublishedTrainingState(
        tmp_path / "history", share / "models", published.publications, maintenance_path=local / "maintenance.sqlite3",
        owned_profile="v3", load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: now, sqlite_policy=SQLitePolicyFixture(), startup_inspections=StartupProfileInspections(),
    )
    state.refresh()
    status = next(item for item in state.status() if item.owned)
    assert status.latest_attempt == attempt and status.disk == published.publications[0]
    assert not tuple(share.rglob("*.lock"))
    payload = share / "models/v3/d25/model.json"
    payload.write_bytes(b"!" + payload.read_bytes()[1:])
    with pytest.raises(D25ProbabilityModelInvalidError):
        LoadD25ScoringProfile(share / "models", "v3", D25_TARGET)


@pytest.mark.skipif(os.name != "posix", reason="sharing requires POSIX change-time semantics")
def test_shared_startup_inspects_one_generation_once_and_rechecks_changed_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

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
    assert reads == ["metadata.json"]
    model = root / "d25" / "metadata.json"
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


@pytest.mark.parametrize("unsafe", ("size", "link", "extra", "cancel"))
def test_observation_rejects_unowned_entries_or_oversized_metadata_and_respects_cancellation(tmp_path, unsafe):
    _publish_profile(tmp_path, StandardD25Profile("v3"))
    path = tmp_path / "v3/d25/metadata.json"
    if unsafe == "size":
        with path.open("wb") as file:
            file.truncate(32 * 1024**2 + 1)
    elif unsafe == "link":
        path.rename(tmp_path / "elsewhere")
        path.symlink_to(tmp_path / "elsewhere")
    elif unsafe == "extra":
        (path.parent / "extra").touch()
    with pytest.raises(InterruptedError if unsafe == "cancel" else D25ProbabilityModelInvalidError):
        ReadD25Metadata(tmp_path, "v3", cancel_requested=lambda: unsafe == "cancel")


def test_publication_observation_lock_wait_is_bounded_and_cancellable(tmp_path):
    with ProfilePublicationLock(tmp_path / "v3"):
        with pytest.raises(ProfilePublicationBusyError):
            ReadD25Metadata(tmp_path, "v3", cancel_requested=lambda: False)
        calls = []

        def cancel():
            calls.append(1)
            return len(calls) > 2

        with pytest.raises(InterruptedError):
            ReadD25Metadata(tmp_path, "v3", cancel_requested=cancel)


def test_production_observation_tracks_probability_changes_and_absence_without_reloading(tmp_path, monkeypatch):
    profile = StandardD25Profile("v3")
    root = tmp_path / "v3"
    target = D25_TARGET
    initial_model = TreeModelFixture(profile)

    def publish(model):
        PublishD25Probability(tmp_path, model)

    publish(initial_model)
    reads = []

    def read(path, *, maximum_bytes):
        reads.append(path.name)
        return ReadRegularFile(path, maximum_bytes=maximum_bytes)

    monkeypatch.setattr(model_document, "ReadRegularFile", read)
    loaded = LoadD25ScoringProfile(tmp_path, "v3", target)
    assert sorted(reads) == ["metadata.json", "model.json"]
    reads.clear()
    assert ReadD25Metadata(tmp_path, "v3", cancel_requested=lambda: False) == (initial_model.binding, loaded.publications[0])
    assert reads == ["metadata.json"]

    def new_state(publications):
        return PublishedTrainingState(
            tmp_path / "history", tmp_path, publications, owned_profile="v3",
            prediction_targets=LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path),
            tomorrow_settings=LoadTomorrowFitSettings(RuntimeSettingsFixture().project_root, "v3"),
            maintenance_path=tmp_path / "maintenance.sqlite3", load_expectation=HistoryTrainingExpectationFixture,
            wall_clock=lambda: datetime(2026, 11, 25, tzinfo=ZoneInfo("Asia/Shanghai")), sqlite_policy=SQLitePolicyFixture(),
        )

    state = new_state(loaded.publications)
    state.initialize()
    initial = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert initial.disk == initial.loaded and not initial.restart_required
    with monkeypatch.context() as scope:
        scope.setattr("trader.training.infra.d25.probability_model.LaneTrainingImplementationIdentity", lambda *_args: "f" * 64)
        with pytest.raises(D25ProbabilityModelInvalidError, match="retrain_required"):
            LoadD25ScoringProfile(tmp_path, "v3", target)
        restarted = new_state(())
        restarted.initialize()
        invalid = next(item for item in restarted.status() if item.owned and item.strategy is Strategy.D25)
        assert invalid.disk is invalid.loaded is None and not invalid.restart_required
        assert invalid.publication_observation_failure == "model_observation:D25ProbabilityModelInvalidError"
        for update in (lambda: state.observe_publication(lambda: False), state.refresh):
            update()
            failed = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
            assert failed.publication_observation_failure == invalid.publication_observation_failure
            assert failed.disk == failed.loaded == initial.loaded and not failed.restart_required
    restarted.observe_publication(lambda: False)
    restored_disk = next(item for item in restarted.status() if item.owned and item.strategy is Strategy.D25)
    assert restored_disk.disk == initial.disk and restored_disk.loaded is None and restored_disk.restart_required
    assert restored_disk.publication_observation_failure is None
    publish(replace(initial_model, calibration=replace(initial_model.calibration, intercept=0.2)))
    state.observe_publication(lambda: False)
    updated = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert updated.loaded == initial.loaded and updated.disk != initial.disk and updated.restart_required
    assert updated.disk == LoadD25ScoringProfile(tmp_path, "v3", target).publications[0]
    with ProfilePublicationLock(root):
        state.refresh()
    busy = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert busy.publication_observation_failure == "publication_busy" and not busy.restart_required
    assert busy.disk == updated.disk and busy.loaded == initial.loaded
    other_target = PredictionTarget(Strategy.D25, 200)
    publish(replace(initial_model, binding=BindDiagnosticRun("v3", replace(initial_model.binding, target=other_target))))
    state.observe_publication(lambda: False)
    mismatch = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert mismatch.disk is None and mismatch.loaded == initial.loaded and mismatch.restart_required
    assert mismatch.publication_observation_failure == "d25_probability_target_mismatch"
    state.refresh()
    mismatch = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert mismatch.disk is None and mismatch.restart_required
    assert mismatch.publication_observation_failure == "d25_probability_target_mismatch"
    with pytest.raises(D25ProbabilityModelInvalidError, match="target_mismatch"):
        LoadD25ScoringProfile(tmp_path, "v3", target)
    restarted = new_state(())
    restarted.initialize()
    unavailable = next(item for item in restarted.status() if item.owned and item.strategy is Strategy.D25)
    assert unavailable.loaded is None and unavailable.disk is None and not unavailable.restart_required
    assert unavailable.publication_observation_failure == "d25_probability_target_mismatch"
    publish(initial_model)
    state.observe_publication(lambda: False)
    restored = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert restored.disk == initial.disk and restored.publication_observation_failure is None
    (root / "d25").rename(tmp_path / "withdrawn")
    state.observe_publication(lambda: False)
    withdrawn = next(item for item in state.status() if item.owned and item.strategy is Strategy.D25)
    assert withdrawn.disk is None and withdrawn.loaded == initial.loaded and withdrawn.restart_required
    assert withdrawn.publication_observation_failure is None


def test_tomorrow_observation_uses_the_loaded_target_and_keeps_startup_model(tmp_path, monkeypatch):
    from pathlib import Path

    from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
    from trader.training.infra.tomorrow.probability_model import (
        LoadTomorrowProbabilityModel,
        PublishTomorrowProbabilityModel,
    )

    target = PredictionTarget(Strategy.TOMORROW, 500)
    project = Path(__file__).resolve().parents[4]
    initial_model = TomorrowV3ModelFixture(project)
    PublishTomorrowProbabilityModel(tmp_path, initial_model)
    loaded = LoadTomorrowProbabilityModel(tmp_path, "v3", target, project_root=project)
    assert loaded is not None
    with monkeypatch.context() as scope:
        scope.setattr("trader.training.infra.tomorrow.settings.LaneTrainingImplementationIdentity", lambda *_args: "f" * 64)
        with pytest.raises(ValueError, match="training_contract_mismatch"):
            LoadTomorrowProbabilityModel(tmp_path, "v3", target, project_root=project)
    state = PublishedTrainingState(
        tmp_path / "history", tmp_path, (loaded.publication,), owned_profile="v3",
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

    monkeypatch.setattr("trader.training.infra.tomorrow.probability_model.ReadRegularFile", metadata_only)
    changed = PublishTomorrowProbabilityModel(
        tmp_path, replace(initial_model, calibration_evidence=replace(initial_model.calibration_evidence, intercept=0.1)),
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
    busy = head()
    with ProfilePublicationLock(tmp_path / "v3"):
        state.refresh()
    assert head() == busy
    settings = LoadTomorrowFitSettings(project, "v3")
    stale = replace(settings, fit_dates=settings.fit_dates + 1)
    PublishTomorrowProbabilityModel(tmp_path, replace(
        initial_model, fit_settings_hash=stale.fitting_identity, training_contract_hash=stale.identity,
    ))
    state.observe_publication(lambda: False)
    assert head().loaded == loaded.publication and head().disk is None
    assert head().publication_observation_failure == "tomorrow_probability_training_contract_mismatch"
    assert not head().restart_required
    state.refresh()
    assert head().disk is None and not head().restart_required
    PublishTomorrowProbabilityModel(tmp_path, initial_model)
    state.observe_publication(lambda: False)
    assert head().disk == loaded.publication and head().publication_observation_failure is None
    PublishTomorrowProbabilityModel(tmp_path, replace(initial_model, target=PredictionTarget(Strategy.TOMORROW, 600)))
    state.observe_publication(lambda: False)
    assert head().disk is None and head().restart_required
    assert head().failure == "tomorrow_probability_model_unavailable"


@pytest.mark.parametrize("initial_busy", [False, True])
def test_model_observation_updates_restart_hint_and_preserves_loaded_identity_on_busy(tmp_path, monkeypatch, initial_busy):
    _publish_profile(tmp_path, StandardD25Profile("v3"))
    loaded = LoadD25ScoringProfile(tmp_path, "v3", D25_TARGET).publications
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
        assert all(item.disk is None and item.failure == item.publication_observation_failure == "publication_busy"
                   for item in state.status() if item.profile_id == "v3")
    else:
        state.initialize()
    assert not any(item.restart_required for item in state.status())
    changed = tuple(replace(item, metadata_hash="f" * 64) for item in loaded)

    def observe(root, profile, **kwargs):
        return (TreeModelFixture(StandardD25Profile("v3")).binding, changed[0]) if profile == "v3" else None

    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadD25Metadata", observe)
    state.observe_publication(lambda: False)
    heads = tuple(item for item in state.status() if item.profile_id == "v3")
    assert tuple(item.loaded for item in heads) == loaded
    assert tuple(item.disk for item in heads) == changed
    assert all(item.restart_required for item in heads)

    def busy(*args, **kwargs):
        raise ProfilePublicationBusyError("publication busy")

    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadD25Metadata", busy)
    state.observe_publication(lambda: False)
    heads = tuple(item for item in state.status() if item.profile_id == "v3")
    assert tuple(item.disk for item in heads) == changed
    assert all(not item.restart_required and item.publication_observation_failure == "publication_busy" for item in heads)
    state.observe_publication(lambda: True)
    assert tuple(item for item in state.status() if item.profile_id == "v3") == heads
    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadD25Metadata", lambda *a, **kw: None)
    state.observe_publication(lambda: False)
    withdrawn = tuple(item for item in state.status() if item.profile_id == "v3")
    assert tuple(item.loaded for item in withdrawn) == loaded
    assert all(item.disk is None and item.publication_observation_failure is None and item.restart_required
               for item in withdrawn)


def test_cancel_during_attempt_read_discards_the_entire_observation(tmp_path, monkeypatch):
    now = datetime(2026, 12, 29, tzinfo=ZoneInfo("Asia/Shanghai"))
    state = PublishedTrainingState(
        tmp_path / "history", tmp_path / "models", (), maintenance_path=tmp_path / "maintenance.sqlite3",
        owned_profile="v2", load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: now, sqlite_policy=SQLitePolicyFixture(),
    )
    cancelled = Event()
    attempt = TrainingAttempt(now, None, "failed", "sample_error")
    before = state.status()

    def read_attempt(*_args):
        cancelled.set()
        return attempt

    monkeypatch.setattr("trader.training.infra.history.history_training_due.ReadTrainingAttempt", read_attempt)
    state.observe_publication(cancelled.is_set)
    assert cancelled.is_set() and state.status() == before
    state.observe_publication(lambda: False)
    assert [item.latest_attempt for item in state.status() if item.owned] == [attempt]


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
