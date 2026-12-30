"""A changed Tencent basis replaces one whole published window at a new sequence."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.configuration import HistorySyncConfigurationFixture
from tests.helpers.download.history.infra.history_sync import FakeSupplier
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.history_supplier_failure import HistorySupplierPendingError
from trader.download.domain.published_history import PublishedHistoryCell, PublishedHistorySide, PublishedHistoryWindow
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_download_index import HistoryDownloadIndex
from trader.download.infra.history_price_repair import HistoryPriceRepair
from trader.download.infra.history_prices import HistoryPricePartition
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.history_write_tuning import HistoryWriteTuning
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction

_DAYS = (date(2025, 12, 29), date(2025, 12, 30), date(2025, 12, 31), date(2026, 1, 2), date(2026, 1, 5))


def _now(day):
    return datetime.combine(day, datetime.min.time(), ZoneInfo("Asia/Shanghai")).replace(hour=20)


class _BasisSupplier(FakeSupplier):
    def __init__(self, days):
        super().__init__(days)
        self.seed_cutoff = days[-1]
        self.rebased = False
        self.failure = None
        self.requests = []
        self.suspended = frozenset()

    def load_context(self, as_of, sessions, **kwargs):
        context = super().load_context(as_of, sessions, **kwargs)
        self.expected = context.calendar.open_dates
        return replace(context, universe=context.universe[:1], st_evidence=context.st_evidence[:1])

    def fetch_tencent_window(self, security, dates):
        self.requests.append(dates)
        full_refresh = self.rebased and dates == self.expected
        if full_refresh and self.failure == "cancel":
            raise KeyboardInterrupt
        if full_refresh and self.failure == "transport":
            raise RuntimeError("supplier_query_failed")
        cells = []
        for day in dates:
            raw_price = 50.0 if self.rebased and day > self.seed_cutoff else 100.0
            qfq_price = 50.0 if self.rebased else 100.0
            suspended = day in self.suspended
            raw = PublishedHistorySide(
                security.code, day, "unadjusted", raw_price, raw_price, raw_price, raw_price,
                0.0 if suspended else 10000.0, 0.0 if suspended else 1000000.0,
                None, None, None, "suspended" if suspended else "trading",
            )
            qfq = replace(raw, adjustment="qfq", open_price=qfq_price, high_price=qfq_price, low_price=qfq_price, close_price=qfq_price)
            cells.append(PublishedHistoryCell(security.code, day, "supplier_marked_suspended" if suspended else "complete", raw, qfq))
        if full_refresh and self.failure == "missing":
            cells[0] = replace(cells[0], status="qfq_missing", qfq=None)
        if full_refresh and self.failure == "short":
            cells = cells[1:]
        if full_refresh and self.failure == "raw":
            cells[0] = replace(cells[0], unadjusted=replace(cells[0].unadjusted, high_price=101.0, close_price=101.0))
        window = PublishedHistoryWindow(security.code, tuple(cells))
        if full_refresh and self.failure == "pending":
            raise HistorySupplierPendingError(window, "tencent_qfq_invalid_price", dates[:1])
        return window

    def fetch_baostock_window(self, security, dates):
        raise RuntimeError("fixture_baostock_unavailable")


def _seed(tmp_path, supplier=None):
    days = _DAYS[:-1] if supplier is None else supplier.dates
    supplier = supplier or _BasisSupplier(days)
    config = HistorySyncConfigurationFixture(
        tmp_path / "history", tmp_path / "reference", sessions=len(days), reread_sessions=1, minimum_free_bytes=0,
    )
    assert RunHistoryFixture(config, supplier, clock=lambda: _now(days[-1])).state == "completed"
    policy = SQLitePolicyFixture()
    control = HistoryControlIndex(config.history_root / "catalog.sqlite3", sqlite_policy=policy)
    snapshot = control.load_state().published_snapshot
    reader = HistorySnapshotReader(config.history_root, sqlite_policy=policy)
    previous = reader.read_published_code_window("600001", days, snapshot)
    supplier.requests.clear()
    return supplier, config, control, reader, snapshot, previous


def test_basis_change_automatically_replaces_the_whole_current_window_and_keeps_old_snapshot(tmp_path):
    supplier, config, control, reader, old_snapshot, old_cells = _seed(tmp_path)
    supplier.dates, supplier.rebased = _DAYS, True
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == [_DAYS[-2:], _DAYS[1:]]
    current = control.load_state().published_snapshot
    assert current.sequence == old_snapshot.sequence + 1
    cells = reader.read_published_code_window("600001", _DAYS[1:], current)
    assert [cell.qfq.close_price for cell in cells] == [50.0] * 4
    assert reader.read_published_code_window("600001", _DAYS[:-1], old_snapshot) == old_cells
    # The oldest retained physical date lies outside this publication's calendar.
    assert reader.read_day(_DAYS[0], current)[0].cell == reader.read_day(_DAYS[0], old_snapshot)[0].cell
    assert HistoryPriceRepair(config.history_root, sqlite_policy=SQLitePolicyFixture()).source("600001", current.sequence) == "tencent"


@pytest.mark.parametrize("batched", (False, True))
def test_reexpansion_after_shorter_rebase_replaces_retained_prices(tmp_path, batched):
    days = tuple(date(2022, 1, 1) + timedelta(days=index) for index in range(801))
    supplier, config, control, reader, old, original = _seed(tmp_path, _BasisSupplier(days[:-1]))
    supplier.dates, supplier.rebased = days, True
    now = _now(days[-1])
    narrow = replace(config, sessions=500)
    assert RunHistoryFixture(narrow, supplier, clock=lambda: now).state == "completed"
    supplier.requests.clear()
    result = RunHistoryFixture(config, supplier, clock=lambda: now, batched_price_reads=batched)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == [days[1:]]
    current = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", days[1:], current)
    assert [cell.qfq.close_price for cell in cells] == [50.0] * 800
    assert reader.read_published_code_window("600001", days[:-1], old) == original


def test_corrected_listing_date_does_not_restore_a_pre_rebase_price(tmp_path):
    class ListingSupplier(_BasisSupplier):
        listed_on = _DAYS[0]

        def load_context(self, as_of, sessions, **kwargs):
            context = super().load_context(as_of, sessions, **kwargs)
            return replace(context, universe=(replace(context.universe[0], listed_on=self.listed_on),))

    supplier, config, control, reader, old, original = _seed(tmp_path, ListingSupplier(_DAYS[:-1]))
    supplier.dates, supplier.rebased, supplier.listed_on = _DAYS, True, _DAYS[2]
    now = _now(_DAYS[-1])
    assert RunHistoryFixture(config, supplier, clock=lambda: now).state == "completed"
    supplier.requests.clear()
    supplier.listed_on = _DAYS[1]
    result = RunHistoryFixture(config, supplier, clock=lambda: now)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == [_DAYS[1:]]
    current = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", _DAYS[1:], current)
    assert [cell.qfq.close_price for cell in cells] == [50.0] * 4
    assert reader.read_published_code_window("600001", _DAYS[:-1], old) == original


def test_reexpansion_on_baostock_replaces_the_window_without_early_tencent_recheck(tmp_path):
    class BaoStockSupplier(_BasisSupplier):
        def fetch_tencent_window(self, security, dates):
            self.events.append("tencent")
            raise RuntimeError("supplier_query_failed")

        def fetch_baostock_window(self, security, dates):
            self.events.append("baostock")
            return super().fetch_tencent_window(security, dates)

    supplier, config, control, reader, old, original = _seed(tmp_path, BaoStockSupplier(_DAYS[:-1]))
    supplier.dates, supplier.rebased = _DAYS, True
    now = _now(_DAYS[-1])
    assert RunHistoryFixture(config, supplier, clock=lambda: now).state == "completed"
    supplier.events.clear()
    supplier.requests.clear()
    result = RunHistoryFixture(replace(config, sessions=len(_DAYS)), supplier, clock=lambda: now)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.events == ["baostock"] and supplier.requests == [_DAYS]
    current = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", _DAYS, current)
    assert [cell.qfq.close_price for cell in cells] == [50.0] * len(_DAYS)
    assert reader.read_published_code_window("600001", _DAYS[:-1], old) == original


def test_failed_reexpansion_keeps_short_publication_until_successful_retry(tmp_path):
    supplier, config, control, reader, old, original = _seed(tmp_path)
    supplier.dates, supplier.rebased = _DAYS, True
    now = _now(_DAYS[-1])
    assert RunHistoryFixture(config, supplier, clock=lambda: now).state == "completed"
    narrow = control.load_state().published_snapshot
    wide = replace(config, sessions=len(_DAYS))
    supplier.requests.clear()
    supplier.failure = "transport"
    assert RunHistoryFixture(wide, supplier, clock=lambda: now).state == "failed"
    assert control.load_state().published_snapshot == narrow
    assert supplier.requests == [_DAYS]
    supplier.failure = None
    result = RunHistoryFixture(wide, supplier, clock=lambda: now)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    current = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", _DAYS, current)
    assert [cell.qfq.close_price for cell in cells] == [50.0] * len(_DAYS)
    assert reader.read_published_code_window("600001", _DAYS[:-1], old) == original


def test_unchanged_basis_keeps_incremental_requests_bounded(tmp_path):
    supplier, config, _control, _reader, _old_snapshot, _old_cells = _seed(tmp_path)
    supplier.dates = _DAYS
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == [_DAYS[-2:]]


@pytest.mark.parametrize("source_known", (False, True))
def test_whole_tencent_qfq_refresh_preserves_raw_facts_only_with_explicit_source(tmp_path, source_known):
    class QuoteSupplier(_BasisSupplier):
        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            if self.rebased:
                return window
            return replace(window, cells=tuple(
                replace(cell, unadjusted=replace(cell.unadjusted, preclose=125.0, pct_change=-20.0))
                if cell.trade_date == self.seed_cutoff else cell for cell in window.cells
            ))

    supplier = QuoteSupplier(_DAYS[:-1])
    supplier, config, control, reader, old_snapshot, old_cells = _seed(tmp_path, supplier)
    repair = HistoryPriceRepair(config.history_root, sqlite_policy=SQLitePolicyFixture())
    assert repair.source_codes("tencent") == frozenset({"600001"})
    if not source_known:
        with (
            SQLiteSession(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()) as connection,
            SQLiteTransaction(connection, immediate=True),
        ):
            connection.run("DELETE FROM price_source WHERE code=?", ("600001",))
    supplier.dates, supplier.rebased = _DAYS, True

    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))

    assert supplier.requests == [_DAYS[-2:], _DAYS[1:]]
    assert reader.read_published_code_window("600001", _DAYS[:-1], old_snapshot) == old_cells
    if source_known:
        assert result.state == "completed"
        current = control.load_state().published_snapshot
        cell = next(cell for cell in reader.read_published_code_window("600001", _DAYS[1:], current)
                    if cell.trade_date == _DAYS[-2])
        assert cell.unadjusted.preclose == 125.0 and cell.unadjusted.pct_change == -20.0
        assert cell.qfq.close_price == 50.0
    else:
        assert result.needs_retry
        assert repair.source_codes("tencent") == frozenset()


@pytest.mark.parametrize("failure", ("transport", "pending", "missing", "short", "raw"))
def test_failed_whole_window_never_commits_the_already_fetched_incompatible_tail(tmp_path, failure):
    supplier, config, control, reader, old_snapshot, old_cells = _seed(tmp_path)
    supplier.dates, supplier.rebased, supplier.failure = _DAYS, True, failure
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert result.needs_retry
    assert supplier.requests == [_DAYS[-2:], _DAYS[1:]]
    snapshot = control.load_state().published_snapshot
    assert reader.read_published_code_window("600001", _DAYS[:-1], old_snapshot) == old_cells
    if snapshot.data_cutoff == _DAYS[-1]:
        latest = reader.read_day(_DAYS[-1], snapshot)[0].cell
        assert latest.status != "complete" and latest.qfq is None
    else:
        assert result.state == "failed" and snapshot == old_snapshot
    with SQLiteSession(config.history_root / "catalog.sqlite3", SQLiteConnectionOptions(read_only=True), sqlite_policy=SQLitePolicyFixture()) as connection:
        assert connection.run("SELECT COUNT(*) FROM price_replacement").require_one()[0] == 0


def test_cancellation_before_whole_candidate_keeps_the_published_sequence_and_tail_pending(tmp_path):
    supplier, config, control, reader, old_snapshot, old_cells = _seed(tmp_path)
    supplier.dates, supplier.rebased, supplier.failure = _DAYS, True, "cancel"
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert result.state == "cancelled"
    assert control.load_state().published_snapshot == old_snapshot
    assert reader.read_published_code_window("600001", _DAYS[:-1], old_snapshot) == old_cells
    tasks = HistoryDownloadIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks()
    assert len(tasks) == 1 and not tasks[0].tencent_done


def test_cross_year_replacement_replays_after_interruption_without_a_second_supplier_request(tmp_path, monkeypatch):
    supplier, config, control, reader, old_snapshot, old_cells = _seed(tmp_path)
    supplier.dates, supplier.rebased = _DAYS, True
    original = HistoryPricePartition.replace_unpublished_code

    def interrupt_second_year(partition, revisions, sequence):
        if revisions[0].trade_date.year == 2026:
            raise RuntimeError("fixture_write_interrupted")
        return original(partition, revisions, sequence)

    monkeypatch.setattr(HistoryPricePartition, "replace_unpublished_code", interrupt_second_year)
    assert RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1])).state == "failed"
    assert control.load_state().published_snapshot == old_snapshot
    tasks = HistoryDownloadIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).tasks()
    assert not tasks[0].tencent_done
    supplier.requests.clear()
    monkeypatch.setattr(HistoryPricePartition, "replace_unpublished_code", original)
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == []
    snapshot = control.load_state().published_snapshot
    assert [cell.qfq.close_price for cell in reader.read_published_code_window("600001", _DAYS[1:], snapshot)] == [50.0] * 4
    assert reader.read_published_code_window("600001", _DAYS[:-1], old_snapshot) == old_cells


@pytest.mark.parametrize("interrupt", (False, True))
def test_tencent_rebase_keeps_known_priceless_suspensions_and_rechecks_inferences(tmp_path, monkeypatch, interrupt):
    from trader.infra.sqlite_codec import EncodeDate

    class Suspensions(_BasisSupplier):
        def fetch_tencent_window(self, security, dates):
            window = super().fetch_tencent_window(security, dates)
            cells = []
            for cell in window.cells:
                if cell.trade_date == _DAYS[1] and not self.rebased:
                    raw = PublishedHistorySide(
                        security.code, cell.trade_date, "unadjusted", None, None, None, None, None, None,
                        None, None, None, "suspended",
                    )
                    cell = replace(cell, status="supplier_marked_suspended", unadjusted=raw, qfq=replace(raw, adjustment="qfq"))
                elif cell.trade_date in _DAYS[1:3]:
                    cell = replace(cell, status="tencent_inferred_suspended", unadjusted=None, qfq=None)
                cells.append(cell)
            return replace(window, cells=tuple(cells))

    supplier, config, control, reader, old, original = _seed(tmp_path, Suspensions(_DAYS[:-1]))
    supplier.dates, supplier.rebased = _DAYS, True
    if interrupt:
        def stop(*args):
            raise RuntimeError("fixture_write_interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(HistoryPricePartition, "replace_unpublished_code", stop)
            assert RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1])).state == "failed"
        assert control.load_state().published_snapshot == old
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(_DAYS[-1]))
    assert not result.needs_retry and supplier.requests == [_DAYS[-2:], _DAYS[1:]]
    current = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", _DAYS[1:], current)
    assert cells[:2] == original[1:3]
    assert [cell.qfq.close_price for cell in cells[2:]] == [50.0, 50.0]
    assert reader.read_published_code_window("600001", _DAYS[:-1], old) == original
    with SQLiteSession(config.history_root / "catalog.sqlite3") as connection:
        assert [tuple(row) for row in connection.run(
            "SELECT trade_date,observation_sequence,checked_cutoff FROM download_inferred_suspension",
        )] == [(EncodeDate(_DAYS[2]), current.sequence, EncodeDate(_DAYS[-1]))]


def test_full_window_fallback_capacity_is_checked_before_dispatch(tmp_path):
    supplier, config, control, _reader, old_snapshot, _old_cells = _seed(tmp_path)
    supplier.dates, supplier.rebased = _DAYS, True
    result = RunHistoryFixture(
        config, supplier, clock=lambda: _now(_DAYS[-1]), write_tuning=HistoryWriteTuning(1, 2, 1, 2),
    )
    assert result.state == "failed" and supplier.requests == []
    assert control.load_state().published_snapshot == old_snapshot


def test_suspended_tail_without_a_price_anchor_uses_the_whole_window(tmp_path):
    days = tuple(date(2026, 10, 1) + timedelta(days=number) for number in range(10))
    supplier = _BasisSupplier(days)
    supplier.suspended = frozenset(days[-6:])
    supplier, config, control, reader, _old_snapshot, _old_cells = _seed(tmp_path, supplier)
    extra = days[-1] + timedelta(days=1)
    supplier.dates, supplier.rebased = (*days, extra), True
    result = RunHistoryFixture(config, supplier, clock=lambda: _now(extra))
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert supplier.requests == [(days[-1], extra), (*days[1:], extra)]
    snapshot = control.load_state().published_snapshot
    cells = reader.read_published_code_window("600001", (*days[1:], extra), snapshot)
    assert [cell.qfq.close_price for cell in cells if cell.status == "complete"] == [50.0] * 4
