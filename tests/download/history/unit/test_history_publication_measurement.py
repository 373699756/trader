from __future__ import annotations

from tests.helpers.shared.tool_cli import BuildToolCommands, ParseBusinessOptions, ParseToolArguments

import cProfile
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from scripts.core.paths import PROJECT_ROOT
from scripts.download.history.history_publication_measurement import HistoryPublicationMeasurement
from scripts.download.history.history_publication_measurement import ProfilePublishedHistory
from scripts.download.history.history_write_benchmark import HistoryFixtureSupplier
from scripts.download.history.history_write_benchmark import MeasureHistoryWrites
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.infra.download_settings import LoadHistorySyncConfiguration
from trader.download.infra.history_prices import HistoryPricePartition
from trader.bootstrap import ExecuteHistorySync
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_publication import SqlitePublicationError, VerifySQLiteFile
from trader.infra.sqlite_verification_cache import SQLiteVerificationCache


def _published_fixture(directory: Path) -> Path:
    days = tuple(date(2025, 12, 29) + timedelta(days=index) for index in range(8))
    policy = SQLitePolicyFixture()
    supplier = HistoryFixtureSupplier(days, 2, sqlite_policy=policy)
    config = replace(
        LoadHistorySyncConfiguration(PROJECT_ROOT, DataPaths(directory / "data")),
        history_root=directory / "history", sessions=len(days), minimum_free_bytes=0,
    )
    supplier.publish_reference(config.reference_root / "company_st.sqlite3", len(days))
    result = ExecuteHistorySync(
        config,
        supplier,
        clock=lambda: supplier.sync_at,
        sqlite_policy=policy,
    )
    assert result.state == "completed" and result.data_cutoff == days[-1]
    return config.history_root


def test_real_republication_uses_copies_and_preserves_input_bytes(tmp_path: Path) -> None:
    root = _published_fixture(tmp_path)
    inputs = {path: path.read_bytes() for path in root.iterdir() if path.is_file()}
    report = ProfilePublishedHistory(root, sqlite_policy=SQLitePolicyFixture())
    assert report["status"] == "passed"
    summary = report["summary"]
    assert summary["fixture"] is False
    assert len(summary["files"]) == 3
    assert all(item["counts_and_bytes_equal"] for item in summary["files"])
    assert {path: path.read_bytes() for path in inputs} == inputs
    publication = summary["publication"]
    assert publication["performance_acceptance"] is False
    annual = [item for item in publication["phases"] if item["phase"] == "annual_seal"]
    assert {item["file"] for item in annual} == {"prices_2025.sqlite3", "prices_2026.sqlite3"}
    assert all(item["operation_calls"]["_digest"] == 1 for item in annual)
    assert all(item["operation_calls"]["PublishSQLiteFile"] == 1 for item in annual)
    assert all(item["primitive_seconds"]["sha256_update"] > 0 for item in annual)
    assert all(item["primitive_seconds"]["sqlite_execute_fetch"] > 0 for item in annual)
    assert all(item["primitive_seconds"]["fsync"] > 0 for item in annual)


def test_missing_source_receipt_is_rejected_without_signing_it(tmp_path: Path) -> None:
    root = _published_fixture(tmp_path)
    receipt = root / "prices_2025.sqlite3.sha256"
    receipt.unlink()
    before = (root / "prices_2025.sqlite3").read_bytes()
    with pytest.raises(SqlitePublicationError, match="file_missing"):
        ProfilePublishedHistory(root, sqlite_policy=SQLitePolicyFixture())
    assert not receipt.exists()
    assert (root / "prices_2025.sqlite3").read_bytes() == before


def test_sync_profile_records_one_catalog_seal_and_keeps_original_results() -> None:
    baseline = MeasureHistoryWrites(2, 5, sqlite_policy=SQLitePolicyFixture())
    profiled = MeasureHistoryWrites(2, 5, sqlite_policy=SQLitePolicyFixture(), publication_profile=True)
    assert baseline["status"] == profiled["status"] == "passed"
    before = baseline["summary"]["cases"]
    after = profiled["summary"]["cases"]
    assert [(item["case"], item["rows"], item["publication_hash"], item["requests"]) for item in before] == [
        (item["case"], item["rows"], item["publication_hash"], item["requests"]) for item in after
    ]
    initial = after[0]
    assert initial["sync_seconds"] <= initial["seconds"] + 0.001
    phases = initial["publication"]["phases"]
    catalog, = (item for item in phases if item["phase"] == "catalog_seal")
    sealed, = (item for item in phases if item["phase"] == "file_seal" and item["file"] == "catalog.sqlite3")
    assert catalog["completed"] and sealed["completed"]
    assert sealed["parent_id"] == catalog["id"]
    assert catalog["operation_calls"]["PublishSQLiteFile"] == 1
    assert len(sealed["database_sha256"]) == 64
    assert any(item["phase"] == "annual_seal" and item["parent_id"] is not None for item in phases)


def test_measurement_preserves_runtime_cache_through_each_publication_path(tmp_path, monkeypatch) -> None:
    path = tmp_path / "prices_2026.sqlite3"
    cache = SQLiteVerificationCache(tmp_path / "runtime")
    prices = HistoryPricePartition(path, 2026, 1, sqlite_policy=SQLitePolicyFixture(), verification_cache=cache)
    prices.initialize()
    measurement = HistoryPublicationMeasurement(profiler=False)
    with measurement:
        references = prices.seal_months((1, 2), 1, fingerprint_before_statistics=True)
        assert prices.changed_months_since(references) == frozenset()
        prices.seal_months((1,), 1)

    def forbidden(*_args):
        pytest.fail("diagnostic wrappers must preserve the producer's reusable file digest")

    monkeypatch.setattr("trader.infra.sqlite_publication._digest", forbidden)
    VerifySQLiteFile(path, sqlite_policy=SQLitePolicyFixture(), verification_cache=SQLiteVerificationCache(cache.directory))
    assert any(phase["phase"] == "change_probe" for phase in measurement.report()["phases"])


def _current_profiler() -> object | None:
    hook = sys.getprofile()
    if hook is None and sys.version_info >= (3, 12):
        return sys.monitoring.get_tool(sys.monitoring.PROFILER_ID)
    return hook


def test_cancellation_restores_hooks_and_profiler() -> None:
    seal = HistoryPricePartition.seal_months
    previous = _current_profiler()
    measurement = HistoryPublicationMeasurement()
    with pytest.raises(KeyboardInterrupt), measurement, measurement.phase("cancel", "history"):
        raise KeyboardInterrupt
    assert HistoryPricePartition.seal_months is seal
    assert _current_profiler() is previous
    assert measurement.report()["phases"][0]["completed"] is False


def test_external_profiler_is_neither_replaced_nor_disabled() -> None:
    with cProfile.Profile():
        previous = _current_profiler()
        assert previous is not None
        with HistoryPublicationMeasurement() as measurement, measurement.phase("outer", "external") as record:
            assert not record["profile_owned_here"]
        assert _current_profiler() is previous
    assert _current_profiler() is None


def test_parallel_phases_keep_distinct_parent_stacks() -> None:
    barrier = Barrier(2)
    measurement = HistoryPublicationMeasurement()

    def measure(label: str) -> None:
        with measurement.phase("outer", label):
            barrier.wait(timeout=5)
            with measurement.phase("inner", label):
                assert _current_profiler() is not None
        assert sys.getprofile() is None

    with measurement, ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(measure, ("first", "second")))
    assert _current_profiler() is None
    phases = measurement.report()["phases"]
    assert len({item["id"] for item in phases}) == 4
    owners = [item for item in phases if item["profile_owned_here"]]
    if "process_profile_owner_id" in phases[0]:
        assert len(owners) == 1 and all(item["process_profile_owner_id"] == owners[0]["id"] for item in phases)
    else:
        assert len(owners) == 2
    assert all("operation_calls" in owner and "primitive_seconds" in owner for owner in owners)
    for child in (item for item in phases if item["phase"] == "inner"):
        assert phases[child["parent_id"]]["file"] == child["file"]
        assert child["profile_owned_here"] is False


def test_unified_entrypoint_passes_only_explicit_publication_profile(tmp_path: Path) -> None:
    selection = ["download", "history", "write"]
    arguments = [*selection, "--history-publication-profile", "--history-root", str(tmp_path)]
    options = ParseBusinessOptions(ParseToolArguments(arguments))
    command = BuildToolCommands(options)[0]
    assert "--publication-profile" in command.argv
    assert command.argv[command.argv.index("--history-root") + 1] == str(tmp_path)
    assert command.argv[command.argv.index("--runtime-config") + 1] == str(options.runtime_config)
    plain = ParseBusinessOptions(ParseToolArguments(selection))
    assert "--publication-profile" not in BuildToolCommands(plain)[0].argv
    fixture = ParseBusinessOptions(ParseToolArguments([*selection, "--history-publication-profile"]))
    assert "--history-root" not in BuildToolCommands(fixture)[0].argv
    with pytest.raises(ValueError, match="layout comparison"):
        ParseBusinessOptions(ParseToolArguments([*arguments, "--baseline-checkout", str(tmp_path)]))
    with pytest.raises(SystemExit) as error:
        ParseToolArguments([
            "infra", "database", "baseline", "--history-publication-profile",
        ])
    assert error.value.code == 2
