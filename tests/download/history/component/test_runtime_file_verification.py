"""Normal download publication seeds the same cache used by runtime readers."""

from dataclasses import replace
from datetime import date

import pytest

from tests.helpers.download.configuration import HistorySyncConfigurationFixture
from tests.helpers.download.history.infra.history_sync import FakeSupplier, NOW
from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.download.qfq import QFQ_CONFIGURATION, QfqWindowFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.history_control import HistorySyncCheckpoint
from trader.download.infra import history_control_index, published_history_snapshot
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.published_history_snapshot import HddHistoryReadAhead, SQLitePublishedHistorySnapshot
from trader.download.infra.qfq_sqlite import SQLiteQfqWindowCache
from trader.infra.sqlite_publication import VerifySQLiteFile
from trader.infra.sqlite_verification_cache import SQLiteVerificationCache
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus


def test_history_download_publication_seeds_startup_cache_for_each_year(tmp_path, monkeypatch):
    root = tmp_path / "history"
    directory = tmp_path / "runtime" / "sqlite-verification"
    configuration = HistorySyncConfigurationFixture(
        root, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path / "reference",
    )
    publish_file = history_control_index.PublishSQLiteFile
    catalog_seals = []

    def publish(path, **options):
        catalog_seals.append(path)
        return publish_file(path, **options)

    monkeypatch.setattr(history_control_index, "PublishSQLiteFile", publish)
    result = RunHistoryFixture(
        configuration, FakeSupplier((date(2025, 12, 31), date(2026, 1, 1), date(2026, 1, 2))),
        clock=lambda: NOW, verification_cache=SQLiteVerificationCache(directory),
    )
    assert result.state == "completed"
    assert catalog_seals == [root / "catalog.sqlite3"]

    def forbidden(*_args):
        pytest.fail("startup must reuse the annual file hash saved by normal synchronization")

    monkeypatch.setattr("trader.infra.sqlite_publication._digest", forbidden)
    restarted = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture(), verification_cache=SQLiteVerificationCache(directory))
    manifest = restarted.manifest()
    assert manifest is not None
    windows = tuple(restarted.iter_windows(manifest, sessions=3))
    assert len(windows) == 2 and all(len(window.cells) == 3 for window in windows)

    reads = []
    prefetch = published_history_snapshot.PrefetchHistoryPricePages

    def record(path, check):
        reads.append(path.name)
        prefetch(path, check)

    monkeypatch.setattr(published_history_snapshot, "PrefetchHistoryPricePages", record)
    hdd = SQLitePublishedHistorySnapshot(
        root, sqlite_policy=SQLitePolicyFixture(), verification_cache=SQLiteVerificationCache(directory),
        read_ahead=HddHistoryReadAhead(lambda: 0.0),
    )
    assert hdd.read_windows(manifest, (windows[0].code,), sessions=3) == windows[:1]
    assert not reads
    assert tuple(hdd.iter_windows(manifest, sessions=3, codes=frozenset(manifest.universe_codes))) == windows
    assert reads == ["prices_2025.sqlite3", "prices_2026.sqlite3"]


def test_read_ahead_budget_keeps_verified_rows_and_cancellation_stops_the_scan(tmp_path, monkeypatch):
    root = tmp_path / "history"
    cache = SQLiteVerificationCache(tmp_path / "verification")
    configuration = HistorySyncConfigurationFixture(
        root, sessions=3, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path / "reference",
    )
    result = RunHistoryFixture(
        configuration, FakeSupplier((date(2026, 1, 30), date(2026, 2, 2), date(2026, 2, 3))),
        clock=lambda: NOW, verification_cache=cache,
    )
    assert result.state == "completed"
    now = 0.0
    reads = []

    def exhaust_budget(path, check):
        nonlocal now
        reads.append(path.name)
        now += 91
        check()
        pytest.fail("expired read-ahead must stop before another chunk")

    monkeypatch.setattr(published_history_snapshot, "PrefetchHistoryPricePages", exhaust_budget)
    reader = SQLitePublishedHistorySnapshot(
        root, sqlite_policy=SQLitePolicyFixture(), verification_cache=cache, read_ahead=HddHistoryReadAhead(lambda: now),
    )
    manifest = reader.manifest()
    assert manifest is not None
    expected = reader.read_windows(manifest, manifest.universe_codes, sessions=3)
    assert tuple(reader.iter_windows(manifest, sessions=3)) == expected
    assert reads == ["prices_2026.sqlite3"]

    def cancel_during_read():
        if len(reads) > 1:
            raise RuntimeError("history_preload_cancelled")

    with pytest.raises(RuntimeError, match="history_preload_cancelled"):
        tuple(reader.iter_windows(manifest, sessions=3, check=cancel_during_read))


def test_history_catalog_is_resealed_when_writer_changes_its_generation(tmp_path):
    path = tmp_path / "catalog.sqlite3"
    policy = SQLitePolicyFixture()
    cache = SQLiteVerificationCache(tmp_path / "file-verification")
    catalog = HistoryControlIndex(path, sqlite_policy=policy, verification_cache=cache)
    catalog.initialize()
    catalog.publish_file()
    receipt = path.with_suffix(".sqlite3.sha256")
    original = receipt.read_bytes()

    catalog.save_checkpoint(HistorySyncCheckpoint("a" * 64, 1, "completed", NOW, 1, 1, None))
    catalog.ensure_published_file()

    assert receipt.read_bytes() != original
    VerifySQLiteFile(path, sqlite_policy=policy, file_only=True)


def test_market_update_seeds_restart_cache_without_rehashing_rows_or_database(tmp_path, monkeypatch):
    path = tmp_path / "daily_window.sqlite3"
    directory = tmp_path / "runtime" / "sqlite-verification"
    cache = SQLiteVerificationCache(directory)
    primary = SQLiteQfqWindowCache(path, "v2", sqlite_policy=SQLitePolicyFixture(), verification_cache=cache)
    peer = SQLiteQfqWindowCache(path, "v3", sqlite_policy=SQLitePolicyFixture(), verification_cache=cache)
    window = QfqWindowFixture("600001")
    window = replace(window, cells=window.cells[-251:])
    dates = tuple(cell.trade_date for cell in window.cells)
    primary.replace_paired_windows(peer, (window,), "fixture", QFQ_CONFIGURATION, calendar=dates, completed_day=dates[-1])

    def forbidden(*_args):
        pytest.fail("unchanged market reads must not rehash stored rows or file bodies")

    monkeypatch.setattr("trader.infra.sqlite_publication._digest", forbidden)
    monkeypatch.setattr("trader.download.infra.qfq_sqlite._digest", forbidden)
    restarted = SQLiteQfqWindowCache(path, "v2", sqlite_policy=SQLitePolicyFixture(), verification_cache=SQLiteVerificationCache(directory))
    assert restarted.manifest() is not None
    assert restarted.read_code("600001").cells == window.cells


def test_normal_history_sync_automatically_injects_cache(tmp_path, monkeypatch):
    from trader import bootstrap
    from trader.infra.settings.data_paths import DataPaths
    from tests.helpers.shared.configuration import RuntimeSettingsFixture
    from tests.helpers.shared.reference_fixtures import PreparedFixture

    settings = replace(RuntimeSettingsFixture(), runtime_dir=tmp_path / "runtime", data_paths=DataPaths(tmp_path / "data"))
    monkeypatch.setattr(bootstrap, "LoadRuntimeSettings", lambda _: settings)
    monkeypatch.setattr(bootstrap, "BuildSQLitePolicy", lambda _: SQLitePolicyFixture())
    monkeypatch.setattr(bootstrap, "_prepare_reference", lambda *_, **__: PreparedFixture(NOW))
    def history(*_args, **options):
        assert options["verification_cache"].directory == settings.runtime_dir / "sqlite-verification"
        return HistoryMaintenanceStatus("completed", None, settings.data_paths.history, "tencent", None,
                                        "a" * 64, NOW.date(), NOW.date(), 0)

    monkeypatch.setattr(bootstrap, "ExecuteHistoryDownload", history)
    assert bootstrap.ExecuteSync(settings.config_path, "history").exit_code == 0
