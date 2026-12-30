from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import trader.training.infra.history.history_training_due as due_module
from scripts.download.history.history_sqlite_performance import InspectHistorySQLitePerformance
from tests.helpers.download.configuration import HistorySyncConfigurationFixture as HistorySyncConfiguration
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.download.qfq import PublishWindows
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import D25PublicationFixture, HistoryTrainingExpectationFixture
from tests.helpers.training.synthetic_history import FlatDailySide
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockCodeBatch,
    BaoStockCodeDownload,
    BaoStockDailyCell,
    BaoStockDailyFact,
    BaoStockIndustryInterval,
    BaoStockSourceVersions,
)
from trader.download.domain.history_control import (
    HistoryPublishedControlState,
    HistorySnapshot,
    HistorySnapshotPartition,
)
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.published_history import ProjectHistoryCell, PublishedHistoryWindow
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra import history_prices, price_columns
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_prices import HistoryPricePartition
from trader.download.infra.history_snapshot_inspection import (
    HistorySnapshotInspectionError,
    LoadPublishedHistorySnapshot,
)
from trader.download.infra.history_snapshot_reader import HistoryPartitionRevisionComparison
from trader.download.infra.published_history_snapshot import PublishedHistoryReadError, SQLitePublishedHistorySnapshot
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.infra.settings.models import HistoryPreloadSettings
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_publication import PublishSQLiteFile
from trader.recommendation.application.ports.market_data import MarketDataUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.market_data.shared_history_projection import SharedHistoryProjection
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.training_due import TrainingDueState
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.d25.labels import D25ReturnClass
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
from trader.training.infra.history.history_training_due import (
    EvaluateAllHistoryTrainingDue,
    EvaluateHistoryTrainingDue,
    HistoryTrainingDueQuery,
    PublishedTrainingState,
    _revised_dates_since_bundle,
)
from trader.training.infra.history.history_training_expectation import HistoryTrainingExpectation
from trader.training.infra.history.history_training_input import (
    HistoryTrainingInputError,
    SQLiteHistoryTrainingInputSnapshot,
)
from trader.training.infra.history.training_maintenance_index import TrainingMaintenanceIndex
from trader.training.infra.history.training_reminder_status import ReadTrainingReminderStatus
from trader.training.infra.tomorrow.training import OpenTomorrowHistoryInput

NOW = datetime(2026, 9, 10, 20, 30, tzinfo=ZoneInfo("Asia/Shanghai"))


class _Supplier:
    def __init__(self, dates: tuple[date, ...]) -> None:
        self._dates = dates

    def load_context(self, _as_of: date, sessions: int) -> HistorySupplierContext:
        return HistorySupplierContext(
            BaoStockCalendar(self._dates[-sessions:]),
            (ListedSecurity("600001", "样本", "main", date(2000, 1, 1), None, "test"),),
            BaoStockSourceVersions("test", "3.12", ()),
            (BaoStockIndustryInterval("600001", date(2000, 1, 1), None, "银行", "test"),),
            (HistoryStEvidence("600001", _as_of, "clear"),),
        )

    def fetch_code(self, security, dates):
        cells = tuple(
            BaoStockDailyCell(
                security.code,
                day,
                "complete",
                FlatDailySide(security.code, day, "unadjusted"),
                FlatDailySide(security.code, day, "qfq"),
            )
            for day in dates
        )
        return BaoStockCodeDownload(
            BaoStockCodeBatch(security.code, cells),
            tuple(BaoStockDailyFact(security.code, day, False) for day in dates),
        )

    def fetch_tencent_window(self, security, dates):
        return PublishedHistoryWindow(
            security.code,
            tuple(ProjectHistoryCell(cell) for cell in self.fetch_code(security, dates).batch.cells),
        )

    def fetch_baostock_raw(self, security, dates):
        value = self.fetch_code(security, dates)
        cells = tuple(replace(cell, qfq=None, status="qfq_missing") for cell in value.batch.cells)
        return BaoStockCodeDownload(BaoStockCodeBatch(security.code, cells), value.daily_facts)

    def fetch_baostock_window(self, security, dates):
        raise RuntimeError("fixture_baostock_unavailable")


@pytest.fixture(scope="module")
def prepared_history(tmp_path_factory: pytest.TempPathFactory):
    """Copy a closed seed; every writer receives independent database files."""
    seeds: dict[tuple[date, ...], tuple[Path, HistoryMaintenanceStatus]] = {}

    def prepare(root: Path, dates: tuple[date, ...]) -> HistoryMaintenanceStatus:
        if dates not in seeds:
            seed = tmp_path_factory.mktemp("published-history") / "history"
            configuration = HistorySyncConfiguration(
                seed,
                sessions=len(dates),
                reread_sessions=2,
                minimum_free_bytes=0,
                reference_root=(seed).parent / "reference",
            )
            result = RunHistoryFixture(configuration, _Supplier(dates), clock=lambda: NOW)
            assert result.state == "completed"
            seeds[dates] = seed, result
        seed, result = seeds[dates]
        # No hard links: corruption and append tests must not mutate another case.
        shutil.copytree(seed, root)
        shutil.copytree(seed.parent / "reference", root.parent / "reference")
        return replace(result, history_root=root)

    return prepare


@pytest.mark.parametrize("seal", ("valid", "missing", "mismatched", "wrong_sequence"))
def test_training_inputs_require_the_same_sealed_history_catalog(tmp_path, prepared_history, seal):
    root = tmp_path / "history"
    days = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    prepared_history(root, days)
    receipt = root / "catalog.sqlite3.sha256"
    policy = SQLitePolicyFixture()
    industry = CurrentIndustrySnapshotFixture(("600001",))
    if seal == "valid":
        expected = LoadPublishedHistorySnapshot(root, sqlite_policy=policy).snapshot
        assert OpenTomorrowHistoryInput(root, sqlite_policy=policy).state.snapshot == expected
        assert SQLiteHistoryTrainingInputSnapshot.open(root, industry_snapshot=industry, sqlite_policy=policy).published_snapshot == expected
        return
    if seal == "missing":
        receipt.unlink()
    elif seal == "mismatched":
        values = json.loads(receipt.read_bytes())
        values["database_sha256"] = "0" * 64
        receipt.write_text(json.dumps(values), encoding="utf-8")
    else:
        catalog = root / "catalog.sqlite3"
        with SQLiteSession(catalog, sqlite_policy=policy) as connection, SQLiteTransaction(connection, immediate=True):
            connection.run("UPDATE published_snapshot SET sync_sequence=sync_sequence+1 WHERE singleton=1")
        PublishSQLiteFile(catalog, sqlite_policy=policy)

    with pytest.raises(HistorySnapshotInspectionError, match="history_control_invalid"):
        LoadPublishedHistorySnapshot(root, sqlite_policy=policy)
    with pytest.raises(RuntimeError, match="history_manifest_unavailable") as tomorrow:
        OpenTomorrowHistoryInput(root, sqlite_policy=policy)
    with pytest.raises(HistoryTrainingInputError, match="history_manifest_unavailable") as d25:
        SQLiteHistoryTrainingInputSnapshot.open(root, industry_snapshot=industry, sqlite_policy=policy)
    assert str(tomorrow.value.__cause__) == str(d25.value.__cause__) == "history_control_invalid"


def test_monthly_training_input_binds_published_snapshot_and_counts_typed_rows(
    tmp_path: Path, monkeypatch, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    result = prepared_history(history_root, dates)

    assert result.state == "completed"
    expected_hash = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().snapshot_hash

    def fail_full_history_read(_self):
        raise AssertionError("training input must not load historical checkpoints")

    monkeypatch.setattr(HistoryControlIndex, "load_state", fail_full_history_read)
    history = SQLiteHistoryTrainingInputSnapshot.open(tmp_path / "history", industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())
    assert history.snapshot.snapshot_hash == expected_hash
    assert len(tuple(history.iter_training_rows(frozenset(dates)))) == len(dates)
    assert history.snapshot.label_cutoff == dates[-2]


def test_training_input_streams_rows_from_published_snapshot(tmp_path: Path, prepared_history) -> None:
    history_root = tmp_path / "history"
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    prepared_history(history_root, dates)
    history = SQLiteHistoryTrainingInputSnapshot.open(tmp_path / "history", industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())
    assert history.training_row_upper_bound(frozenset(dates)) >= 3
    rows = tuple(history.iter_training_rows(frozenset(dates)))
    assert len(rows) == 3
    fields = {item.name: item.unit for item in history.describe_frozen_daily_input().fields}
    with SQLiteSession(
        history_root / "prices_2026.sqlite3", SQLiteConnectionOptions(read_only=True), sqlite_policy=SQLitePolicyFixture(),
    ) as connection:
        first = connection.run(
            history_prices._TRAINING_RANGE_SQL,
            (EncodeDate(dates[0]), EncodeDate(dates[-1]), history.published_snapshot.sequence),
        ).fetchone()
    assert first is not None
    # The decoder checks both supplier flags and projects one verified cell status.
    columns = [key for key in first.keys() if key not in {"raw_trading_status", "qfq_trading_status"}]
    assert sorted("cell_status" if key == "status" else key for key in columns) == sorted(fields)
    assert fields["raw_volume"] == "shares" and "qfq_volume" not in fields
    assert fields["cell_status"] == "history_cell_status" and "trade_status" not in fields
    assert rows[0].point is not None and rows[0].point.raw_volume == first["raw_volume"] == 100.0
    assert rows[0].cell_status == "complete"


@pytest.mark.parametrize("change", ("missing", "lots", "extension"))
def test_snapshot_checks_reader_fields_before_a_training_scan(tmp_path, prepared_history, monkeypatch, change):
    root = tmp_path / "history"
    prepared_history(root, (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10)))
    if change == "missing":
        monkeypatch.setattr(price_columns, "PRICE_COLUMNS", tuple(
            column for column in price_columns.PRICE_COLUMNS if column != "raw_volume"
        ))
    else:
        fields = price_columns.PublishedTrainingFields()
        if change == "lots":
            fields = tuple(replace(item, unit="lots") if item.name == "raw_volume" else item for item in fields)
        else:
            fields = (*fields, replace(fields[0], name="supplier_extension"))
        monkeypatch.setattr("trader.training.infra.history.history_training_input.PublishedTrainingFields", lambda: fields)

    def read_input():
        return SQLiteHistoryTrainingInputSnapshot.open(
            root, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture(),
        )

    if change == "extension":
        assert fields[-1] in read_input().describe_frozen_daily_input().fields
    else:
        reason = "field_raw_volume_missing" if change == "missing" else "field_raw_volume_unit_invalid"
        with pytest.raises(HistoryTrainingInputError, match=reason):
            read_input()


def test_training_uses_one_current_mapping_for_old_dates_without_dated_fallback(tmp_path, monkeypatch, prepared_history):
    root = tmp_path / "history"
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    prepared_history(root, dates)
    current = CurrentIndustrySnapshotFixture(("600001",))

    def forbidden(*_args, **_kwargs):
        pytest.fail("current-group training must not read dated industry bindings")

    monkeypatch.setattr("trader.download.infra.history_reference_index.HistoryReferenceIndex.industry_on", forbidden)
    first = SQLiteHistoryTrainingInputSnapshot.open(root, industry_snapshot=current, sqlite_policy=SQLitePolicyFixture())
    assert dates[-1] < current.members[0].reference.effective_date
    assert {row.industry for row in first.iter_training_rows(frozenset(dates))} == {"capco:J66货币金融服务"}
    refreshed = replace(
        current, observed_at=current.observed_at + timedelta(days=1),
        refresh_after=current.refresh_after + timedelta(days=1), publication_hash="e" * 64,
    )
    same = SQLiteHistoryTrainingInputSnapshot.open(root, industry_snapshot=refreshed, sqlite_policy=SQLitePolicyFixture())
    changed = SQLiteHistoryTrainingInputSnapshot.open(
        root, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",), sectors=(("I65", "软件和信息技术服务业"),)),
        sqlite_policy=SQLitePolicyFixture(),
    )
    assert first.snapshot.snapshot_hash == same.snapshot.snapshot_hash == changed.snapshot.snapshot_hash
    assert first.snapshot.training_input_hash == same.snapshot.training_input_hash
    assert first.snapshot.training_input_hash != changed.snapshot.training_input_hash
    assert {row.industry for row in changed.iter_training_rows(frozenset(dates))} == {"capco:I65软件和信息技术服务业"}
    missing = SQLiteHistoryTrainingInputSnapshot.open(
        root, industry_snapshot=CurrentIndustrySnapshotFixture(()), sqlite_policy=SQLitePolicyFixture(),
    )
    assert not missing.has_industry_window(frozenset(dates), 1)
    assert all(row.industry is None for row in missing.iter_training_rows(frozenset(dates)))


def test_training_calendar_hash_is_reconstructible_without_changing_published_identity(
    tmp_path: Path, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    prepared_history(history_root, dates)
    control = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    published = control.load_published_state()
    assert published is not None

    history = SQLiteHistoryTrainingInputSnapshot.open(history_root, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())

    assert history.snapshot.calendar_hash == BaoStockCalendar(dates).content_hash
    assert history.snapshot.calendar_hash != published.snapshot.calendar_hash
    assert history.snapshot.snapshot_hash == published.snapshot.content_hash
    assert history.snapshot.source_identity_hash == published.snapshot.source_identity_hash
    assert history.published_snapshot == published.snapshot
    assert control.load_published_state() == published


def test_training_reader_uses_narrow_projection_without_rechecking_published_payloads(
    tmp_path: Path, monkeypatch, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = (date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10))
    prepared_history(history_root, dates)
    monkeypatch.setattr(
        "trader.download.infra.history_prices.RevisionFromColumns",
        lambda *_args, **_kwargs: pytest.fail("training must not run a separate row audit"),
    )
    history = SQLiteHistoryTrainingInputSnapshot.open(history_root, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())
    rows = tuple(history.iter_training_rows(frozenset(dates)))
    assert len(rows) == len(dates)
    assert all(row.point is not None for row in rows)


def test_training_input_streams_typed_rows_without_per_code_queries(tmp_path: Path, prepared_history) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(62))
    prepared_history(history_root, dates)
    history = SQLiteHistoryTrainingInputSnapshot.open(tmp_path / "history", industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())
    progress: list[int] = []

    rows = tuple(history.iter_training_rows(frozenset(dates), progress.append))

    assert tuple(row.trade_date for row in rows) == dates
    assert all(row.point is not None and row.industry == "capco:J66货币金融服务" for row in rows)
    assert progress[-1] == len(dates)
    assert history.training_row_upper_bound(frozenset(dates)) >= progress[-1]


def test_recommendation_reads_the_exact_snapshot_published_by_download(tmp_path: Path, prepared_history) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(251))
    result = prepared_history(history_root, dates)
    training = SQLiteHistoryTrainingInputSnapshot.open(history_root, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)), sqlite_policy=SQLitePolicyFixture())
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(history_root, sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=251,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(history_root, sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )

    history.initialize(cancelled=lambda: False)
    loaded = history.load(("600001",))
    status = history.status()

    assert status.snapshot_hash == result.snapshot_hash
    assert training.has_industry_window(frozenset(dates), 251)
    assert status.universe_rows == 1
    assert status.covered_rows == 1
    assert len(loaded["600001"]) == 20
    assert history.summaries(loaded, NOW)["600001"].sample_count == 251
    assert history.summaries(loaded, NOW)["600001"].profile.median_amount_20d == 1000.0


def test_old_published_manifest_remains_readable_after_published_history_advances(tmp_path, prepared_history):
    root = tmp_path / "history"
    dates = tuple(date(2026, 7, 12) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    reader = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    original = reader.manifest()
    original_rows = reader.read_windows(original, ("600001",), sessions=61)
    configuration = HistorySyncConfiguration(
        root, sessions=61, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path / "reference"
    )
    advanced = (*dates[1:], dates[-1] + timedelta(days=1))
    result = RunHistoryFixture(configuration, _Supplier(advanced), clock=lambda: NOW + timedelta(days=1))
    assert result.state == "completed"
    current = reader.manifest()
    assert current.snapshot_hash != original.snapshot_hash
    assert reader.read_windows(original, ("600001",), sessions=61) == original_rows
    assert tuple(reader.iter_windows(original, sessions=61)) == original_rows
    assert reader.manifest() == current


@pytest.mark.parametrize("codes", (frozenset(), frozenset({"600999"}), frozenset({"600001", "600999"})))
def test_filtered_snapshot_keeps_original_manifest_and_skips_empty_price_reads(tmp_path, prepared_history, monkeypatch, codes):
    root = tmp_path / "history"
    days = tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(3))
    prepared_history(root, days)
    source = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    manifest = source.manifest()
    original = source._reader.iter_published_range_by_code
    selected = codes.intersection(manifest.universe_codes)
    calls = []

    def read_selected(*args, **kwargs):
        assert kwargs["codes"] == selected
        calls.append(kwargs["codes"])
        yield from original(*args, **kwargs)

    monkeypatch.setattr(source._reader, "iter_published_range_by_code", read_selected)
    rows = tuple(source.iter_windows(manifest, sessions=3, codes=codes))
    assert tuple(row.code for row in rows) == tuple(sorted(selected))
    assert calls == ([selected] if selected else [])
    assert source.manifest() == manifest


def test_online_alignment_refuses_a_wholly_missing_source_day(tmp_path, prepared_history, monkeypatch):
    root = tmp_path / "history"
    days = tuple(date(2026, 9, 8) + timedelta(days=i) for i in range(3))
    prepared_history(root, days)
    source = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    read = source._reader.iter_published_range_by_code

    def missing_day(*args, **kwargs):
        yield from (row for row in read(*args, **kwargs) if row.trade_date != days[1])

    monkeypatch.setattr(source._reader, "iter_published_range_by_code", missing_day)
    with pytest.raises(PublishedHistoryReadError, match="source_day_missing"):
        tuple(source.iter_windows(source.manifest(), sessions=3))


def test_d25_heads_persist_distinct_due_states_and_startup_only_reads_them(tmp_path, prepared_history, monkeypatch):
    root = tmp_path / "history"
    dates = tuple(date(2026, 7, 12) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    catalog = root / "catalog.sqlite3"
    receipt = Path(f"{catalog}.sha256")
    published_bytes = catalog.read_bytes(), receipt.read_bytes()
    heads = EvaluateAllHistoryTrainingDue(root, tmp_path / "models", NOW, maintenance_path=tmp_path / "maintenance.sqlite3", load_expectation=HistoryTrainingExpectationFixture, sqlite_policy=SQLitePolicyFixture())
    assert {(head.profile_id, head.strategy) for head in heads} == {
        (profile, Strategy.D25) for profile in ("v2", "v3")
    }
    assert len({head.due.due_identity for head in heads}) == 2
    assert all(head.due.training_due and head.failure == "missing" for head in heads)
    assert (tmp_path / "maintenance.sqlite3").is_file()
    assert (catalog.read_bytes(), receipt.read_bytes()) == published_bytes
    assert all(head.due.current_label_cutoff == dates[-6] for head in heads)
    monkeypatch.setattr(
        TrainingMaintenanceIndex, "save_due_state", lambda *args: pytest.fail("startup must never save due state")
    )
    monkeypatch.setattr(
        due_module, "EvaluateHistoryTrainingDue", lambda *args: pytest.fail("startup must never calculate due state")
    )
    projection = PublishedTrainingState(root, tmp_path / "models", (), maintenance_path=tmp_path / "maintenance.sqlite3", owned_profile="v3", load_expectation=HistoryTrainingExpectationFixture, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    projection.initialize()
    assert tuple(head.due for head in projection.status()) == tuple(head.due for head in heads)
    assert all(head.owned == (head.profile_id == "v3") for head in projection.status())
    assert not any(head.restart_required for head in projection.status())
    monkeypatch.setattr(
        HistoryControlIndex, "load_published_state", lambda *args: pytest.fail("startup status must not reread history")
    )
    monkeypatch.setattr(
        due_module, "_inspect_profile", lambda *args: pytest.fail("startup status must not reread models")
    )
    projection.initialize()
    assert tuple(head.due for head in projection.status()) == tuple(head.due for head in heads)


def test_startup_without_a_maintenance_database_preserves_history_and_creates_no_files(tmp_path, prepared_history):
    root = tmp_path / "history"
    dates = tuple(date(2026, 7, 12) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    catalog = root / "catalog.sqlite3"
    receipt = Path(f"{catalog}.sha256")
    published_bytes = catalog.read_bytes(), receipt.read_bytes()
    maintenance_path = tmp_path / "training/maintenance.sqlite3"
    projection = PublishedTrainingState(
        root, tmp_path / "models", (),
        maintenance_path=maintenance_path,
        owned_profile="v3",
        load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: NOW,
        sqlite_policy=SQLitePolicyFixture(),
    )

    projection.initialize()
    reminder = ReadTrainingReminderStatus(
        root, NOW, maintenance_path=maintenance_path, sqlite_policy=SQLitePolicyFixture(),
    )

    assert len(projection.status()) == 2
    assert all(head.due is not None and head.due.training_due for head in projection.status())
    assert reminder.reason == "history_due_state_unavailable"
    assert not maintenance_path.parent.exists()
    assert (catalog.read_bytes(), receipt.read_bytes()) == published_bytes


def test_corrupt_model_keeps_valid_history_trainable_and_exposes_retraining_due(
    tmp_path, prepared_history, monkeypatch
):
    root = tmp_path / "history"
    dates = tuple(date(2026, 7, 12) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    for profile in (V2_D25_PROFILE, V3_D25_PROFILE):
        head = tmp_path / "models" / profile.output_directory / profile.heads[0].directory_name
        head.mkdir(parents=True)
        (head / "model.json").write_text("{broken")
        (head / "metadata.json").write_text("{}")
    with monkeypatch.context() as isolated:
        isolated.setattr(
            due_module, "EvaluateHistoryTrainingDue", lambda *_args: pytest.fail("download queried models")
        )
        result = RunHistoryFixture(
            HistorySyncConfiguration(
                root, tmp_path / "reference", sessions=61, reread_sessions=2, minimum_free_bytes=0
            ),
            _Supplier(dates),
            clock=lambda: NOW,
        )
    assert result.state == "already_current"
    assert result.published
    heads = EvaluateAllHistoryTrainingDue(root, tmp_path / "models", NOW, maintenance_path=tmp_path / "maintenance.sqlite3", load_expectation=HistoryTrainingExpectationFixture, sqlite_policy=SQLitePolicyFixture())
    assert len(heads) == 2
    assert all(head.failure == "corrupt" and head.due.training_due for head in heads)
    projection = PublishedTrainingState(root, tmp_path / "models", (), maintenance_path=tmp_path / "maintenance.sqlite3", owned_profile="v3", load_expectation=HistoryTrainingExpectationFixture, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    projection.initialize()
    assert tuple(head.due for head in projection.status()) == tuple(head.due for head in heads)


def test_recommendation_without_an_published_snapshot_is_pending_and_never_fabricates_history(tmp_path: Path) -> None:
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=61,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    restrictions: dict[str, set[str]] = {}

    assert history.load(("600001",), action_restrictions=restrictions) == {}
    assert history.status().state == "unavailable"
    assert restrictions == {"600001": {"history_data_pending"}}


def test_history_consumers_do_not_wait_for_background_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepared_history,
) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(61))
    prepared_history(history_root, dates)
    published = SQLitePublishedHistorySnapshot(history_root, sqlite_policy=SQLitePolicyFixture())
    manifest = published.manifest()
    assert manifest is not None
    short = SQLiteQfqWindowCache((tmp_path / "qfq") / "daily_window.sqlite3", "v3", sqlite_policy=SQLitePolicyFixture())
    window = published.read_windows(manifest, ("600001",), sessions=61)[0]
    PublishWindows(short, (window,), "tencent:fixture")
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(short),
        lookback_sessions=61,
        outcome_history=ReadPublishedHistoryUseCase(published),
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(short), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    old_manifest = short.manifest()
    assert old_manifest is not None
    # Publish a genuine new short-window identity while complete history stays stable.
    PublishWindows(short, (window,), "tencent:fixture-updated")
    new_manifest = short.manifest()
    assert new_manifest is not None and new_manifest.snapshot_hash != old_manifest.snapshot_hash
    original_windows = short.iter_windows
    entered, release = threading.Event(), threading.Event()

    def blocked_windows(manifest, *, sessions, codes=None, check=None):
        entered.set()
        assert release.wait(5)
        yield from original_windows(manifest, sessions=sessions, codes=codes, check=check)

    monkeypatch.setattr(short, "iter_windows", blocked_windows)
    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(history.initialize, cancelled=lambda: False)
        try:
            assert entered.wait(2)
            load = pool.submit(history.load, ("600001",))
            with pytest.raises(MarketDataUnavailableError, match="history_projection_loading"):
                load.result(timeout=2)
            assert history.status().snapshot_hash is None
            outcomes = pool.submit(history.read_outcome_bars, ("600001",), NOW)
            bars = outcomes.result(timeout=2)["600001"]
            assert len(bars) == 61
            assert bars[-1].trade_date == manifest.data_cutoff.isoformat()
            assert published.manifest() == manifest
            assert not refresh.done()
            # Online bars must never mask a corrupt independent settlement source.
            (history_root / "catalog.sqlite3").write_bytes(b"invalid")
            invalid_outcomes = pool.submit(history.read_outcome_bars, ("600001",), NOW)
            assert invalid_outcomes.result(timeout=2) == {}
            assert history.status().error_count == 1
            assert not history.cached(("600001",))
            assert not refresh.done()
        finally:
            release.set()
        assert refresh.result(timeout=2) is None
    assert history.status().snapshot_hash == new_manifest.snapshot_hash
    assert len(history.load(("600001",))["600001"]) == 20


def test_published_projection_and_outcomes_reuse_file_checksums(tmp_path, monkeypatch, prepared_history):
    from trader.infra import sqlite_publication
    root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    verified = []
    digest = sqlite_publication._digest

    def observed(path, size, check):
        verified.append(path.name)
        return digest(path, size, check)

    monkeypatch.setattr(sqlite_publication, "_digest", observed)
    published = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    manifest = published.manifest()
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(published),
        lookback_sessions=61,
        monotonic=time.monotonic,
        outcome_history=ReadPublishedHistoryUseCase(published),
        projection_owner=SharedHistoryProjection(
            ReadPublishedHistoryUseCase(published),
            monotonic=time.monotonic,
            settings=HistoryPreloadSettings(warn_after_seconds=300.0),
        ),
    )
    history.initialize(cancelled=lambda: False)
    assert sorted(verified) == ["catalog.sqlite3", "prices_2026.sqlite3"]
    assert len(published.read_windows(manifest, ("600001",), sessions=61)[0].cells) == 61
    assert history.read_outcome_bars(("600001",), NOW)
    assert sorted(verified) == ["catalog.sqlite3", "prices_2026.sqlite3"]


def test_deadline_bound_history_load_never_starts_a_history_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = SQLitePublishedHistorySnapshot(tmp_path / "history", sqlite_policy=SQLitePolicyFixture())
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(published), lookback_sessions=61, monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(
            ReadPublishedHistoryUseCase(published), monotonic=time.monotonic,
            settings=HistoryPreloadSettings(warn_after_seconds=300.0),
        ),
    )

    def unexpected_manifest():
        pytest.fail("market reads must not start archive verification")

    monkeypatch.setattr(published, "manifest", unexpected_manifest)
    restrictions: dict[str, set[str]] = {}
    assert history.load(("600001",), action_restrictions=restrictions) == {}
    assert restrictions == {"600001": {"history_data_pending"}}


def test_reference_change_invalidates_cached_published_snapshot(tmp_path, prepared_history):
    root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(61))
    prepared_history(root, dates)
    published = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    manifest = published.manifest()
    assert manifest is not None
    assert published.read_windows(manifest, ("600001",), sessions=61)
    reference_path = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).reference_path()
    # Keep the writer open so the corruption is visible only in the reference WAL.
    with SQLiteSession(reference_path) as connection:
        connection.run("PRAGMA journal_mode=WAL")
        with SQLiteTransaction(connection):
            connection.run("UPDATE security SET name='损坏名称'")
        with pytest.raises(RuntimeError, match="history_"):
            published.read_windows(manifest, ("600001",), sessions=61)


def test_recommendation_retains_the_last_valid_projection_when_the_history_becomes_unreadable(
    tmp_path: Path, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(61))
    prepared_history(history_root, dates)
    history = PublishedHistoryCache(
        ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(history_root, sqlite_policy=SQLitePolicyFixture())),
        lookback_sessions=61,
        monotonic=time.monotonic,
        projection_owner=SharedHistoryProjection(ReadPublishedHistoryUseCase(SQLitePublishedHistorySnapshot(history_root, sqlite_policy=SQLitePolicyFixture())), monotonic=time.monotonic, settings=HistoryPreloadSettings(warn_after_seconds=300.0)),
    )
    history.initialize(cancelled=lambda: False)
    before = history.entries()

    (history_root / "catalog.sqlite3").write_bytes(b"invalid")

    history.initialize(cancelled=lambda: False)
    assert history.entries() == before
    assert history.status().state == "published"
    assert history.status().error_count == 0


def test_history_sqlite_performance_diagnostic_is_bounded_and_never_writes_source_history(
    tmp_path: Path, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(70))
    prepared_history(history_root, dates)
    before = {
        path.relative_to(history_root): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*.sqlite3")
    }

    report = InspectHistorySQLitePerformance(history_root, 1, 1, 10, sqlite_policy=SQLitePolicyFixture())

    after = {
        path.relative_to(history_root): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in history_root.rglob("*.sqlite3")
    }
    assert before == after
    assert tuple(item.workload for item in report.queries) == (
        "startup_month_by_code",
        "latest_month",
        "single_code_window",
        "single_day_board",
        "training_projection",
        "published_price_gaps",
    )
    assert report.revision_write.requested_rows == 10
    assert report.revision_write.transaction_count == 1
    assert report.revision_write.seal_ms >= 0


def test_training_due_uses_the_published_snapshot_label_cutoff_and_marks_initial(
    tmp_path: Path, prepared_history
) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(history_root, dates)

    evaluation = EvaluateHistoryTrainingDue(
        HistoryTrainingDueQuery(
            history_root, tmp_path / "train", NOW, V3_D25_PROFILE,
            maintenance_path=tmp_path / "maintenance.sqlite3",
            industry_snapshot=CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW),
            expected_training_contract_hash="9" * 64,
        ), sqlite_policy=SQLitePolicyFixture()
    )

    assert evaluation is not None
    assert evaluation.state.reason == "initial_training_required"
    assert evaluation.state.current_label_cutoff == dates[-6]
    assert evaluation.state.training_due is True


def _publish_exit_revision(root: Path, snapshot: HistorySnapshot, day: date, close: float) -> HistorySnapshot:
    policy = SQLitePolicyFixture()
    prices = HistoryPricePartition(root / "prices_2026.sqlite3", 2026, day.month, sqlite_policy=policy)
    previous, = prices.read_day(day, snapshot_sequence=snapshot.sequence)
    assert previous.cell.qfq is not None
    adjusted = replace(previous.cell.qfq, high_price=close, close_price=close)
    sequence = snapshot.sequence + 1
    prices.save_revisions((replace(previous, first_seen_sequence=sequence, cell=replace(previous.cell, qfq=adjusted)),))
    months = tuple(partition.calendar_month for partition in snapshot.partitions)
    published = replace(snapshot, sequence=sequence, partitions=prices.seal_months(months, sequence))
    control = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=policy)
    control.publish_snapshot(published)
    control.publish_file()
    return published


@pytest.mark.parametrize("horizon", (2, 3, 4, 5))
def test_d25_due_compares_every_used_exit_and_invalidates_trading_day_dependants(tmp_path: Path, horizon: int) -> None:
    dates = tuple(date(2026, 9, day) for day in (1, 2, 3, 4, 7, 8, 9, 10, 11, 14, 15))
    if horizon == 2:
        dates = tuple(date(2026, 8, day) for day in (21, 24, 25, 26, 27, 28, 31)) + dates[:4]
    observed = NOW.replace(day=15)
    root = tmp_path / "history"
    configuration = HistorySyncConfiguration(
        root, tmp_path / "reference", sessions=len(dates), reread_sessions=2, minimum_free_bytes=0,
    )
    assert RunHistoryFixture(configuration, _Supplier(dates), clock=lambda: observed).state == "completed"
    policy = SQLitePolicyFixture()
    control = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=policy)
    original = control.load_state().published_snapshot
    assert original is not None
    position = len(dates) - 6 + horizon
    day = dates[position]
    baseline = _publish_exit_revision(root, original, day, 10.39)
    updated = _publish_exit_revision(root, baseline, day, 10.40)
    assert not _revised_dates_since_bundle(
        root, baseline, updated, dates, dates[position - 1], sqlite_policy=policy,
    )
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=observed)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    prices = HistoryPricePartition(root / "prices_2026.sqlite3", 2026, day.month, sqlite_policy=policy)
    for snapshot, expected in ((baseline, 1), (updated, 2)):
        exits = prices.read_code("600001", dates[-4], dates[-1], snapshot_sequence=snapshot.sequence)
        closes = tuple(row.cell.qfq.close_price for row in exits if row.cell.qfq is not None)
        assert D25ReturnClass(bundle.binding.target, 10.0, closes) == expected
    for profile in (V2_D25_PROFILE, V3_D25_PROFILE, V5_D25_PROFILE):
        query = HistoryTrainingDueQuery(
            root,
            tmp_path / "train",
            observed,
            profile,
            maintenance_path=tmp_path / "maintenance.sqlite3",
            industry_snapshot=industry,
            expected_training_contract_hash=bundle.binding.training_contract_hash,
            inspected=(replace(bundle, identity=replace(bundle.identity, profile_id=profile.profile_id)),),
        )
        due = EvaluateHistoryTrainingDue(query, sqlite_policy=policy)
        assert due is not None
        assert due.state.reason == "input_revision_due"
        assert due.state.baseline_label_cutoff == due.state.current_label_cutoff == dates[-6]
        assert due.revised_dates == (day,)
        assert due.invalidated_cache_dates == (*dates[position - 5:position - 1], *dates[position:])
        assert EvaluateHistoryTrainingDue(replace(query, persist=False), sqlite_policy=policy) == due
        missing = D25PublicationFixture("e" * 64, industry, baseline.data_cutoff, dates[-6])
        missing = replace(missing, identity=replace(missing.identity, profile_id=profile.profile_id))
        incomplete = EvaluateHistoryTrainingDue(replace(query, inspected=(missing,)), sqlite_policy=policy)
        assert incomplete is not None and incomplete.state.reason == "data_incomplete"
        assert not incomplete.revised_dates and not incomplete.invalidated_cache_dates


def test_startup_cannot_reuse_an_observation_without_exit_coverage(tmp_path, prepared_history, monkeypatch):
    root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(root, dates)
    policy = SQLitePolicyFixture()
    baseline = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=policy).load_state().published_snapshot
    assert baseline is not None
    updated = _publish_exit_revision(root, baseline, dates[-1], 10.40)
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    maintenance_path = tmp_path / "maintenance.sqlite3"
    maintenance = TrainingMaintenanceIndex(maintenance_path, sqlite_policy=policy)
    # A persisted observation from the narrower, signal-only comparison.
    prefix = CanonicalResearchHash((
        "v3", "d25", BuildTrainingInputHash(updated.content_hash, industry.content_hash), industry.content_hash,
        bundle.identity.metadata_hash, bundle.binding.training_contract_hash, False,
    ))[:32]
    receipt = CanonicalResearchHash((True, (), dates[-6]))[:16]
    previous = TrainingDueState(f"due-{prefix}:{receipt}", "not_due", dates[-6], dates[-6], 0, False, NOW)
    maintenance.save_due_state(previous)
    monkeypatch.setattr(
        due_module, "_inspect_profile", lambda _root, profile: ((bundle,), None) if profile == V3_D25_PROFILE else ((), "missing"),
    )
    projection = PublishedTrainingState(
        root,
        tmp_path / "train",
        (),
        owned_profile="v1",
        maintenance_path=maintenance_path,
        load_expectation=HistoryTrainingExpectationFixture,
        wall_clock=lambda: NOW,
        sqlite_policy=policy,
    )
    with monkeypatch.context() as only_metadata:
        only_metadata.setattr(due_module, "HistorySnapshotReader", lambda *_a, **_kw: pytest.fail("startup price scan"))
        projection.initialize()
    pending = next(item for item in projection.status() if item.profile_id == "v3")
    assert pending.due is None and pending.failure == "training_due_unavailable"
    unsupported = next(item for item in projection.status() if item.profile_id == "v1")
    assert unsupported.due is None and unsupported.failure == "training_cadence_unsupported"
    status, = EvaluateAllHistoryTrainingDue(
        root,
        tmp_path / "train",
        NOW,
        maintenance_path=maintenance_path,
        load_expectation=HistoryTrainingExpectationFixture,
        selected_profile=V3_D25_PROFILE,
        selected_target=bundle.binding.target,
        sqlite_policy=policy,
    )
    assert status.due is not None and status.due.reason == "input_revision_due"
    projection.refresh()
    assert next(item for item in projection.status() if item.profile_id == "v3").due == status.due
    assert maintenance.read_due_state(previous.due_identity) == previous


def test_resealing_unchanged_prices_cannot_mark_d25_due(tmp_path, prepared_history):
    root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(root, dates)
    policy = SQLitePolicyFixture()
    control = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=policy)
    baseline = control.load_state().published_snapshot
    assert baseline is not None
    prices = HistoryPricePartition(root / "prices_2026.sqlite3", 2026, 9, sqlite_policy=policy)
    sequence = baseline.sequence + 1
    updated = replace(baseline, sequence=sequence, partitions=(prices.seal(sequence),))
    assert updated.partitions != baseline.partitions
    control.publish_snapshot(updated)
    control.publish_file()
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    query = HistoryTrainingDueQuery(
        root,
        tmp_path / "train",
        NOW,
        V3_D25_PROFILE,
        maintenance_path=tmp_path / "maintenance.sqlite3",
        industry_snapshot=industry,
        expected_training_contract_hash=bundle.binding.training_contract_hash,
        inspected=(bundle,),
    )
    due = EvaluateHistoryTrainingDue(query, sqlite_policy=policy)
    assert due is not None and due.state.reason == "not_due"
    assert not due.revised_dates and not due.invalidated_cache_dates


def test_training_due_expands_revision_cache_invalidation_to_the_selected_profile_window(
    tmp_path: Path, prepared_history,
) -> None:
    history_root = tmp_path / "history"
    dates = tuple(date(2026, 1, 1) + timedelta(days=index) for index in range(253))
    prepared_history(history_root, dates)
    policy = SQLitePolicyFixture()
    baseline = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=policy).load_state().published_snapshot
    assert baseline is not None
    _publish_exit_revision(history_root, baseline, dates[0], 10.40)
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    for profile, sessions in ((V2_D25_PROFILE, 36), (V3_D25_PROFILE, 61), (V5_D25_PROFILE, 61)):
        query = HistoryTrainingDueQuery(
            history_root,
            tmp_path / "train",
            NOW,
            profile,
            maintenance_path=tmp_path / "maintenance.sqlite3",
            industry_snapshot=industry,
            expected_training_contract_hash=bundle.binding.training_contract_hash,
            inspected=(replace(bundle, identity=replace(bundle.identity, profile_id=profile.profile_id)),),
        )
        due = EvaluateHistoryTrainingDue(query, sqlite_policy=policy)
        assert due is not None and due.revised_dates == (dates[0],)
        assert due.invalidated_cache_dates == dates[:sessions + 1]


def test_normal_new_label_day_keeps_cadence_instead_of_forcing_snapshot_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    history_root = tmp_path / "history"
    configuration = HistorySyncConfiguration(
        history_root,
        sessions=9,
        reread_sessions=2,
        minimum_free_bytes=0,
        reference_root=(history_root).parent / "reference",
    )
    first_dates = tuple(date(2026, 9, day) for day in range(1, 10))
    first = RunHistoryFixture(configuration, _Supplier(first_dates), clock=lambda: NOW - timedelta(days=1))
    assert first.state == "completed"
    baseline = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert baseline is not None and baseline.data_cutoff == first_dates[-1]
    contract_hash = "9" * 64
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, first_dates[-6])
    later_dates = (*first_dates, date(2026, 9, 10))
    later = RunHistoryFixture(configuration, _Supplier(later_dates), clock=lambda: NOW)
    assert later.state == "completed"
    current = HistoryControlIndex(history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    assert current is not None and current.data_cutoff == later_dates[-1]
    assert current.content_hash != baseline.content_hash
    monkeypatch.setattr(due_module, "_current_bundle", lambda _root, _profile, _strategy: (bundle, False))
    monkeypatch.setattr(due_module, "_inspect_profile", lambda _root, profile: ((bundle,), None) if profile.profile_id == "v3" else ((), "missing"))
    projection = PublishedTrainingState(
        history_root, tmp_path / "train", (), owned_profile="v3",
        maintenance_path=tmp_path / "maintenance.sqlite3",
        load_expectation=HistoryTrainingExpectationFixture, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture(),
    )
    with monkeypatch.context() as only_metadata:
        only_metadata.setattr(due_module, "HistorySnapshotReader", lambda *_args, **_kwargs: pytest.fail("refresh must not scan prices"))
        projection.initialize()
    pending = next(item for item in projection.status() if item.profile_id == "v3" and item.strategy is Strategy.D25)
    assert pending.due is None and pending.failure == "training_due_unavailable"

    evaluation = EvaluateHistoryTrainingDue(
        HistoryTrainingDueQuery(
            history_root,
            tmp_path / "train",
            NOW,
            V3_D25_PROFILE,
            maintenance_path=tmp_path / "maintenance.sqlite3",
            expected_training_contract_hash=contract_hash,
            industry_snapshot=industry,
        ), sqlite_policy=SQLitePolicyFixture()
    )

    assert evaluation is not None
    assert evaluation.state.reason == "not_due"
    assert evaluation.state.matured_label_days_since_training == 1
    assert evaluation.revised_dates == ()
    with monkeypatch.context() as only_metadata:
        only_metadata.setattr(due_module, "HistorySnapshotReader", lambda *_args, **_kwargs: pytest.fail("refresh must not scan prices"))
        projection.refresh()
    refreshed = next(item for item in projection.status() if item.profile_id == "v3" and item.strategy is Strategy.D25)
    assert refreshed.due == evaluation.state


@pytest.mark.parametrize(
    ("change", "reason"),
    (("industry", "input_revision_due"), ("refresh", "not_due"), ("outside_universe", "not_due"),
     ("contract", "training_contract_due")),
)
def test_training_due_binds_current_industry_semantics_and_expected_contract(
    tmp_path, monkeypatch, prepared_history, change, reason,
):
    root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(root, dates)
    baseline = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    contract_hash = "9" * 64
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    monkeypatch.setattr(due_module, "_current_bundle", lambda *_args: (bundle, False))
    before = HistoryTrainingDueQuery(
        root, tmp_path / "train", NOW, V3_D25_PROFILE,
        maintenance_path=tmp_path / "maintenance.sqlite3",
        industry_snapshot=industry, expected_training_contract_hash=contract_hash,
    )
    previous = EvaluateHistoryTrainingDue(before, sqlite_policy=SQLitePolicyFixture())
    assert previous.state.reason == "not_due"
    if change == "industry":
        industry = CurrentIndustrySnapshotFixture(
            ("600001",), sectors=(("I65", "软件和信息技术服务业"),), observed_at=NOW,
        )
    elif change == "refresh":
        industry = replace(industry, observed_at=NOW + timedelta(hours=1), publication_hash="a" * 64)
    elif change == "outside_universe":
        industry = CurrentIndustrySnapshotFixture(("600001", "600002"), observed_at=NOW)
    else:
        contract_hash = "8" * 64
    monkeypatch.setattr(due_module, "_inspect_profile", lambda _root, profile: ((bundle,), None) if profile.profile_id == "v3" else ((), "missing"))
    expectation = HistoryTrainingExpectation(
        industry, ((Strategy.D25, contract_hash),), profile=V3_D25_PROFILE,
    )
    projection = PublishedTrainingState(
        root, tmp_path / "train", (), owned_profile="v3",
        maintenance_path=tmp_path / "maintenance.sqlite3",
        load_expectation=lambda _profile, _as_of: expectation,
        wall_clock=lambda: NOW + timedelta(hours=2), sqlite_policy=SQLitePolicyFixture(),
    )
    with monkeypatch.context() as only_metadata:
        only_metadata.setattr(due_module, "HistorySnapshotReader", lambda *_args, **_kwargs: pytest.fail("startup must not scan prices"))
        projection.initialize()
    projected = next(item for item in projection.status() if item.profile_id == "v3" and item.strategy is Strategy.D25)
    assert projected.due.reason == reason
    current = EvaluateHistoryTrainingDue(
        replace(before, observed_at=NOW + timedelta(hours=2), industry_snapshot=industry,
                expected_training_contract_hash=contract_hash),
        sqlite_policy=SQLitePolicyFixture(),
    )
    assert current.state.reason == reason
    assert current.state.training_due is (change in {"industry", "contract"})
    assert current.state.input_revision is (change == "industry")
    assert (current.state.due_identity == previous.state.due_identity) is (change in {"refresh", "outside_universe"})
    assert not current.revised_dates and not current.invalidated_cache_dates


def test_selected_d25_maintenance_excludes_an_old_target_after_failed_retraining(tmp_path, prepared_history, monkeypatch):
    root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(root, dates)
    policy = SQLitePolicyFixture()
    snapshot = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=policy).load_state().published_snapshot
    industry = CurrentIndustrySnapshotFixture(("600001",), observed_at=NOW)
    old = D25PublicationFixture(snapshot.content_hash, industry, snapshot.data_cutoff, dates[-6])
    monkeypatch.setattr(due_module, "_inspect_profile", lambda *_args: ((old,), None))

    def observe(target):
        status, = EvaluateAllHistoryTrainingDue(
            root, tmp_path / "models", NOW, selected_profile=V3_D25_PROFILE, selected_target=target,
            maintenance_path=tmp_path / "maintenance.sqlite3", load_expectation=HistoryTrainingExpectationFixture,
            sqlite_policy=policy,
        )
        return status

    previous = observe(old.binding.target)
    assert previous.disk == old.identity and previous.due.reason == "not_due"
    changed = observe(PredictionTarget(Strategy.D25, 200))
    assert changed.disk is None and changed.publication_observation_failure == "d25_probability_target_mismatch"
    assert changed.due.training_due and changed.due.baseline_label_cutoff is None
    assert observe(old.binding.target) == previous


def test_missing_expected_inputs_are_unknown_without_forcing_a_training_due(tmp_path):
    def unavailable(_profile, _observed_at):
        raise FileNotFoundError("missing configuration or current industry")

    statuses = EvaluateAllHistoryTrainingDue(
        tmp_path / "history", tmp_path / "models", NOW,
        maintenance_path=tmp_path / "maintenance.sqlite3",
        load_expectation=unavailable, sqlite_policy=SQLitePolicyFixture(),
    )
    assert all(item.due is None and item.failure == "training_inputs_unavailable" for item in statuses)


def test_due_identity_includes_the_old_training_population_industry_projection(tmp_path, prepared_history, monkeypatch):
    root = tmp_path / "history"
    dates = tuple(date(2026, 9, day) for day in range(1, 11))
    prepared_history(root, dates)
    control = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    state = control.load_state()
    published = control.load_published_state()
    old_universe = replace(
        published.universe,
        securities=(*published.universe.securities, replace(published.universe.securities[0], code="600002")),
    )
    baseline = replace(published.snapshot, sequence=published.snapshot.sequence + 1, universe_hash=old_universe.content_hash)
    current = replace(published.snapshot, sequence=baseline.sequence + 1)
    state = replace(
        state, universes=(*state.universes, old_universe), snapshots=(*state.snapshots, baseline, current),
        snapshot_hash=current.content_hash,
    )
    published = HistoryPublishedControlState(current, published.source, published.calendar, published.universe)
    monkeypatch.setattr(HistoryControlIndex, "load_state", lambda _self: state)
    monkeypatch.setattr(HistoryControlIndex, "load_published_state", lambda _self: published)
    monkeypatch.setattr(due_module, "_revised_dates_since_bundle", lambda *_args, **_kwargs: ())
    industry = CurrentIndustrySnapshotFixture(("600001", "600002"), observed_at=NOW)
    bundle = D25PublicationFixture(baseline.content_hash, industry, baseline.data_cutoff, dates[-6])
    monkeypatch.setattr(due_module, "_current_bundle", lambda *_args: (bundle, False))
    query = HistoryTrainingDueQuery(
        root, tmp_path / "train", NOW, V3_D25_PROFILE,
        maintenance_path=tmp_path / "maintenance.sqlite3",
        industry_snapshot=industry, expected_training_contract_hash="9" * 64,
    )
    previous = EvaluateHistoryTrainingDue(query, sqlite_policy=SQLitePolicyFixture())
    assert previous.state.reason == "not_due"
    changed = CurrentIndustrySnapshotFixture(
        ("600001", "600002"), sectors=(("J66", "货币金融服务"), ("I65", "软件和信息技术服务业")), observed_at=NOW,
    )
    assert changed.project(("600001",)).content_hash == industry.project(("600001",)).content_hash
    expectation = HistoryTrainingExpectation(changed, ((Strategy.D25, "9" * 64),), profile=V3_D25_PROFILE)
    monkeypatch.setattr(due_module, "_inspect_profile", lambda _root, profile: ((bundle,), None) if profile.profile_id == "v3" else ((), "missing"))
    projection = PublishedTrainingState(
        root, tmp_path / "train", (), owned_profile="v3", load_expectation=lambda _profile, _at: expectation,
        maintenance_path=tmp_path / "maintenance.sqlite3",
        wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture(),
    )
    with monkeypatch.context() as only_metadata:
        only_metadata.setattr(due_module, "HistorySnapshotReader", lambda *_args, **_kwargs: pytest.fail("startup must not scan prices"))
        projection.initialize()
    projected = next(item for item in projection.status() if item.profile_id == "v3" and item.strategy is Strategy.D25)
    assert projected.due.reason == "input_revision_due"
    current_due = EvaluateHistoryTrainingDue(replace(query, industry_snapshot=changed), sqlite_policy=SQLitePolicyFixture())
    assert current_due.state.reason == "input_revision_due"
    assert current_due.state.due_identity != previous.state.due_identity
    assert current_due.state.due_identity == projected.due.due_identity


def test_revision_detection_compares_semantic_rows_only_in_changed_months(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dates = tuple(date(2026, 9, day) for day in range(1, 6))
    baseline = HistorySnapshot(
        1,
        dates[-1],
        dates[-2],
        "a" * 64,
        "b" * 64,
        "c" * 64,
        (HistorySnapshotPartition("prices_2026.sqlite3", "d" * 64, 1, calendar_month=9),),
    )
    current_snapshot = HistorySnapshot(
        2,
        dates[-1],
        dates[-2],
        "a" * 64,
        "b" * 64,
        "c" * 64,
        (HistorySnapshotPartition("prices_2026.sqlite3", "e" * 64, 1, calendar_month=9),),
    )

    class _HistoryInput:
        def __init__(self, _root: Path, *, sqlite_policy) -> None:
            pass

        def revised_dates(
            self,
            _start: date,
            _end: date,
            comparison: HistoryPartitionRevisionComparison,
        ) -> tuple[date, ...]:
            assert comparison.physical_reference == current_snapshot.partitions[0]
            assert comparison.before_sequence == baseline.sequence
            assert comparison.after_sequence == current_snapshot.sequence
            return (dates[2],)

    monkeypatch.setattr("trader.training.infra.history.history_training_due.HistorySnapshotReader", _HistoryInput)

    assert _revised_dates_since_bundle(tmp_path, baseline, current_snapshot, dates, dates[-2], sqlite_policy=SQLitePolicyFixture()) == (dates[2],)


pytestmark = [pytest.mark.slow_history, pytest.mark.slow_migration]
