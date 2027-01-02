from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Event
from zoneinfo import ZoneInfo

import pytest
from threadpoolctl import threadpool_info

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.profiles.v1.learned_rank_training import _settings
from tests.helpers.training.tomorrow_probability import TomorrowV3ModelFixture
from tests.helpers.training.training_resources import TrainingResourceSettingsFixture
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockIndustryInterval,
    BaoStockSourceVersions,
)
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.history_control_index import HistoryMaintenanceAlreadyRunningError, HistoryMaintenanceLock
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.learned_rank_training import V1TrainingResult
from trader.training.application.selected_training import (
    SelectedD25IndustryUnavailable,
    SelectedTrainingDrainError,
    SelectedTrainingRun,
    SelectedTrainingTask,
    TrainingLocations,
    TrainSelectedProfiles,
)
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.tomorrow_probability import (
    TomorrowProbabilityProfileResult,
    TomorrowProbabilityTrainingResult,
)
from trader.training.infra import selected_training
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.execution_timing import TrainingExecutionMeasurements
from trader.training.infra.history.history_training_input import SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.selected_training import SelectedTrainingAdapter, SelectedTrainingRequest
from trader.training.infra.tomorrow.probability_model import LoadTomorrowProbabilityModel, PublishTomorrowProbabilityModel
from trader.training.infra.tomorrow.settings import TomorrowAlgorithm
from trader.training.infra.training_attempts import ReadTrainingAttempt

_ROOT = Path(__file__).resolve().parents[4]


_CURRENT_INDUSTRY = CurrentIndustrySnapshotFixture(("000001", *(f"60000{number}" for number in range(6))))


class _Progress:
    def publish(self, _update):
        pass


class _RecordingProgress:
    def __init__(self) -> None:
        self.events: list[TrainingProgress] = []

    def publish(self, update: TrainingProgress) -> None:
        self.events.append(update)


def _request(tmp_path: Path, *, industry: bool) -> SelectedTrainingRequest:
    days = tuple(date(2024, 1, 1) + timedelta(days=position) for position in range(340))
    security = ListedSecurity("000001", "样本银行", "main", date(1991, 4, 3), None, "fixture")
    intervals = (
        (BaoStockIndustryInterval(
            security.code, days[-15], days[-14], "capco:J66货币金融服务", "中国上市公司协会上市公司行业分类标准",
        ),) if industry else ()
    )
    context = HistorySupplierContext(
        BaoStockCalendar(days),
        (security,),
        BaoStockSourceVersions("fixture", "3.11", ()),
        intervals,
        (HistoryStEvidence(security.code, days[-1], "clear"),),
    )
    root = tmp_path / "history"
    PublishHistoryFixture(
        root, context, (DailyPriceCell(security.code, days[-1]),),
        datetime.combine(days[-1], datetime.min.time(), ZoneInfo("Asia/Shanghai")),
    )
    resources = TrainingResourceSettingsFixture()
    return SelectedTrainingRequest(
        LoadRuntimeSettings(_ROOT / "config/runtime.json"),
        ("v1",),
        (_Progress(),),
        lambda: False,
        TrainingMemoryBudget(1024**2),
        TrainingLocations(root, tmp_path / "models", tmp_path / "samples", tmp_path / "maintenance.sqlite3"),
        cpu_budget=TrainingCpuBudget(2, settings=resources.cpu),
        fanout_settings=resources.fanout,
        sample_settings=resources.samples,
    )


@pytest.mark.parametrize("cooperative", (False, True))
def test_source_failure_cancels_cached_fitting_and_retains_locks_until_actual_exit(tmp_path, monkeypatch, cooperative):
    entered, release, native_closed = Event(), Event(), Event()
    started_at, deadlines = [], []
    source_error = OSError("source_fixture_failure")
    request = _request(tmp_path, industry=True)
    native_before = {(item["filepath"], item["user_api"]): item["num_threads"] for item in threadpool_info()}

    def begin_shutdown():
        deadline = ShutdownDeadline.start(0.3 if cooperative else 0.05)
        deadlines.append(deadline)
        return deadline

    request = replace(request, profiles=("v1", "v3"), progresses=(_Progress(), _Progress()), begin_shutdown=begin_shutdown)
    original_runtime = request.cpu_budget.native_runtime

    @contextmanager
    def native_runtime(_budget):
        try:
            with original_runtime() as controller:
                yield controller
        finally:
            native_closed.set()

    def prepare(factory, profile, _progress):
        if profile == "v3":
            day = factory.history.snapshot.calendar.open_dates[-1]
            return SelectedTrainingTask(profile, frozenset((day,)), tuple)

        def cached_fit(_rows):
            started_at.append(time.monotonic())
            entered.set()
            if cooperative:
                while not factory.selection.cancelled():
                    assert not release.wait(0.01)
                raise InterruptedError("selected_training_cancelled")
            assert release.wait(5)
            return 42

        return SelectedTrainingTask(profile, frozenset(), cached_fit)

    @contextmanager
    def broken_rows(_session, _dates):
        assert entered.wait(5)
        raise source_error
        yield iter(())

    # Isolate worker shutdown from storage latency while reporting the cancellation.
    monkeypatch.setattr(selected_training, "WriteTrainingAttempt", lambda *_args: None)
    monkeypatch.setattr(type(request.cpu_budget), "native_runtime", native_runtime)
    monkeypatch.setattr(selected_training._TrainingTaskFactory, "prepare", prepare)
    monkeypatch.setattr(selected_training._SelectedTrainingSession, "read_rows", broken_rows)
    paths = (request.paths.history.with_name(".history.lock"), *(request.paths.models / f".{profile}.training.lock" for profile in request.profiles))
    executor = ThreadPoolExecutor(max_workers=2)
    try:
        expected = OSError if cooperative else SelectedTrainingDrainError
        with pytest.raises(expected) as caught:
            TrainSelectedProfiles(
                SelectedTrainingAdapter(replace(request, strategy=Strategy.D25), prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _as_of: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at),
                executor,
            )
        assert len(deadlines) == 1
        assert time.monotonic() - started_at[0] < 1
        assert not request.cancelled()
        if cooperative:
            assert caught.value is source_error and native_closed.is_set()
        else:
            assert caught.value.__cause__ is source_error
            assert caught.value.deadline is deadlines[0]
            assert not native_closed.is_set()
            assert {
                (item["filepath"], item["user_api"]): item["num_threads"]
                for item in threadpool_info() if item["user_api"] == "openmp"
            } == {key: value for key, value in native_before.items() if key[1] == "openmp"}
            for path in paths:
                with pytest.raises(HistoryMaintenanceAlreadyRunningError), HistoryMaintenanceLock(path):
                    pytest.fail("unfinished fitting lost its lease")
    finally:
        release.set()
        executor.shutdown(wait=True)
    assert native_closed.is_set()
    assert {(item["filepath"], item["user_api"]): item["num_threads"] for item in threadpool_info()} == native_before
    for path in paths:
        with HistoryMaintenanceLock(path):
            pass


def test_missing_industry_rejects_v1_before_reading_prices_or_fitting(tmp_path, monkeypatch):
    request = _request(tmp_path, industry=False)
    monkeypatch.setattr(selected_training, "LoadV1TrainingSettings", lambda _root: _settings())
    monkeypatch.setattr(
        SQLiteHistoryTrainingInputSnapshot, "iter_training_rows",
        lambda *_args, **_kwargs: pytest.fail("missing industry must not start a price scan"),
    )
    monkeypatch.setattr(
        selected_training, "RunV1Training",
        lambda *_args, **_kwargs: pytest.fail("missing industry must not invoke fitting"),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = TrainSelectedProfiles(SelectedTrainingAdapter(replace(request, strategy=Strategy.D25), prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: CurrentIndustrySnapshotFixture(()), clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
    assert result.history_scan_passes == result.history_rows_read == 0
    assert result.outcomes[0].failure is None
    assert result.outcomes[0].result.status == "blocked"
    assert all(item.effective_dates == 0 for item in result.outcomes[0].result.date_coverage)


def test_current_industry_applies_to_all_signal_dates_regardless_of_old_interval(tmp_path, monkeypatch):
    request = _request(tmp_path, industry=True)
    monkeypatch.setattr(selected_training, "LoadV1TrainingSettings", lambda _root: _settings())
    source = SQLiteHistoryTrainingInputSnapshot.open(request.paths.history, industry_snapshot=_CURRENT_INDUSTRY, sqlite_policy=SQLitePolicyFixture())
    assert source.has_industry_window(frozenset(source.snapshot.calendar.open_dates), 1)
    assert source.has_industry_window(frozenset(source.snapshot.calendar.open_dates), 2)
    monkeypatch.setattr(
        selected_training, "RunV1Training",
        lambda *_args, **_kwargs: pytest.fail("preparation must not run a fit before worker execution"),
    )
    with ExitStack() as resources:
        factory = selected_training._TrainingTaskFactory(
            request, source, resources, TrainingExecutionMeasurements(("v1",), lambda: 0),
            sqlite_policy=SQLitePolicyFixture(), prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
        )
        task = factory.prepare("v1", request.progresses[0])
    assert task.profile == "v1" and task.readable_dates
    assert task.readable_dates.issubset(source.snapshot.calendar.open_dates)


def test_selected_profiles_freeze_one_clock_and_current_industry_load_for_the_run(tmp_path, monkeypatch):
    request = _request(tmp_path, industry=False)
    request = replace(request, profiles=("v1", "v2", "v3", "v5"), progresses=tuple(_Progress() for _ in range(4)))
    observed, loaded, adopted = [], [], []

    def clock():
        observed.append(_CURRENT_INDUSTRY.observed_at)
        return observed[-1]

    def load(now):
        loaded.append(now)
        return _CURRENT_INDUSTRY

    def prepare(factory, profile, _progress):
        adopted.append(factory.history.snapshot.industry_snapshot)
        return SelectedTrainingTask(profile, frozenset(), lambda _rows: None)

    monkeypatch.setattr(selected_training._TrainingTaskFactory, "prepare", prepare)
    adapter = SelectedTrainingAdapter(replace(request, strategy=Strategy.D25), prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=load, clock=clock)
    with adapter.open() as session:
        for profile, progress in zip(request.profiles, request.progresses, strict=True):
            assert session.prepare_task(profile, progress).profile == profile
        reported = session.completed(SelectedTrainingRun((), 0, 0)).industry_snapshot
    assert observed == loaded == [_CURRENT_INDUSTRY.observed_at]
    assert len(adopted) == 4 and all(snapshot is adopted[0] for snapshot in adopted)
    assert reported is adopted[0]
    assert tuple(member.code for member in adopted[0].members) == ("000001",)


@pytest.mark.parametrize(("error", "code"), ((FileNotFoundError, "missing"), (PermissionError, "unreadable")))
def test_d25_source_lost_during_tomorrow_is_pinned_until_the_next_run(tmp_path, monkeypatch, error, code):
    request = _request(tmp_path, industry=True)
    source = _ROOT / "src/trader/training/infra/d25/v1/probability.py"
    moved = False
    original_stat, original_open = Path.stat, Path.open

    def stat(path, **kwargs):
        if path == source and moved and error is FileNotFoundError:
            raise FileNotFoundError(2, "fixture source moved", str(path))
        return original_stat(path, **kwargs)

    def open_source(path, *args, **kwargs):
        if path == source and moved:
            raise error("fixture source unavailable")
        return original_open(path, *args, **kwargs)

    def fit_tomorrow(*_args, **_kwargs):
        nonlocal moved
        assert not moved
        moved = True
        return ()

    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _: _CURRENT_INDUSTRY,
        clock=lambda: _CURRENT_INDUSTRY.observed_at, train_tomorrow=fit_tomorrow,
        prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "open", open_source)
    LaneTrainingImplementationIdentity.cache_clear()
    try:
        with adapter.open():
            assert moved and LaneTrainingImplementationIdentity(Strategy.D25, "v1")
        reason = f"d25_v1_implementation_source_{code}"
        with pytest.raises(RuntimeError, match=reason) as failure, adapter.open():
            pytest.fail("unavailable D25 source must stop before Tomorrow fitting")
        assert isinstance(failure.value.__cause__, error)
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            attempt = ReadTrainingAttempt(request.paths.models, "v1", strategy)
            assert attempt.status == "failed" and attempt.reason == reason and attempt.source_cutoff is None
    finally:
        LaneTrainingImplementationIdentity.cache_clear()


def test_tomorrow_only_delivers_reused_pair_without_touching_local_publication(tmp_path):
    request = replace(_request(tmp_path, industry=False), profiles=("v3",), strategy=Strategy.TOMORROW)
    model = TomorrowV3ModelFixture(_ROOT)
    identity = PublishTomorrowProbabilityModel(request.paths.models, model)
    share = tmp_path / "share"
    target = model.target
    ready = TomorrowProbabilityProfileResult(
        target, "v3", TomorrowProbabilityTrainingResult(model.history_snapshot_hash, identity, TomorrowAlgorithm("v3"), reused=True),
    )
    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _: _CURRENT_INDUSTRY,
        clock=lambda: _CURRENT_INDUSTRY.observed_at, train_tomorrow=lambda *args, **kwargs: (ready,),
        prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), share_root=share,
    )
    assert adapter.run_tomorrow_only().tomorrow_probability == (ready,)
    profile = share / "models/v3"
    assert {item.name for item in profile.iterdir()} == {"tomorrow"}
    for name in ("model.json", "metadata.json"):
        assert (profile / "tomorrow" / name).read_bytes() == (request.paths.models / "v3/tomorrow" / name).read_bytes()
    loaded = LoadTomorrowProbabilityModel(share / "models", "v3", target, project_root=_ROOT)
    assert loaded is not None and loaded.identity == identity
    assert not tuple(share.rglob("*.lock"))
    bad = replace(ready, result=replace(ready.result, model_identity="0" * 64))
    previous = (share / "manifest.json").read_bytes()
    with pytest.raises(ValueError, match="tomorrow_share_publication_changed"):
        replace(adapter, train_tomorrow=lambda *args, **kwargs: (bad,)).run_tomorrow_only()
    assert (share / "manifest.json").read_bytes() == previous


def test_tomorrow_can_read_the_published_prices_before_d25_checks_industry(tmp_path, monkeypatch):
    progresses = (_RecordingProgress(), _RecordingProgress())
    request = replace(_request(tmp_path, industry=False), profiles=("v1", "v3"), progresses=progresses)
    stages = []
    open_history = selected_training.OpenTomorrowHistoryInput
    started = TrainingProgress("input_read", "started", 0, 1, strategy=Strategy.TOMORROW)
    completed = TrainingProgress("input_read", "completed", 1, 1, strategy=Strategy.TOMORROW)

    def open_observed_history(*args, **kwargs):
        assert all(item.events == [started] for item in progresses)
        return open_history(*args, **kwargs)

    monkeypatch.setattr(selected_training, "OpenTomorrowHistoryInput", open_observed_history)

    def fit_tomorrow(history, model_root, *, profiles, prediction_targets, progress, **_resources):
        stages.append("tomorrow")
        assert all(item.events == [started, completed] for item in progresses)
        rows = tuple(history.iter_training_rows(history.open_dates[-1:]))
        assert len(rows) == 1 and rows[0].code == "000001" and rows[0].industry is None
        assert model_root == request.paths.models
        progress("v3", TrainingProgress("model_fit", "running", 0, 1, strategy=Strategy.TOMORROW))
        return tuple(TomorrowProbabilityProfileResult(
            prediction_targets.for_profile(profile, Strategy.TOMORROW), profile,
            TomorrowProbabilityTrainingResult(history.snapshot_hash, "b" * 64, TomorrowAlgorithm(profile)),
        ) for profile in profiles)

    def load(_now):
        stages.append("industry")
        raise RuntimeError("industry_snapshot_unavailable")

    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=load,
        clock=lambda: _CURRENT_INDUSTRY.observed_at, train_tomorrow=fit_tomorrow,
        prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    with pytest.raises(SelectedD25IndustryUnavailable) as blocked, adapter.open():
        pytest.fail("D25 may not open without its current industry input")
    assert stages == ["tomorrow", "industry"]
    assert tuple(head.profile for head in blocked.value.tomorrow_probability) == ("v1", "v3")
    assert (blocked.value.history_scan_passes, blocked.value.history_rows_read) == (1, 1)
    assert all(head.result.ready for head in blocked.value.tomorrow_probability)
    for profile in request.profiles:
        previous = ReadTrainingAttempt(request.paths.models, profile, Strategy.TOMORROW)
        failed = ReadTrainingAttempt(request.paths.models, profile, Strategy.D25)
        assert previous.status == "trained" and failed.reason == "d25_industry_input_unavailable"
        assert failed.status == "failed" and failed.source_cutoff == previous.source_cutoff
    assert progresses[0].events == [started, completed]
    assert progresses[1].events == [
        started, completed, TrainingProgress("model_fit", "running", 0, 1, strategy=Strategy.TOMORROW),
    ]


def test_tomorrow_cancel_preserves_each_completed_attempt_and_its_own_finish_time(tmp_path):
    profiles = ("v1", "v2", "v3", "v5")
    request = replace(
        _request(tmp_path, industry=False), profiles=profiles, progresses=tuple(_Progress() for _ in profiles),
        strategy=Strategy.TOMORROW,
    )
    now = _CURRENT_INDUSTRY.observed_at
    before_cancel = {}

    def fit(history, root, *, progress, **_resources):
        nonlocal now
        for profile, stage, state, expected in (
            ("v1", "artifact_publish", "completed", "trained"), ("v2", "model_reuse", "completed", "reused"),
            ("v3", "model_calibration", "failed", "failed"),
        ):
            now += timedelta(seconds=1)
            progress(profile, TrainingProgress(stage, state, int(state == "completed"), 1, strategy=Strategy.TOMORROW))
            attempt = ReadTrainingAttempt(root, profile, Strategy.TOMORROW)
            assert attempt.status == expected and attempt.finished_at == now and attempt.source_cutoff == history.source_cutoff
            before_cancel[profile] = attempt
        now += timedelta(seconds=1)
        raise InterruptedError("tomorrow_probability_training_cancelled")

    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _: _CURRENT_INDUSTRY,
        clock=lambda: now, train_tomorrow=fit, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    with pytest.raises(InterruptedError):
        adapter.run_tomorrow_only()
    for profile, completed in before_cancel.items():
        assert ReadTrainingAttempt(request.paths.models, profile, Strategy.TOMORROW) == completed
    assert before_cancel["v3"].reason is None
    remaining = ReadTrainingAttempt(request.paths.models, "v5", Strategy.TOMORROW)
    assert remaining.status == "cancelled" and remaining.finished_at == now
    assert ReadTrainingAttempt(request.paths.models, "v5", Strategy.D25) is None


def test_attempt_write_failure_keeps_successful_training_result(tmp_path, monkeypatch, caplog):
    request = replace(_request(tmp_path, industry=False), strategy=Strategy.TOMORROW)

    def write_fails(*_args):
        raise OSError("fixture_write_failed")

    def fit(history, _root, *, profiles, prediction_targets, progress, **_resources):
        progress("v1", TrainingProgress("artifact_publish", "completed", 1, 1, strategy=Strategy.TOMORROW))
        return (TomorrowProbabilityProfileResult(
            prediction_targets.for_profile("v1", Strategy.TOMORROW), "v1",
            TomorrowProbabilityTrainingResult(history.snapshot_hash, "b" * 64, TomorrowAlgorithm("v1")),
        ),)

    monkeypatch.setattr(selected_training, "WriteTrainingAttempt", write_fails)
    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _: _CURRENT_INDUSTRY,
        clock=lambda: _CURRENT_INDUSTRY.observed_at, train_tomorrow=fit,
        prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    result = adapter.run_tomorrow_only()
    assert result.tomorrow_probability[0].result.ready
    assert "训练回执写入失败" in caplog.text


def test_final_failure_reason_keeps_the_original_failure_time(tmp_path):
    request = replace(_request(tmp_path, industry=False), strategy=Strategy.TOMORROW)
    failed_at = _CURRENT_INDUSTRY.observed_at
    now = failed_at

    def fit(history, _root, *, prediction_targets, progress, **_resources):
        nonlocal now
        progress("v1", TrainingProgress("model_fit", "failed", 0, 1, strategy=Strategy.TOMORROW))
        now += timedelta(minutes=15)
        return (TomorrowProbabilityProfileResult(
            prediction_targets.for_profile("v1", Strategy.TOMORROW), "v1",
            TomorrowProbabilityTrainingResult(history.snapshot_hash, None, None, failure="tomorrow_fit_failed"),
        ),)

    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _: _CURRENT_INDUSTRY,
        clock=lambda: now, train_tomorrow=fit, prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    assert not adapter.run_tomorrow_only().tomorrow_probability[0].result.ready
    attempt = ReadTrainingAttempt(request.paths.models, "v1", Strategy.TOMORROW)
    assert attempt.finished_at == failed_at and attempt.reason == "tomorrow_fit_failed"


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("sealed", (True, False))
def test_selected_strategy_reads_only_its_own_inputs(tmp_path, strategy, sealed, monkeypatch):
    progress_output = _RecordingProgress()
    request = replace(_request(tmp_path, industry=False), progresses=(progress_output,), strategy=strategy)
    prepared = []
    prepare = selected_training.PrepareLaneTrainingImplementation

    def prepare_selected(head, profile):
        prepared.append((head, profile))
        prepare(head, profile)

    monkeypatch.setattr(selected_training, "PrepareLaneTrainingImplementation", prepare_selected)
    if not sealed:
        (request.paths.history / "catalog.sqlite3.sha256").unlink()
    opened = []

    def fit_tomorrow(history, _root, *, profiles, prediction_targets, progress, **_resources):
        assert strategy is Strategy.TOMORROW
        opened.append("tomorrow")
        assert len(tuple(history.iter_training_rows(history.open_dates[-1:]))) == 1
        progress("v1", TrainingProgress("model_fit", "running", 0, 1, strategy=Strategy.TOMORROW))
        return tuple(TomorrowProbabilityProfileResult(
            prediction_targets.for_profile(profile, Strategy.TOMORROW), profile,
            TomorrowProbabilityTrainingResult(history.snapshot_hash, "b" * 64, TomorrowAlgorithm(profile)),
        ) for profile in profiles)

    def load(_now):
        assert strategy is Strategy.D25
        opened.append("industry")
        return _CURRENT_INDUSTRY

    adapter = SelectedTrainingAdapter(
        request, sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=load,
        clock=lambda: _CURRENT_INDUSTRY.observed_at, train_tomorrow=fit_tomorrow,
        prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        if not sealed:
            with pytest.raises(RuntimeError, match="history_manifest_unavailable") as failed:
                TrainSelectedProfiles(adapter, executor)
            assert str(failed.value.__cause__) == "history_control_invalid"
            attempt = ReadTrainingAttempt(request.paths.models, "v1", strategy)
            assert attempt.status == "failed" and attempt.reason == "history_manifest_unavailable"
            assert attempt.source_cutoff is None
            assert "tomorrow" not in opened
            assert not any(event.stage == "model_fit" for event in progress_output.events)
            return
        run = TrainSelectedProfiles(adapter, executor)
    assert prepared == [(strategy, "v1")]
    assert opened == (["tomorrow"] if strategy is Strategy.TOMORROW else ["industry"])
    if strategy is Strategy.TOMORROW:
        assert tuple(head.profile for head in run.tomorrow_probability) == request.profiles
        assert (run.history_scan_passes, run.history_rows_read) == (1, 1)
        assert not run.outcomes and not run.d25_targets and run.industry_snapshot is None
        assert [(event.stage, event.state, event.strategy) for event in progress_output.events] == [
            ("input_read", "started", Strategy.TOMORROW),
            ("input_read", "completed", Strategy.TOMORROW),
            ("model_fit", "running", Strategy.TOMORROW),
        ]
    else:
        assert all(event.strategy is not Strategy.TOMORROW for event in progress_output.events)
        assert not run.tomorrow_probability and run.industry_snapshot is not None
        assert run.industry_snapshot.publication_hash == _CURRENT_INDUSTRY.publication_hash
        assert tuple(member.code for member in run.industry_snapshot.members) == ("000001",)
        assert tuple(profile for profile, _target in run.d25_targets) == request.profiles


def test_reusable_v1_model_skips_industry_preflight_and_price_scan(tmp_path, monkeypatch):
    request = _request(tmp_path, industry=False)
    reused = V1TrainingResult("engineering_ready", "fixture", "a" * 64, 0, reused=True)
    monkeypatch.setattr(selected_training, "LoadV1TrainingSettings", lambda _root: _settings())
    monkeypatch.setattr(selected_training, "InspectV1Training", lambda *_args, **_kwargs: reused)
    monkeypatch.setattr(
        SQLiteHistoryTrainingInputSnapshot, "has_industry_window",
        lambda *_args, **_kwargs: pytest.fail("a complete model reuse must not require new industry input"),
    )
    monkeypatch.setattr(
        SQLiteHistoryTrainingInputSnapshot, "iter_training_rows",
        lambda *_args, **_kwargs: pytest.fail("model reuse must not start a price scan"),
    )
    monkeypatch.setattr(
        selected_training, "RunV1Training",
        lambda *_args, **_kwargs: pytest.fail("model reuse must not invoke fitting"),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        result = TrainSelectedProfiles(SelectedTrainingAdapter(replace(request, strategy=Strategy.D25), prediction_targets=LoadPredictionTargets(request.runtime.strategy_config_path), sqlite_policy=SQLitePolicyFixture(), load_industry_snapshot=lambda _observed: _CURRENT_INDUSTRY, clock=lambda: _CURRENT_INDUSTRY.observed_at), executor)
    assert result.history_scan_passes == result.history_rows_read == 0
    assert result.outcomes[0].failure is None and result.outcomes[0].result is reused
