"""Same-cutoff history requests must respect the published calendar and listing dates."""

from dataclasses import replace
from datetime import timedelta

from tests.helpers.download.history.history_supplier_router import (
    Baseline,
    BuildCurrentUniverse,
    BuildHistoryRouter,
    Prices,
)
from tests.helpers.download.history.infra.history_sync import (
    NOW,
    BuildHistoryConfiguration,
    ReadHistorySnapshot,
)
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.infra import history_sync_io
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader


def test_complete_500_session_publication_expands_once_and_resumes_without_refetch(tmp_path, monkeypatch):
    days = tuple(NOW.date() - timedelta(days=offset) for offset in range(800, 0, -1))

    first, second = BuildCurrentUniverse("600001", "600002")
    prices = Prices()
    supplier = BuildHistoryRouter(Baseline(days), prices, (first, replace(second, listed_on=days[250])))
    narrow = replace(BuildHistoryConfiguration(tmp_path), sessions=500, reread_sessions=7)
    wide = replace(narrow, sessions=800)
    assert RunHistoryFixture(narrow, supplier, clock=lambda: NOW).published
    before = ReadHistorySnapshot(tmp_path)
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    old_rows = reader.read_day(days[300], before)
    prices.calls.clear()

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(history_sync_io, "PublishHistorySnapshot", interrupt)
        assert RunHistoryFixture(wide, supplier, clock=lambda: NOW).state == "cancelled"
        assert sorted(prices.calls) == [days[:300] + days[-7:], days[250:300] + days[-7:]]
        prices.calls.clear()
        assert RunHistoryFixture(wide, supplier, clock=lambda: NOW).state == "cancelled"
        assert ReadHistorySnapshot(tmp_path) == before

    assert RunHistoryFixture(wide, supplier, clock=lambda: NOW).published
    after = ReadHistorySnapshot(tmp_path)
    assert after.sequence == before.sequence + 1 and after.data_cutoff == before.data_cutoff
    assert len(reader.read_day(days[0], after)) == len(reader.read_day(days[249], after)) == 1
    assert len(reader.read_day(days[250], after)) == 2
    assert reader.read_day(days[300], before) == reader.read_day(days[300], after) == old_rows
    for configuration in (wide, narrow, wide):
        assert RunHistoryFixture(configuration, supplier, clock=lambda: NOW).state == "already_current"
        assert ReadHistorySnapshot(tmp_path) == after
    assert prices.calls == []


def test_wider_calendar_is_published_without_requesting_pre_listing_prices(tmp_path):
    days = tuple(NOW.date() - timedelta(days=offset) for offset in range(6, 0, -1))

    prices = Prices()
    security, = BuildCurrentUniverse("600001")
    supplier = BuildHistoryRouter(Baseline(days), prices, (replace(security, listed_on=days[-2]),))
    configuration = BuildHistoryConfiguration(tmp_path)
    assert RunHistoryFixture(configuration, supplier, clock=lambda: NOW).published
    prices.calls.clear()
    wider = replace(configuration, sessions=len(days))
    assert RunHistoryFixture(wider, supplier, clock=lambda: NOW).published
    control = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    state = control.load_published_state()
    assert state is not None and state.calendar.open_dates == days
    assert prices.calls == []
