from __future__ import annotations

from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture

from tests.helpers.shared.configuration import SQLitePolicyFixture

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from trader.download.domain.baostock_daily import BaoStockCalendar
from trader.download.infra.history_control_index import HistoryMaintenanceAlreadyRunningError
from trader.download.infra.history_partition_repack import HistoryPartitionRepackFenceError
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.residualization import TRAINED_HEAD_EXPOSURE_CONTRACT, ResidualizeExposure
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.tomorrow_training_input import REQUIRED_DAILY_FIELDS, FrozenDailyInputDescriptor
from trader.training.application.tomorrow_training import TomorrowTrainingWindow
from trader.training.domain.production_diagnostic_dates import BuildProductionDiagnosticDatePlan
from trader.training.domain.training_dates import BuildTrainingDateSplit
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.infra.engine import InspectSelectedProfile, ProfileTrainingRequest, RunProfileTraining
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.training.infra.history.history_training_input import HistoryTrainingInputSnapshot
from trader.training.infra.model_bundles.contracts import TrainedProfileContract
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.sample_builder import (
    AlignedSampleDates, _PendingSample, _finalize_sample_day, ResidualizeSampleDay,
)
from trader.training.infra.training_settings import LoadD25TrainingSettings
from tests.helpers.training.synthetic_history import BuildTrainingHistory

PROJECT_ROOT = Path(__file__).resolve().parents[5]
_INPUT_INDUSTRY = CurrentIndustrySnapshotFixture(tuple(f"60000{number}" for number in range(6)))


def _run_training(history_root: Path, train_root: Path, profile: TrainedProfileContract):
    return RunProfileTraining(
        ProfileTrainingRequest(
            history_root,
            train_root,
            profile,
            profile.heads,
            LoadD25TrainingSettings(PROJECT_ROOT, profile.profile_id),
            sample_root=train_root.parent / "samples",
            sample_settings=TrainingSampleSettingsFixture(),
            industry_snapshot=_INPUT_INDUSTRY, d25_target=PredictionTarget(Strategy.D25, 100),
        ),
        sqlite_policy=SQLitePolicyFixture(),
    )


def _run_v3_training(history_root: Path, train_root: Path):
    return _run_training(history_root, train_root, V3_D25_PROFILE)


def _run_d25_head(history_root: Path, train_root: Path):
    return _run_v3_training(history_root, train_root).heads[0]


def _cadence_history(history_root: Path) -> SimpleNamespace:
    dates = tuple(date(2020, 1, 1) + timedelta(days=index) for index in range(2_000))
    snapshot = HistoryTrainingInputSnapshot(
        "complete_manifest",
        "a" * 64,
        "1" * 64,
        "2" * 64,
        dates[-1],
        dates[-2],
        BaoStockCalendar(dates),
        ("600000",),
        "4" * 64,
        industry_snapshot=_INPUT_INDUSTRY.project(("600000",)),
    )
    descriptor = FrozenDailyInputDescriptor(
        manifest_hash=snapshot.snapshot_hash,
        source_identity="baostock_daily_core",
        source_cutoff=snapshot.source_cutoff,
        requested_sessions=2_000,
        primary_key=("code", "trade_date"),
        fields=REQUIRED_DAILY_FIELDS,
        raw_qfq_layout="same_row",
        row_hash_algorithm="sha256",
        frozen=True,
    )
    return SimpleNamespace(
        snapshot=snapshot,
        history_root=history_root,
        published_snapshot=SimpleNamespace(partitions=(object(), object())),
        describe_frozen_daily_input=lambda: descriptor,
        training_row_upper_bound=lambda _dates: 0,
        has_industry_window=lambda _dates, _sessions, **_kwargs: True,
        industry_sample_upper_bounds=lambda *_args: (("fixture", 100_000),),
    )


def _patch_history(monkeypatch: pytest.MonkeyPatch, history: SimpleNamespace) -> None:
    monkeypatch.setattr(
        "trader.training.infra.engine.SQLiteHistoryTrainingInputSnapshot.open",
        lambda _path, *, industry_snapshot, sqlite_policy: history,
    )


@pytest.mark.parametrize("direct", (False, True))
def test_d25_backup_blocks_replacement_before_sample_cache_or_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direct: bool,
) -> None:
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)
    root = tmp_path / "models"
    destination = root / "v3/d25"
    backup = root / (".v3.d25.replaced." + "a" * 32)
    for directory in (destination, backup):
        directory.mkdir(parents=True)
        (directory / "model.json").write_bytes(directory.name.encode())
    request = ProfileTrainingRequest(
        history.history_root, root, V3_D25_PROFILE, V3_D25_PROFILE.heads, LoadD25TrainingSettings(PROJECT_ROOT, "v3"),
        sample_root=tmp_path / "samples", sample_settings=TrainingSampleSettingsFixture(),
        industry_snapshot=history.snapshot.industry_snapshot, d25_target=PredictionTarget(Strategy.D25, 100),
    )
    reason = "d25_probability_unresolved_strategy_backup"
    if direct:
        monkeypatch.setattr("trader.training.infra.engine.BuildTrainingSamples", lambda *a, **kw: pytest.fail("scanned"))
        result, = RunProfileTraining(request, sqlite_policy=SQLitePolicyFixture()).heads
        assert result.status == "blocked" and result.failure_reasons == (reason,)
    else:
        days = (history.snapshot.label_cutoff,)
        assessment = D25ProbabilityAssessment(days, days, 2, 2, 2, 1, 2, 1, 0.25, 0.25)
        read = Mock(return_value=Mock(assessment=assessment, model_count=1, probability_hash="c" * 64))
        monkeypatch.setattr("trader.training.infra.engine.ReadD25ProbabilityReceipt", read)
        _, _, dates, reused = InspectSelectedProfile(history, request, sqlite_policy=SQLitePolicyFixture())
        assert reused is not None and reused.reused and not dates
        read.return_value = None
        with pytest.raises(ValueError, match=reason):
            InspectSelectedProfile(history, request, sqlite_policy=SQLitePolicyFixture())
    assert not request.sample_root.exists()
    for directory in (destination, backup):
        assert (directory / "model.json").read_bytes() == directory.name.encode()


def test_manual_training_does_not_compare_revisions_or_cadence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)
    monkeypatch.setattr(
        "trader.training.infra.history.history_training_due.EvaluateHistoryTrainingDue",
        lambda *_args, **_kwargs: pytest.fail("manual training must not evaluate cadence or revisions"),
    )
    monkeypatch.setattr(
        "trader.training.infra.engine.BuildTrainingSamples",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("scan reached")),
    )

    result = _run_d25_head(tmp_path / "history", tmp_path / "train")

    assert result.status == "blocked"
    assert result.failure_reasons == ("profile_training_failed",)
    assert result.run_id is not None


def test_training_rejects_empty_samples_instead_of_reusing_existing_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)
    monkeypatch.setattr(
        "trader.training.infra.engine.BuildTrainingSamples",
        lambda *_args, **_kwargs: None,
    )

    result = _run_d25_head(tmp_path / "history", tmp_path / "train")

    assert result.status == "blocked"
    assert result.failure_reasons == ("profile_training_rows_empty",)
    assert result.model_hash == result.report_hash == ""


@pytest.mark.parametrize("profile", (V2_D25_PROFILE, V3_D25_PROFILE), ids=("v2", "v3"))
def test_sample_sqlite_failure_blocks_publication_and_releases_locks(tmp_path, monkeypatch, profile):
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)

    def fail_samples(_request, *, aligned_rows=None, aligned_dates=None):
        raise sqlite3.OperationalError("fixture disk full with private supplier details")

    monkeypatch.setattr("trader.training.infra.engine.BuildTrainingSamples", fail_samples)
    result = _run_training(tmp_path / "history", tmp_path / "train", profile)
    assert result.status == "blocked"
    assert len(result.heads) == 1
    assert all(head.failure_reasons == ("training_database_failed",) for head in result.heads)
    assert all(not head.model_hash and not head.report_hash for head in result.heads)
    assert result.sample_database_peak_bytes > 0
    assert not tuple((tmp_path / "samples").glob("*/complete.json"))
    monkeypatch.setattr("trader.training.infra.engine.BuildTrainingSamples", lambda _request, **_kwargs: None)
    retry = _run_training(tmp_path / "history", tmp_path / "train", profile)
    assert all(head.failure_reasons == ("profile_training_rows_empty",) for head in retry.heads)


def test_missing_industry_in_fit_split_blocks_before_history_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    history = _cadence_history(tmp_path / "history")
    history.has_industry_window = lambda _dates, _sessions, **kwargs: kwargs.get("anchor_dates") is None
    _patch_history(monkeypatch, history)
    result = _run_d25_head(tmp_path / "history", tmp_path / "train")
    assert result.status == "blocked"
    assert result.failure_reasons == ("history_industry_split_coverage_insufficient",)


@pytest.mark.parametrize("profile", (V2_D25_PROFILE, V3_D25_PROFILE), ids=lambda item: item.profile_id)
def test_first_production_fitting_date_requires_the_full_prior_warmup(tmp_path, monkeypatch, profile):
    history = BuildTrainingHistory(tmp_path / "history")
    _patch_history(monkeypatch, history)
    settings = LoadD25TrainingSettings(PROJECT_ROOT, profile.profile_id)
    plan = BuildProductionDiagnosticDatePlan(
        history.snapshot.calendar.open_dates, source_cutoff=history.snapshot.source_cutoff,
        fit_sessions=settings.fit_dates, early_stopping_sessions=20 if profile.algorithm == "lambdarank" else 0,
        history_sessions=profile.history_sessions,
    )
    original = history.iter_training_rows

    def rows(dates, progress=None):
        yield from (row for row in original(dates, progress) if row.trade_date > plan.warmup_dates[0])

    history.iter_training_rows = rows
    monkeypatch.setattr("trader.training.infra.engine.FitD25Probability", lambda *_args, **_kwargs: pytest.fail("a missing initial fitting date must block fitting"))
    request = ProfileTrainingRequest(
        history.history_root, tmp_path / "models", profile, profile.heads, settings,
        sample_root=tmp_path / "samples", sample_settings=TrainingSampleSettingsFixture(),
        industry_snapshot=history.snapshot.industry_snapshot, d25_target=PredictionTarget(Strategy.D25, 100),
    )
    result = RunProfileTraining(request, sqlite_policy=SQLitePolicyFixture())
    assert result.status == "blocked"
    assert all(head.failure_reasons == ("profile_training_effective_dates_insufficient",) for head in result.heads)
    assert all(head.diagnostic_plan == plan for head in result.heads)
    for head in result.heads:
        fitting = next(item for item in head.coverage if item.partition == "training")
        assert fitting.effective_dates == fitting.expected_dates - 1
        assert fitting.missing[0].trade_date == plan.fitting_dates[0]


@pytest.mark.parametrize("failure", (ValueError, sqlite3.OperationalError))
def test_fitting_failure_reuses_only_complete_samples_on_retry(tmp_path, monkeypatch, failure):
    history = BuildTrainingHistory(tmp_path / "history")
    _patch_history(monkeypatch, history)
    attempts = []

    def fail(samples, request, *_args, **_kwargs):
        attempts.append((samples.count(), request.contract.target_column))
        raise failure("fitting failed")

    monkeypatch.setattr("trader.training.infra.engine.FitD25Probability", fail)
    for _ in range(2):
        result = _run_v3_training(history.history_root, tmp_path / "models")
        assert result.status == "blocked"
        assert result.sample_database_peak_bytes > 0
        assert (tmp_path / "samples/v3/complete.json").is_file()
        assert not tuple((tmp_path / "models").rglob("model.json"))
        if failure is sqlite3.OperationalError:
            assert result.heads[0].failure_reasons == ("training_database_failed",)
        monkeypatch.setattr("trader.training.infra.engine.BuildTrainingSamples", lambda *_args, **_kwargs: pytest.fail("rebuilt"))
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert attempts[0][0] > 0 and attempts[0][1] == "target_d25_hit"


def test_training_rejects_insufficient_industry_history_before_sample_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _cadence_history(tmp_path / "history")
    history.has_industry_window = lambda _dates, _sessions: False
    _patch_history(monkeypatch, history)
    monkeypatch.setattr(
        "trader.training.infra.engine.BuildTrainingSamples",
        lambda *_args, **_kwargs: pytest.fail("industry preflight must precede the history scan"),
    )

    result = _run_d25_head(tmp_path / "history", tmp_path / "train")

    assert result.status == "blocked"
    assert result.failure_reasons == ("history_industry_coverage_insufficient",)
    assert result.model_hash == result.report_hash == ""


def test_v2_2000_day_budget_reaches_sample_scan_with_full_fit_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_history(monkeypatch, _cadence_history(tmp_path / "history"))
    monkeypatch.setattr(
        "trader.training.infra.engine.BuildTrainingSamples",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("scan reached")),
    )

    result = _run_training(tmp_path / "history", tmp_path / "train", V2_D25_PROFILE)

    assert result.status == "blocked"
    assert all(head.failure_reasons == ("profile_training_failed",) for head in result.heads)


def test_training_reports_mature_signal_when_the_shared_scan_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)
    monkeypatch.setattr(
        "trader.training.infra.engine.BuildTrainingSamples",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("forced failure")),
    )

    result = _run_v3_training(tmp_path / "history", tmp_path / "train")

    assert result.status == "blocked"
    assert all(head.status == "blocked" for head in result.heads)
    assert all(head.failure_reasons == ("profile_training_failed",) for head in result.heads)
    assert [head.label_cutoff for head in result.heads] == [
        history.snapshot.calendar.open_dates[-6],
    ]


def test_training_does_not_open_a_second_snapshot_while_history_maintenance_is_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _cadence_history(tmp_path / "history")
    open_calls: list[Path] = []

    def open_history(path: Path, *, industry_snapshot, sqlite_policy) -> SimpleNamespace:
        open_calls.append(path)
        return history

    class BusyMaintenanceLock:
        def __init__(self, path: Path) -> None:
            self._path = path

        def __enter__(self) -> None:
            if self._path.name == ".history.lock":
                raise HistoryMaintenanceAlreadyRunningError("busy")

        def __exit__(self, *_args: object) -> None:
            pass

    monkeypatch.setattr("trader.training.infra.engine.SQLiteHistoryTrainingInputSnapshot.open", open_history)
    monkeypatch.setattr("trader.training.infra.engine.HistoryMaintenanceLock", BusyMaintenanceLock)

    result = _run_v3_training(tmp_path / "history", tmp_path / "train")

    assert all(head.failure_reasons == ("history_maintenance_running",) for head in result.heads)
    assert open_calls == [tmp_path / "history"]


def test_training_respects_the_history_repack_fence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    history = _cadence_history(tmp_path / "history")
    _patch_history(monkeypatch, history)
    monkeypatch.setattr(
        "trader.training.infra.engine.RequireHistoryRepackIdle",
        lambda _root: (_ for _ in ()).throw(HistoryPartitionRepackFenceError("fenced")),
    )

    result = _run_v3_training(tmp_path / "history", tmp_path / "train")

    assert all(head.failure_reasons == ("history_archive_repack_activation_pending",) for head in result.heads)


def test_training_window_and_sample_dates_preserve_the_frozen_tomorrow_contract() -> None:
    dates = tuple(date(2021, 1, 1) + timedelta(days=index) for index in range(1_600))
    split = BuildTrainingDateSplit(dates, parent_manifest_hash="a" * 64)
    window = TomorrowTrainingWindow(split)

    assert window.readable_dates.isdisjoint(split.point_in_time_holdout_dates)
    with pytest.raises(ValueError, match="point-in-time holdout"):
        window.require_readable((split.point_in_time_holdout_dates[0],))
    sample_day, next_day, indices = AlignedSampleDates(dates[:100], set(dates[:100]), frozenset(dates[:100]))[0]
    assert sample_day == dates[60]
    assert next_day == dates[61]
    assert indices == (60, 59, 57, 55, 40, 20, 0)


def test_training_uses_shared_exposure_contracts() -> None:
    momenta = ((1.0, 10.0), (3.0, 8.0), (2.0, 6.0), (8.0, 4.0))
    boards = ("main", "main", "star", "star")
    industries = ("bank", "software", "bank", "software")
    amounts = (10.0, 20.0, 15.0, 30.0)
    result = ResidualizeSampleDay(momenta, boards, industries, amounts)
    expected = tuple(
        ResidualizeExposure(
            tuple(row[offset] for row in momenta),
            boards,
            amounts,
            industries=industries,
            contract=TRAINED_HEAD_EXPOSURE_CONTRACT,
        )
        for offset in range(2)
    )

    assert result == expected


def test_training_exposure_features_do_not_change_when_peer_future_label_is_missing() -> None:
    day = date(2026, 1, 5)
    samples = tuple(
        _PendingSample(
            f"60000{index}",
            day,
            0,
            ("main", "chinext", "star")[index],
            f"industry-{index}",
            100_000_000.0 + index * 1_000_000.0,
            (0.01, 0.02, 0.03, *(value + index / 10 for value in (0.1, 0.2, 0.3, 0.4, 0.5))),
            10.0,
            [10.2] * 4,
        )
        for index in range(3)
    )
    before = _finalize_sample_day(samples, V2_D25_PROFILE, PredictionTarget(Strategy.D25, 100))
    samples[2].future_d25_closes[0] = None
    after = _finalize_sample_day(samples, V2_D25_PROFILE, PredictionTarget(Strategy.D25, 100))

    assert len(before) == 3 and len(after) == 3
    assert tuple(item.d25_hit for item in after) == (1, 1, None)
    assert all(item.d25_hit == 1 for item in before)
    assert before[0].features == after[0].features


def test_training_progress_rejects_impossible_counts() -> None:
    progress = TrainingProgress("history_conversion", "running", 50, 100, produced_units=40)
    assert progress.produced_units == 40
    with pytest.raises(ValueError, match="counts"):
        TrainingProgress("history_conversion", "running", 101, 100)
