"""Completed-session input, admission, reuse and publication of the V1 D25 Logistic model."""

import shutil
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.profiles.v1.learned_rank_training import (
    D25_TARGET,
    _History,
    _settings,
)
from tests.helpers.training.profiles.v1.learned_rank_training import (
    reusable_model as reusable_model,
)
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.infra.process_lock import ProcessLock
from trader.recommendation.domain.market.v1.features import CalculateLearnedRankFeatures
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.v1.learned_rank import BuildLearnedRankDateSplit
from trader.training.entrypoints.profile_training import ProjectLearnedRankTrainingResult
from trader.training.infra.d25.probability_model import (
    LoadD25ScoringProfile,
    PublishD25Probability,
    ReadD25ProbabilityModel,
)
from trader.training.infra.d25.v1 import training as v1_training
from trader.training.infra.d25.v1.samples import (
    BuildLearnedRankSamples,
    LearnedRankMatrixRequest,
    LearnedRankSampleIndex,
)
from trader.training.infra.d25.v1.training import InspectV1Training, RunV1Training


def test_v1_retains_reusable_head_but_rejects_backup_before_collecting_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "models"
    destination = root / "v1/d25"
    backup = root / (".v1.d25.replaced." + "a" * 32)
    for directory in (destination, backup):
        directory.mkdir(parents=True)
        (directory / "model.json").write_bytes(directory.name.encode())
    receipt = Mock()
    read = Mock(return_value=receipt)
    monkeypatch.setattr(v1_training, "ReadD25ProbabilityReceipt", read)
    history = _History()
    reusable = InspectV1Training(history, root, _settings(), d25_target=D25_TARGET)
    assert reusable is not None and reusable.reused and reusable.probability is receipt
    read.return_value = None
    reason = "d25_probability_unresolved_strategy_backup"
    with pytest.raises(ValueError, match=reason):
        InspectV1Training(history, root, _settings(), d25_target=D25_TARGET)

    monkeypatch.setattr(v1_training, "TemporaryTrainingSamples", lambda *args: pytest.fail("opened samples"))
    read.side_effect = OSError("unreadable existing model")
    result = RunV1Training(
        lambda: history, root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
        d25_target=D25_TARGET,
    )
    assert result.status == "failed" and result.failure_reasons == (reason,)
    for directory in (destination, backup):
        assert (directory / "model.json").read_bytes() == directory.name.encode()


def test_matching_v1_model_reuses_without_scanning_fitting_or_republishing(tmp_path, monkeypatch, reusable_model):
    root, original = reusable_model
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    before = {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")}
    history = _History()
    monkeypatch.setattr(history, "iter_training_rows", lambda _dates: pytest.fail("cache hit scanned history"))
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.BuildLearnedRankSamples",
        lambda *args, **kwargs: pytest.fail("cache hit rebuilt samples"),
    )
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.FitV1D25Probability",
        lambda *args, **kwargs: pytest.fail("cache hit fitted model"),
    )
    result = RunV1Training(
        lambda: history,
        model_root,
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
    )
    assert result.reused and result.probability == original.probability and result.run_id == original.run_id
    assert not (tmp_path / "samples").exists()
    assert {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")} == before
    first, repeated = ProjectLearnedRankTrainingResult(original), ProjectLearnedRankTrainingResult(result)
    assert repeated["reused"] is True and repeated["heads"] == first["heads"]


@pytest.mark.parametrize(
    "changed",
    (
        "settings",
        "snapshot_hash",
        "industry_snapshot",
        "source_identity_hash",
        "calendar_hash",
        "input_descriptor_hash",
        "training_codes",
        "label_cutoff",
        "listing_intervals",
        "implementation",
        "dependency",
        "split",
        "missing",
        "corrupt",
        "legacy",
    ),
)
def test_v1_reuse_rejects_any_changed_identity_or_invalid_head(tmp_path, monkeypatch, reusable_model, changed):
    root, _ = reusable_model
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    history, settings = _History(), _settings()
    if changed == "settings":
        settings = replace(settings, l2_penalty=settings.l2_penalty + 1)
    elif changed in {"snapshot_hash", "source_identity_hash", "calendar_hash", "input_descriptor_hash"}:
        history.snapshot = replace(history.snapshot, **{changed: "e" * 64})
    elif changed == "training_codes":
        codes = history.codes[:-1]
        history.snapshot = replace(
            history.snapshot, training_codes=codes, industry_snapshot=history.snapshot.industry_snapshot.project(codes),
        )
    elif changed == "industry_snapshot":
        history.snapshot = replace(
            history.snapshot, industry_snapshot=CurrentIndustrySnapshotFixture(history.codes, sectors=(("C39", "计算机、通信和其他电子设备制造业"),)),
        )
    elif changed == "label_cutoff":
        history.snapshot = replace(history.snapshot, label_cutoff=history.dates[-3])
    elif changed == "listing_intervals":
        history.snapshot = replace(history.snapshot, listing_intervals=((history.codes[0], history.dates[0], None),))
    elif changed == "implementation":
        monkeypatch.setattr(
            "trader.training.infra.d25.v1.training.LaneTrainingImplementationIdentity", lambda *_args: "e" * 64
        )
    elif changed == "dependency":
        monkeypatch.setattr("trader.training.infra.d25.v1.training.version", lambda _name: "changed")
    elif changed == "split":
        settings = replace(settings, fit_dates=29)
    elif changed == "missing":
        (model_root / "v1/d25/model.json").unlink()
    elif changed == "corrupt":
        (model_root / "v1/d25/model.json").write_text("{}", encoding="utf-8")
    else:
        (model_root / "v1/d25/metadata.json").write_text('{"utility": {}, "probability_publication": null}')
    assert InspectV1Training(history, model_root, settings, d25_target=D25_TARGET) is None


def test_changed_target_gets_a_distinct_training_identity(tmp_path, reusable_model):
    source, previous = reusable_model
    root = tmp_path / "models"
    shutil.copytree(source, root)
    target = replace(D25_TARGET, threshold_bps=60)
    assert InspectV1Training(_History(), root, _settings(), d25_target=target) is None
    current = RunV1Training(
        _History, root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
        d25_target=target,
    )
    assert current.status == "engineering_ready" and not current.reused and previous.run_id != current.run_id
    assert LoadD25ScoringProfile(root, "v1", target).publications[0].training_run_hash == current.run_id


def test_v1_semantically_unchanged_industry_refresh_keeps_model_reusable(reusable_model):
    model_root, original = reusable_model
    history = _History()
    before = history.snapshot
    industry = before.industry_snapshot
    refreshed = replace(
        industry, observed_at=industry.observed_at + timedelta(days=1),
        refresh_after=industry.refresh_after + timedelta(days=1), publication_hash="e" * 64,
    )
    history.snapshot = replace(before, industry_snapshot=refreshed)
    assert history.snapshot.snapshot_hash == before.snapshot_hash
    assert history.snapshot.training_input_hash == before.training_input_hash
    reused = InspectV1Training(history, model_root, _settings(), d25_target=D25_TARGET)
    assert reused is not None and reused.reused and reused.probability == original.probability


def test_v1_cache_inspection_propagates_cancellation_and_publication_busy(tmp_path, reusable_model):
    root, _ = reusable_model
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(InterruptedError):
        InspectV1Training(_History(), model_root, _settings(), d25_target=D25_TARGET, cancel_requested=cancelled)
    with ProcessLock(model_root / ".v1.publication.lock"), pytest.raises(RuntimeError, match="publication_busy"):
        InspectV1Training(_History(), model_root, _settings(), d25_target=D25_TARGET)


def test_v1_reserves_shared_matrices_and_releases_memory_before_publishing(tmp_path, monkeypatch):
    import trader.training.infra.d25.v1.training as training

    leases = []
    reserved_leases = []

    class Budget:
        @contextmanager
        def reserve(self, required_bytes, heartbeat):
            heartbeat()
            assert not reserved_leases
            reserved_leases.append(required_bytes)
            leases.append(required_bytes)
            try:
                yield
            finally:
                reserved_leases.clear()

    original_fit, original_publish = training.FitV1D25Probability, training.PublishD25Probability

    def fit(*args, **kwargs):
        assert len(reserved_leases) == 1
        return original_fit(*args, **kwargs)

    def publish(*args, **kwargs):
        assert not reserved_leases
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(training, "FitV1D25Probability", fit)
    monkeypatch.setattr(training, "PublishD25Probability", publish)
    result = RunV1Training(
        _History,
        tmp_path / "models",
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(),
        memory_admission=Budget(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
    )
    assert result.status == "engineering_ready" and len(leases) == 1 and not reserved_leases
    assert leases == [sum(item.rows for item in result.coverage) * 512 + 256 * 1024**2]


def test_recent_split_matures_labels_and_never_overlaps_partitions() -> None:
    history = _History()
    split = BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=5)
    assert split.validation[-1] == history.dates[-6]
    assert split.feature_cutoff == history.dates[-7]
    for before, after in zip(
        (split.fitting, split.calibration),
        (split.calibration, split.validation),
        strict=True,
    ):
        assert history.dates.index(after[0]) - history.dates.index(before[-1]) == 6
    with pytest.raises(ValueError, match="calendar_insufficient"):
        BuildLearnedRankDateSplit(history.dates[:270], _settings(), maturity_sessions=5)

@pytest.mark.parametrize("reuse", (False, True))
def test_training_samples_use_prior_completed_sessions_and_explicit_missing_labels(tmp_path: Path, reuse: bool) -> None:
    from contextlib import ExitStack, closing

    history = _History()
    split = BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=5)
    with closing(LearnedRankSampleIndex(
        tmp_path / "samples.sqlite3", sqlite_policy=SQLitePolicyFixture(),
        sample_settings=replace(TrainingSampleSettingsFixture(), reuse_window_state=reuse),
    )) as index:
        counts = BuildLearnedRankSamples(
            history, (split,), index, history_sessions=_settings().history_sessions, d25_target=D25_TARGET
        )
        with ExitStack() as resources:
            matrix = index.read_matrices((LearnedRankMatrixRequest(split.fitting),), tmp_path / "matrix", resources)[0]
            sessions = _settings().history_sessions
            for day, code, features in zip(matrix.dates, matrix.codes, matrix.features, strict=True):
                position = history.dates.index(day)
                stock = history.codes.index(code)
                expected = CalculateLearnedRankFeatures(
                    tuple(history.point(i, stock) for i in range(position - sessions, position))
                )
                assert expected is not None
                assert tuple(x.hex() for x in features) == tuple(x.hex() for x in expected)
            assert counts.missing_d25 == 0 and set(matrix.targets) == {0.0, 1.0, 2.0}


@pytest.mark.parametrize("industry", ("银行", "J66货币金融服务", "capco:"))
def test_v1_training_samples_reject_legacy_industry_without_relabelling(tmp_path: Path, industry: str) -> None:
    from contextlib import closing

    class LegacyIndustryHistory(_History):
        def iter_training_rows(self, allowed_dates):
            for row in super().iter_training_rows(allowed_dates):
                yield replace(row, industry=industry)

    history = LegacyIndustryHistory()
    splits = (BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=5),)
    with closing(LearnedRankSampleIndex(
        tmp_path / "samples.sqlite3", sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )) as index:
        with pytest.raises(ValueError, match="learned_rank_industry_classification_invalid"):
            BuildLearnedRankSamples(history, splits, index, history_sessions=_settings().history_sessions, d25_target=D25_TARGET)
        assert all(partition.rows == 0 for partition in index.coverage(splits))


def test_missing_required_initial_warmup_blocks_incomplete_diagnostic_dates_before_fitting(tmp_path, monkeypatch):
    history = _History()
    settings = replace(_settings(), fit_dates=64)
    history.snapshot = replace(history.snapshot, listing_intervals=tuple(
        (code, history.dates[0] - timedelta(days=1), None) for code in history.codes
    ))
    original = history.iter_training_rows

    def missing_first_day(dates):
        yield from (row for row in original(dates) if row.trade_date != history.dates[0])

    reached = []

    class _ReachedFitting(BaseException):
        pass

    def forbidden(*_args, **_kwargs):
        reached.append("fit_or_publication")
        raise _ReachedFitting()

    monkeypatch.setattr(history, "iter_training_rows", missing_first_day)
    for name in ("FitV1D25Probability", "PublishD25Probability"):
        monkeypatch.setattr(v1_training, name, forbidden)
    result = None
    try:
        result = RunV1Training(
            lambda: history, tmp_path / "models", history_root=tmp_path / "history",
            sample_root=tmp_path / "samples", settings=settings,
            sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
        )
    except _ReachedFitting:
        pass
    assert not reached, "incomplete diagnostic dates must be rejected before fitting or publication"
    assert result is not None
    assert result.status == "blocked"
    assert "learned_rank_sample_dates_insufficient:d25:fitting" in result.failure_reasons
    coverage = next(item for item in result.coverage if item.strategy is Strategy.D25 and item.partition == "fitting")
    assert (coverage.expected_dates, coverage.effective_dates, coverage.rows) == (64, 63, 756)
    assert not tuple((tmp_path / "models").rglob("*.json"))


def _run_v1_without_fitting(tmp_path, monkeypatch, history, settings):
    reached = []

    class _ReachedFitting(BaseException):
        pass

    def stop_at_fit(*_args, **_kwargs):
        reached.append("fit")
        raise _ReachedFitting()

    def stop_at_publication(*_args, **_kwargs):
        reached.append("publication")
        raise _ReachedFitting()

    monkeypatch.setattr(v1_training, "FitV1D25Probability", stop_at_fit)
    monkeypatch.setattr(v1_training, "PublishD25Probability", stop_at_publication)
    result = None
    try:
        result = RunV1Training(
            lambda: history, tmp_path / "models", history_root=tmp_path / "history",
            sample_root=tmp_path / "samples", settings=settings,
            sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
        )
    except _ReachedFitting:
        pass
    return result, tuple(reached)


@pytest.mark.parametrize("partition", ("fitting", "calibration", "validation"))
def test_each_diagnostic_partition_requires_its_complete_global_dates_before_fitting(tmp_path, monkeypatch, partition):
    history = _History()
    settings = _settings()
    split = BuildLearnedRankDateSplit(history.dates, settings, maturity_sessions=5)
    selected = {
        "fitting": split.fitting,
        "calibration": split.calibration,
        "validation": split.validation,
    }[partition][1]
    original = history.iter_training_rows

    def unobserved_signal(dates):
        for row in original(dates):
            yield replace(row, point=None, cell_status="unknown_missing") if row.trade_date == selected else row

    monkeypatch.setattr(history, "iter_training_rows", unobserved_signal)
    result, reached = _run_v1_without_fitting(tmp_path, monkeypatch, history, settings)
    assert reached == () and result is not None
    assert result.status == "blocked"
    assert f"learned_rank_sample_dates_insufficient:d25:{partition}" in result.failure_reasons
    coverage = next(item for item in result.coverage if item.strategy is Strategy.D25 and item.partition == partition)
    assert coverage.effective_dates < coverage.expected_dates and coverage.rows > 0
    assert not tuple((tmp_path / "models").rglob("*.json"))


@pytest.mark.parametrize("scenario", ("one_stock_missing_future", "new_listing"))
def test_individual_missing_targets_and_prelisting_rows_do_not_require_each_stock_to_have_all_dates(
    tmp_path, monkeypatch, scenario,
):
    history = _History()
    settings = _settings()
    if scenario == "new_listing":
        history.snapshot = replace(history.snapshot, listing_intervals=tuple(
            (code, history.dates[300] if code == history.codes[0] else history.dates[0] - timedelta(days=1), None)
            for code in history.codes
        ))
    else:
        split = BuildLearnedRankDateSplit(history.dates, settings, maturity_sessions=5)
        missing = history.dates[history.dates.index(split.fitting[5]) + 2]
        original = history.iter_training_rows

        def one_stock_missing(dates):
            for row in original(dates):
                yield replace(row, point=None, cell_status="unknown_missing") if (
                    row.code == history.codes[0] and row.trade_date == missing
                ) else row

        monkeypatch.setattr(history, "iter_training_rows", one_stock_missing)
    result, reached = _run_v1_without_fitting(tmp_path, monkeypatch, history, settings)
    assert result is None and reached == ("fit",)
    assert not tuple((tmp_path / "models").rglob("*.json"))


def test_missing_d25_partition_fails_before_logistic_fit_and_reports_coverage(tmp_path, monkeypatch):
    original = LearnedRankSampleIndex.add_day

    def missing_second_day(index, pending, *, d25_target):
        for candidate in pending.candidates.values():
            candidate.future_d25_closes[0] = None
        return original(index, pending, d25_target=d25_target)

    monkeypatch.setattr(LearnedRankSampleIndex, "add_day", missing_second_day)
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.FitV1D25Probability",
        lambda *args, **kwargs: pytest.fail("all partitions must pass coverage before any expensive fit"),
    )
    result = RunV1Training(
        _History,
        tmp_path / "models",
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
    )
    assert result.status == "blocked"
    assert result.failure_reasons == tuple(
        f"learned_rank_sample_partition_empty:d25:{name}"
        for name in ("fitting", "calibration", "validation")
    )
    assert len(result.coverage) == 3
    assert all(item.rows == 0 for item in result.coverage)
    projected = ProjectLearnedRankTrainingResult(result)
    assert projected["failure_reasons"] == list(result.failure_reasons)
    assert projected["coverage"][-1] == {
        "strategy": "d25",
        "partition": "validation",
        "expected_dates": 5,
        "effective_dates": 0,
        "rows": 0,
    }
    assert not (tmp_path / "models/v1").exists()


def test_v1_directory_publication_failure_preserves_model_and_foreign_files(tmp_path, monkeypatch, reusable_model):
    from trader.training.infra.model_bundles import profile_publication

    root, _ = reusable_model
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    loaded = LoadD25ScoringProfile(model_root, "v1", D25_TARGET)
    model = ReadD25ProbabilityModel(loaded)
    previous = loaded.publications
    changed = replace(model, trained_at=model.trained_at + timedelta(minutes=1))
    original_replace = profile_publication.os.replace

    def fail_publication(source, destination):
        if Path(source).name.startswith(".v1.d25.publication.") and Path(destination) == model_root / "v1/d25":
            raise OSError("simulated publication failure")
        original_replace(source, destination)

    with monkeypatch.context() as swapped:
        swapped.setattr(profile_publication.os, "replace", fail_publication)
        with pytest.raises(OSError, match="simulated"):
            PublishD25Probability(model_root, changed)
    assert LoadD25ScoringProfile(model_root, "v1", D25_TARGET).publications == previous
    foreign = model_root / "v1/d25/notes"
    foreign.write_text("keep")
    with pytest.raises(ValueError, match="unexpected entries"):
        PublishD25Probability(model_root, changed)
    assert foreign.read_text() == "keep"
    assert not tuple(model_root.glob(".v1.d25.replaced.*"))


def test_retraining_replaces_invalid_model_with_one_logistic_fit_and_keeps_tomorrow(tmp_path, reusable_model):
    root, _ = reusable_model
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    (model_root / "v1/d25/model.json").write_text('{"utility": {}, "probability": null}')
    sibling = model_root / "v1/tomorrow"
    sibling.mkdir()
    (sibling / "model.json").write_text("keep")
    events = []

    class Progress:
        def publish(self, event):
            events.append(event)

    result = RunV1Training(
        _History, model_root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
        settings=_settings(), progress=Progress(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(), d25_target=D25_TARGET,
    )
    assert result.status == "engineering_ready" and not result.reused and result.probability is not None
    assert LoadD25ScoringProfile(model_root, "v1", D25_TARGET).publications[0].model_hash == result.probability.probability_hash
    assert (sibling / "model.json").read_text() == "keep"
    assert [(event.stage, event.strategy) for event in events if event.state == "completed" and "fit" in event.stage] == [
        ("event_model_fit", Strategy.D25),
    ]
    assert [(event.stage, event.state) for event in events[-2:]] == [
        ("artifact_publish", "started"), ("artifact_publish", "completed"),
    ]
