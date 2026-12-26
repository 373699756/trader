from __future__ import annotations

from tests.helpers.shared.configuration import SQLitePolicyFixture

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tests.helpers.download.history_fixtures import RunHistoryFixture
from tests.helpers.shared.reference_fixtures import PublishHistoryReferenceFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.download.history.infra.history_sync import NOW, FakeSupplier
from tests.helpers.download.history.history_supplier_router import Baseline, Prices, BuildCurrentUniverse
from trader.download.application.read_published_history import ReadPublishedHistoryUseCase
from trader.download.domain.baostock_daily import BaoStockIndustryInterval
from trader.download.domain.history_reference import HistoryReferenceSnapshot, HistoryStEvidence
from trader.download.domain.history_sync import HistoryStCheckProgress, HistoryStEligibilitySummary
from tests.helpers.download.configuration import HistorySyncConfigurationFixture as HistorySyncConfiguration
from trader.download.domain.published_history import PublishedHistoryCell, PublishedHistoryWindow
from trader.download.domain.security_eligibility import IsStSecurityName
from trader.download.infra.history_control_index import HistoryControlIndex
from trader.download.infra.history_reference_index import (
    HistoryReferenceIndex,
    ReadHistoryReference,
)
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader
from trader.download.infra.history_st_source import HistoryStNameSource, ParseNameHistorySt
from trader.download.infra.history_supplier_router import HistorySupplierRouter
from trader.download.infra.published_history_snapshot import PublishedHistoryReadError, SQLitePublishedHistorySnapshot
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.sqlite_codec import EncodeDate, EncodeHash
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction


@pytest.mark.parametrize(
    ("names", "expected"),
    (
        ("ST自仪(ST自仪Ｂ) SST自仪 自仪股份 上海临港", "ever_st"),
        ("*ST金科 金科股份", "ever_st"),
        ("ＳＴ公司 正常", "ever_st"),
        ("平安银行 深发展A", "clear"),
    ),
)
def test_name_history_keeps_delisted_st_names(names, expected):
    html = f'<td>证券简称更名历史：</td><td colspan="3">{names}</td>'
    assert ParseNameHistorySt("600848", "上海临港", date(2026, 10, 9), html).status == expected


@pytest.mark.parametrize(
    "text",
    (
        "maintenance",
        "<td>证券简称更名历史：</td><td>--</td>",
        "<td>证券简称更名历史：</td><td>－－</td>",
        "<td>证券简称更名历史：</td><td> \t\n </td>",
        "<td>证券简称更名历史：</td><td><br/><span></span></td>",
        "<td>证券简称更名历史：</td><td>&nbsp;&#160;</td>",
        "<td>证券简称更名历史：</td><td>\u3000\u00a0</td>",
    ),
)
def test_missing_name_history_never_means_clear(text):
    with pytest.raises(ValueError):
        ParseNameHistorySt("600848", "上海临港", date(2026, 10, 9), text)


@pytest.mark.parametrize("current_name", ("青岛特锐", "*ST测试"))
def test_empty_name_history_never_infers_history_from_the_current_name(current_name):
    html = '<td>证券简称更名历史：</td><td colspan="3"></td>'

    with pytest.raises(ValueError, match="history_st_name_history_empty"):
        ParseNameHistorySt("300001", current_name, date(2026, 10, 10), html)


@pytest.mark.parametrize(
    ("name", "expected"),
    (("ST豆神", True), ("*ST仕净", True), ("ＳＴ公司", True), ("S*ST公司", True), ("正常公司", False)),
)
def test_st_name_rule_normalizes_current_and_historical_evidence(name, expected):
    assert IsStSecurityName(name) is expected


def test_st_filter_downloads_unknown_without_claiming_verified_non_st(tmp_path):
    from tests.helpers.download.history.history_supplier_router import PrepareHistoryReference, HistorySyncAfter

    dates = (date(2026, 9, 8), date(2026, 9, 9))
    reference = PrepareHistoryReference(BuildCurrentUniverse("600001", "600002", "600003"), dates)
    reference = replace(
        reference,
        st_evidence=tuple(
            replace(item, status=status)
            for item, status in zip(reference.st_evidence, ("clear", "ever_st", "unknown"), strict=True)
        ),
    )

    class RecordingPrices(Prices):
        def load_history_context(self, as_of, sessions, universe, *, calendar):
            assert tuple(item.code for item in universe) == ("600001", "600003")
            return super().load_history_context(as_of, sessions, universe, calendar=calendar)

    config = HistorySyncConfiguration(
        tmp_path, sessions=2, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    baseline, prices = Baseline(dates), RecordingPrices()
    result = RunHistoryFixture(
        config,
        HistorySupplierRouter(baseline, prices, reference),
        clock=lambda: HistorySyncAfter(dates[-1]),
    )
    assert result.state == "completed"
    assert baseline.calls == []
    published = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_published_state()
    assert tuple(item.code for item in published.universe.securities) == ("600001", "600003")
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    rows = reader.read_day(dates[-1], published.snapshot)
    assert {row.code: row.is_st for row in rows} == {"600001": False, "600003": None}
    assert reference.st_evidence[-1].status == "unknown"


@pytest.mark.parametrize("initial_state", ("pending", "published"))
def test_expanded_unknown_population_reuses_prices_and_resumes_only_new_stock(tmp_path, monkeypatch, initial_state):
    import trader.download.domain.prepared_reference as prepared_module
    from tests.helpers.download.history.history_supplier_router import PrepareHistoryReference, HistorySyncAfter

    dates = tuple(date(2026, 9, day) for day in (7, 8, 9, 10, 11, 14))
    reference = PrepareHistoryReference(BuildCurrentUniverse("600001", "600002", "600003"), dates)
    reference = replace(reference, st_evidence=tuple(
        replace(item, status=status)
        for item, status in zip(reference.st_evidence, ("clear", "unknown", "ever_st"), strict=True)
    ))
    config = HistorySyncConfiguration(
        tmp_path / "history", sessions=6, reread_sessions=2, minimum_free_bytes=0,
        reference_root=tmp_path / "reference",
    )
    requests = []

    class RecordingPrices(Prices):
        def fetch_window(self, security, requested, **kwargs):
            requests.append((security.code, requested))
            return super().fetch_window(security, requested, **kwargs)

    select_download = prepared_module.SelectEligibleSecurities

    def select_verified(universe, evidence):
        verified = {item.code for item in evidence if item.status == "clear"}
        return tuple(item for item in select_download(universe, evidence) if item.code in verified)

    cancelled = False

    class Progress:
        def publish(self, event):
            nonlocal cancelled
            if initial_state == "pending" and event.stage == "tencent_history" and event.current_item == "600001" and event.state == "completed":
                cancelled = True

    with monkeypatch.context() as previous_policy:
        previous_policy.setattr(prepared_module, "SelectEligibleSecurities", select_verified)
        first = RunHistoryFixture(
            config, HistorySupplierRouter(Baseline(dates), RecordingPrices(), reference),
            clock=lambda: HistorySyncAfter(dates[-1]), progress=Progress(), cancel_requested=lambda: cancelled,
        )
    assert first.state == ("cancelled" if initial_state == "pending" else "completed"), first.reason
    control = HistoryControlIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    recorded = control.load_state()
    assert tuple(len(item.securities) for item in recorded.universes) == (1,)
    copied = HistoryControlIndex(
        tmp_path / "identity-copy" / "catalog.sqlite3",
        reference_path=config.reference_root / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture(),
    )
    copied.initialize()
    recorded_reference = ReadHistoryReference(
        config.history_root / "catalog.sqlite3", recorded.sources[0].supplier_contract[12:76],
        sqlite_policy=SQLitePolicyFixture(),
    )
    copied.save_inputs((recorded.sources[0], recorded.calendars[0], recorded.universes[0]), recorded_reference, reference.identity)
    assert copied.load_state().universes == recorded.universes
    original_snapshot = control.load_published_state()
    prices_path = config.history_root / "prices_2026.sqlite3"
    with SQLiteSession(prices_path) as connection:
        original_rows = tuple(tuple(row) for row in connection.run(
            "SELECT * FROM daily_price_revision WHERE code='600001' ORDER BY trade_date,revision_id"
        ))
    assert len(original_rows) == len(dates)

    requests.clear()
    resumed = RunHistoryFixture(
        config, HistorySupplierRouter(Baseline(dates), RecordingPrices(), reference),
        clock=lambda: HistorySyncAfter(dates[-1]),
    )
    assert resumed.state == "completed", resumed.reason
    assert requests == [("600002", dates)]
    published = control.load_published_state()
    assert tuple(item.code for item in published.universe.securities) == ("600001", "600002")
    with SQLiteSession(prices_path) as connection:
        assert tuple(tuple(row) for row in connection.run(
            "SELECT * FROM daily_price_revision WHERE code='600001' ORDER BY trade_date,revision_id"
        )) == original_rows
    if original_snapshot is not None:
        reader = HistorySnapshotReader(config.history_root, sqlite_policy=SQLitePolicyFixture())
        assert {row.code for row in reader.read_day(dates[-1], original_snapshot.snapshot)} == {"600001"}
    requests.clear()
    current = RunHistoryFixture(
        config, HistorySupplierRouter(Baseline(dates), RecordingPrices(), reference),
        clock=lambda: HistorySyncAfter(dates[-1]),
    )
    assert current.state == "already_current" and requests == []
    next_day = date(2026, 9, 15)
    extended = (*dates, next_day)
    advanced = replace(
        PrepareHistoryReference(reference.official_universe, extended),
        st_evidence=tuple(replace(item, checked_on=next_day) for item in reference.st_evidence),
    )
    updated = RunHistoryFixture(
        config, HistorySupplierRouter(Baseline(extended), RecordingPrices(), advanced), clock=lambda: HistorySyncAfter(next_day),
    )
    assert updated.state == "completed", updated.reason
    assert sorted(requests) == [(code, (*dates[-2:], next_day)) for code in ("600001", "600002")]


def test_unknown_tencent_date_breaks_training_window_and_is_refetched(tmp_path):
    dates = tuple(date(2026, 7, 1) + timedelta(days=i) for i in range(125))
    gap = dates[61]

    class Sparse(FakeSupplier):
        def fetch_tencent_window(self, security, requested):
            window = super().fetch_tencent_window(security, requested)
            if security.code != "600001":
                return window
            return replace(
                window,
                cells=tuple(
                    PublishedHistoryCell(security.code, day, "unknown_missing", None, None) if day == gap else cell
                    for day, cell in zip(requested, window.cells, strict=True)
                ),
            )

    config = HistorySyncConfiguration(
        tmp_path, sessions=125, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    result = RunHistoryFixture(config, Sparse(dates, industry="bank"), clock=lambda: NOW)
    assert result.state == "completed" and result.unresolved_price_cells == 1
    control = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture())
    snapshot = control.load_state().published_snapshot
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    rows = tuple(reader.iter_training_rows(
        snapshot, dates, {"600001"}, industry_snapshot=CurrentIndustrySnapshotFixture(("600001",)),
    ))
    assert next(row for row in rows if row.trade_date == gap).point is None
    assert reader.read_day(gap, snapshot)[0].cell.status == "unknown_missing"
    resumed = FakeSupplier(dates, industry="bank")
    result = RunHistoryFixture(config, resumed, clock=lambda: NOW)
    assert result.state == "completed" and result.unresolved_price_cells == 0
    assert resumed.calls == [("600001", (gap, *dates[-5:]))]
    assert reader.read_day(gap, snapshot)[0].cell.status == "unknown_missing"


def test_tencent_missing_dates_publish_without_baostock_recovery(tmp_path):
    dates = (date(2026, 9, 8), date(2026, 9, 9))

    class Missing(FakeSupplier):
        def fetch_tencent_window(self, security, requested):
            return PublishedHistoryWindow(
                security.code,
                tuple(PublishedHistoryCell(security.code, day, "unknown_missing", None, None) for day in requested),
            )

    config = HistorySyncConfiguration(
        tmp_path, sessions=2, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    supplier = Missing(dates)
    first = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert first.state == "completed" and first.unresolved_price_cells == 4
    assert "baostock_prices" not in supplier.events
    second = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert second.state == "completed" and second.unresolved_price_cells == 4


def test_reference_files_validate_hash_and_preserve_dated_industries(tmp_path):
    code = "600001"
    reference = HistoryReferenceSnapshot(
        (code,),
        (
            BaoStockIndustryInterval(code, date(2020, 1, 1), date(2023, 1, 1), "bank", "csrc"),
            BaoStockIndustryInterval(code, date(2023, 1, 1), None, "finance", "csrc"),
        ),
        (HistoryStEvidence(code, date(2026, 10, 9), "clear"),),
    )
    path = tmp_path / "catalog.sqlite3"
    reference_path = tmp_path / "company_st.sqlite3"
    publication_id = PublishHistoryReferenceFixture(reference_path, reference)
    control = HistoryControlIndex(path, reference_path=reference_path, sqlite_policy=SQLitePolicyFixture())
    control.initialize()
    control.save_reference(reference, publication_id)
    assert ReadHistoryReference(path, reference.content_hash, sqlite_policy=SQLitePolicyFixture()) == reference
    with SQLiteSession(path) as connection:
        rows = connection.run(
            "SELECT code,start_date,end_date,industry,classification FROM history_industry ORDER BY start_date"
        ).fetchall()
    assert [tuple(row) for row in rows] == [
        (code, EncodeDate(date(2020, 1, 1)), EncodeDate(date(2023, 1, 1)), "bank", "csrc"),
        (code, EncodeDate(date(2023, 1, 1)), None, "finance", "csrc"),
    ]
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("UPDATE history_industry SET industry='changed'")
    with pytest.raises(ValueError):
        ReadHistoryReference(path, reference.content_hash, sqlite_policy=SQLitePolicyFixture())


def test_reference_index_requires_a_continuous_industry_window() -> None:
    code = "600001"
    dates = tuple(date(2022, 9, 1) + timedelta(days=offset) for offset in range(300))
    covered = HistoryReferenceSnapshot(
        (code,),
        (
            BaoStockIndustryInterval(code, dates[0], date(2023, 1, 1), "bank", "csrc"),
            BaoStockIndustryInterval(code, date(2023, 1, 1), None, "finance", "csrc"),
        ),
        (HistoryStEvidence(code, dates[-1], "clear"),),
    )
    current_only = replace(
        covered,
        industry_intervals=(BaoStockIndustryInterval(code, dates[-1], None, "finance", "csrc"),),
    )

    assert HistoryReferenceIndex(covered).has_industry_window((code,), dates, 251)
    assert not HistoryReferenceIndex(covered).has_industry_window(
        (code,), dates, 251, anchor_dates=frozenset(dates[:100])
    )
    assert HistoryReferenceIndex(covered).has_industry_window((code,), dates, 251, anchor_dates=frozenset(dates[-1:]))
    assert not HistoryReferenceIndex(current_only).has_industry_window((code,), dates, 251)


def test_generated_reference_uses_the_injected_data_root(tmp_path):
    from trader.infra.settings.data_paths import DataPaths

    paths = DataPaths(tmp_path / "data")
    assert paths.reference_database == paths.reference / "company_st.sqlite3"


def test_st_checkpoints_cache_clear_and_permanently_keep_ever_st(tmp_path):
    from trader.infra.workers import InjectedExecutor

    calls = []

    class Response:
        def __init__(self, names):
            self.content = f"<td>证券简称更名历史：</td><td>{names}</td>".encode("gb18030")

        def raise_for_status(self):
            pass

        def close(self):
            pass

    def get(url, **kwargs):
        calls.append(url)
        assert kwargs["timeout"] == 15.0
        return Response("*ST曾用 正常公司" if "600002" in url else "正常公司")

    source = HistoryStNameSource(
        SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture()),
        lambda: nullcontext(SimpleNamespace(get=get)),
        InjectedExecutor(None),
        lambda: False,
        report=lambda *_: None,
    )
    universe = BuildCurrentUniverse("600001", "600002")
    as_of = date(2026, 10, 9)
    assert tuple(item.status for item in source.fetch(universe, as_of)) == ("clear", "ever_st")
    assert source.fetch(universe, as_of)
    assert len(calls) == 2
    assert source.fetch(universe, as_of + timedelta(days=1))
    assert len(calls) == 3 and "600001" in calls[-1]


def test_changed_key_checkpoint_returns_ever_st_committed_after_warm_read(tmp_path, monkeypatch):
    from scripts.download.history.st_checkpoint_comparison import _ChangedCodeCheckpoints
    from trader.infra.workers import InjectedExecutor

    day = date(2026, 10, 9)
    path = tmp_path / "company_st.sqlite3"
    writer = SQLiteReferenceIndex(path, sqlite_policy=SQLitePolicyFixture())
    clear = HistoryStEvidence("600001", day, "clear")
    permanent = replace(clear, status="ever_st")
    writer.merge_st((clear,))
    reader = _ChangedCodeCheckpoints(path, sqlite_policy=SQLitePolicyFixture())
    read = reader.read_st

    def read_before_concurrent_commit():
        snapshot = read()
        writer.merge_st((permanent,), snapshot)
        return snapshot

    monkeypatch.setattr(reader, "read_st", read_before_concurrent_commit)
    source = HistoryStNameSource(reader, lambda: pytest.fail("unexpected supplier call"), InjectedExecutor(None),
                                 lambda: False, report=lambda *_: None)
    assert source.fetch(BuildCurrentUniverse("600001"), day) == (permanent,)
    assert writer.read_st() == (permanent,)


def test_st_checkpoint_comparison_accepts_baseline_self_comparison(monkeypatch):
    from scripts.download.history import st_checkpoint_comparison as comparison

    monkeypatch.setattr(comparison, "_ChangedCodeCheckpoints", SQLiteReferenceIndex)
    monkeypatch.setattr(comparison, "_measure", lambda *_: {})
    report = comparison.CompareStCheckpoints(SQLitePolicyFixture())

    assert report["status"] == "passed" and report["findings"] == []
    assert len(report["summary"]["alternating_pairs"]) == 5
    expected = {"unknown": ("clear", 1), "ever_st": ("ever_st", 0), "clear": ("clear", 0)}
    cases = {case["concurrent_status"]: case for case in report["summary"]["concurrent_cases"]}
    assert cases.keys() == expected.keys()
    for status, (final_status, calls) in expected.items():
        case = cases[status]
        baseline = case["full_checkpoints"]
        assert case["changed_keys"] == baseline and case["differing_fields"] == []
        assert baseline["source_fixture_calls"] == calls and baseline["returned"] == baseline["persisted"]
        assert {item["code"]: item["status"] for item in baseline["returned"]} == {"600001": "ever_st", "600002": final_status}


def test_st_checkpoint_comparison_refuses_timing_if_another_writers_evidence_is_lost(monkeypatch):
    from scripts.download.history import st_checkpoint_comparison as comparison

    class DiscardsCommitReceipt(SQLiteReferenceIndex):
        def merge_st(self, incoming, observed=(), *, requested_codes_only=False):
            super().merge_st(incoming, observed, requested_codes_only=requested_codes_only)
            return incoming

    monkeypatch.setattr(comparison, "_ChangedCodeCheckpoints", DiscardsCommitReceipt)
    monkeypatch.setattr(comparison, "_measure", lambda *_: pytest.fail("incorrect candidate must not be timed"))
    report = comparison.CompareStCheckpoints(SQLitePolicyFixture())

    assert report["status"] == "failed" and report["summary"]["alternating_pairs"] == []
    cases = {case["concurrent_status"]: case for case in report["summary"]["concurrent_cases"]}
    assert "persisted" in cases["unknown"]["differing_fields"]
    assert "source_fixture_calls" in cases["ever_st"]["differing_fields"]
    assert "source_fixture_calls" in cases["clear"]["differing_fields"]
    assert len(report["findings"]) == 3
    assert all(item["severity"] == "error" and item["code"] == "st_checkpoint_concurrency_mismatch" and item["evidence"]
               for item in report["findings"])


def test_missing_reference_fails_closed_for_training(tmp_path):
    from trader.download.infra.history_snapshot_reader import HistorySnapshotReadError

    dates = tuple(date(2026, 7, 1) + timedelta(days=i) for i in range(65))
    config = HistorySyncConfiguration(
        tmp_path, sessions=65, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    assert RunHistoryFixture(config, FakeSupplier(dates, industry="bank"), clock=lambda: NOW).state == "completed"
    snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_published_state().snapshot
    reader = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    current_industry = CurrentIndustrySnapshotFixture(("600001",))
    assert tuple(reader.iter_training_rows(snapshot, dates, {"600001"}, industry_snapshot=current_industry))
    source = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).read_source(snapshot.source_identity_hash)
    with SQLiteSession(tmp_path / "catalog.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run(
            "DELETE FROM reference_binding WHERE reference_hash=?", (EncodeHash(source.supplier_contract[12:76]),)
        )
    with pytest.raises(HistorySnapshotReadError, match="history_reference_unavailable"):
        tuple(HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).iter_training_rows(
            snapshot, dates, {"600001"}, industry_snapshot=current_industry,
        ))


def test_pinned_history_reuses_verified_catalog_and_rejects_unpublished_reference_changes_in_wal(tmp_path, monkeypatch):
    import trader.download.infra.published_history_snapshot as publication

    dates = (date(2026, 9, 8), date(2026, 9, 9))
    config = HistorySyncConfiguration(
        tmp_path, sessions=2, reread_sessions=2, minimum_free_bytes=0, reference_root=tmp_path.parent / "reference"
    )
    assert RunHistoryFixture(config, FakeSupplier(dates, industry="bank"), clock=lambda: NOW).state == "completed"
    loads = []
    load = publication.LoadPublishedHistorySnapshot

    def observed(*args, **kwargs):
        loads.append(True)
        return load(*args, **kwargs)

    monkeypatch.setattr(publication, "LoadPublishedHistorySnapshot", observed)
    reader = SQLitePublishedHistorySnapshot(tmp_path, sqlite_policy=SQLitePolicyFixture())
    manifest = reader.manifest()
    assert manifest is not None
    first = reader.read_windows(manifest, ("600001",), sessions=2)
    assert first and first == reader.read_windows(manifest, ("600001",), sessions=2)
    earlier = reader.read_range(manifest, ("600001",), dates[0], dates[0])
    assert earlier[0].cells == first[0].cells[:1]
    with pytest.raises(ValueError, match="range is invalid"):
        reader.read_range(manifest, ("600001",), dates[0] - timedelta(days=1), dates[-1])
    def cancelled():
        raise RuntimeError("history_preload_cancelled")
    with pytest.raises(RuntimeError, match="history_preload_cancelled"):
        reader.read_range(manifest, ("600001",), dates[0], dates[-1], check=cancelled)
    assert len(loads) == 1
    receipt = tmp_path / "catalog.sqlite3.sha256"
    original_receipt = receipt.read_bytes()
    with SQLiteSession(tmp_path / "catalog.sqlite3") as writer:
        with SQLiteTransaction(writer):
            writer.run("UPDATE reference_binding SET publication_id='missing'")
        with pytest.raises(PublishedHistoryReadError, match="history_control_invalid") as rejected:
            reader.read_range(manifest, ("600001",), dates[0], dates[-1])
        assert str(rejected.value.__cause__.__cause__) == "sqlite_publication_checksum_mismatch"
        assert receipt.read_bytes() == original_receipt
    assert len(loads) == 2


def test_tencent_missing_dates_publish_sparse_rows_for_every_stock(tmp_path):
    dates = (date(2026, 9, 8), date(2026, 9, 9))

    class Missing(FakeSupplier):
        def fetch_tencent_window(self, security, requested):
            return PublishedHistoryWindow(
                security.code,
                tuple(PublishedHistoryCell(security.code, day, "unknown_missing", None, None) for day in requested),
            )

    config = HistorySyncConfiguration(
        tmp_path, sessions=2, reread_sessions=2, minimum_free_bytes=0, reference_root=(tmp_path).parent / "reference"
    )
    supplier = Missing(dates)
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    assert result.state == "completed" and result.unresolved_price_cells == 4
    assert supplier.calls == []
    snapshot = HistoryControlIndex(tmp_path / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_state().published_snapshot
    rows = HistorySnapshotReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read_day(dates[-1], snapshot)
    assert [(row.code, row.cell.obtained) for row in rows] == [("600001", False), ("600002", False)]


def test_small_worker_pool_checks_every_code_without_rejection(tmp_path):
    import threading

    from trader.infra.workers import BoundedExecutor

    rendezvous = threading.Barrier(2)

    class Response:
        content = "<td>证券简称更名历史：</td><td>正常公司</td>".encode("gb18030")

        def raise_for_status(self):
            pass

        def close(self):
            pass

    def get(*_args, **_kwargs):
        rendezvous.wait(timeout=3)
        return Response()

    executor = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="st-test")
    executor.start()
    reports = []
    try:
        source = HistoryStNameSource(
            SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture()),
            lambda: nullcontext(SimpleNamespace(get=get)),
            executor,
            lambda: False,
            report=reports.append,
            batch_size=2,
        )
        result = source.fetch(BuildCurrentUniverse("600001", "600002", "600003", "600004"), date(2026, 10, 9))
        assert len(result) == 4 and all(item.status == "clear" for item in result)
        assert reports[0] == HistoryStCheckProgress(0, 0, 4, request_limit=2)
        assert any(report.processed == 2 and report.persisted == 0 for report in reports)
        assert any(report.processed == 4 and report.persisted == 0 for report in reports)
        assert reports[-1] == HistoryStCheckProgress(4, 4, 4, HistoryStEligibilitySummary(4, 0, 0), request_limit=2)
        assert executor.status().rejected_count == 0
    finally:
        executor.stop(wait=True, cancel_futures=True)


def test_st_checks_wait_for_transient_worker_capacity(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    class RejectOnce:
        def __init__(self, delegate):
            self.delegate = delegate
            self.rejections = 0

        def submit(self, function, /, *args, **kwargs):
            if not self.rejections:
                self.rejections += 1
                return None
            return self.delegate.submit(function, *args, **kwargs)

    class Response:
        content = "<td>证券简称更名历史：</td><td>正常公司</td>".encode("gb18030")

        def raise_for_status(self):
            pass

        def close(self):
            pass

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = RejectOnce(pool)
        source = HistoryStNameSource(
            SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture()),
            lambda: nullcontext(SimpleNamespace(get=lambda *_args, **_kwargs: Response())),
            worker,
            lambda: False,
            report=lambda *_counts: None,
            batch_size=2,
        )
        result = source.fetch(BuildCurrentUniverse("600001", "600002"), date(2026, 10, 9))
    assert worker.rejections == 1
    assert len(result) == 2 and all(item.status == "clear" for item in result)


def test_st_checks_refill_available_worker_without_waiting_for_slowest_stock(tmp_path):
    import threading

    from trader.infra.workers import BoundedExecutor

    third_started = threading.Event()
    second_observed_refill = False

    class Response:
        content = "<td>证券简称更名历史：</td><td>正常公司</td>".encode("gb18030")

        def raise_for_status(self):
            pass

        def close(self):
            pass

    def get(url, **_kwargs):
        nonlocal second_observed_refill
        if "600002" in url:
            second_observed_refill = third_started.wait(timeout=3)
        elif "600003" in url:
            third_started.set()
        return Response()

    executor = BoundedExecutor(worker_count=2, queue_capacity=0, thread_name_prefix="st-rolling-test")
    executor.start()
    try:
        source = HistoryStNameSource(
            SQLiteReferenceIndex(tmp_path / "company_st.sqlite3", sqlite_policy=SQLitePolicyFixture()),
            lambda: nullcontext(SimpleNamespace(get=get)),
            executor,
            lambda: False,
            report=lambda *_counts: None,
            batch_size=2,
        )
        assert len(source.fetch(BuildCurrentUniverse("600001", "600002", "600003"), date(2026, 10, 9))) == 3
    finally:
        executor.stop(wait=True, cancel_futures=True)

    assert second_observed_refill


@pytest.mark.parametrize("damage", ("missing", "tampered"))
def test_sync_recovers_missing_reference_binding_without_redownloading_prices(tmp_path, damage):
    from trader.download.infra.history_snapshot_inspection import InspectHistorySnapshot

    root = tmp_path / "baostock"
    dates = (date(2026, 9, 8), date(2026, 9, 9))
    supplier = FakeSupplier(dates, industry="bank")
    config = HistorySyncConfiguration(
        root, sessions=2, reread_sessions=2, minimum_free_bytes=0, reference_root=(root).parent / "reference"
    )
    assert RunHistoryFixture(config, supplier, clock=lambda: NOW).state == "completed"
    snapshot = HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_published_state().snapshot
    HistorySnapshotReader(root, sqlite_policy=SQLitePolicyFixture()).reference_index(snapshot)
    HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).read_source(snapshot.source_identity_hash)
    with SQLiteSession(root / "catalog.sqlite3") as connection, SQLiteTransaction(connection):
        if damage == "missing":
            connection.run("DELETE FROM reference_binding")
        else:
            connection.run("UPDATE reference_binding SET publication_id='missing'")
    # Exercise the binding contract after sealing the deliberately changed bytes.
    HistoryControlIndex(root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).publish_file()
    assert InspectHistorySnapshot(root, verify_partitions=True, sqlite_policy=SQLitePolicyFixture()).reason == "history_reference_unavailable"
    supplier.calls.clear()
    result = RunHistoryFixture(config, supplier, clock=lambda: NOW)
    if damage == "tampered":
        assert result.state == "failed" and result.reason == "history_reference_content_conflict"
        return
    assert result.state == "already_current"
    assert supplier.calls == []
    assert InspectHistorySnapshot(root, verify_partitions=True, sqlite_policy=SQLitePolicyFixture()).state == "published"


def test_new_st_exclusion_preserves_committed_rows_for_frozen_outcomes_only(tmp_path):
    from trader.download.domain.history_price_qualification import HISTORY_UNIVERSE_CONTRACT
    from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot

    dates = tuple(date(2026, 9, day) for day in (3, 4, 7, 8, 9, 10))
    config = HistorySyncConfiguration(
        tmp_path / "baostock",
        sessions=len(dates),
        reread_sessions=2,
        minimum_free_bytes=0,
        reference_root=(tmp_path / "baostock").parent / "reference",
    )
    assert RunHistoryFixture(config, FakeSupplier(dates, industry="bank"), clock=lambda: NOW).state == "completed"

    class Excluding(FakeSupplier):
        def load_context(self, as_of, sessions):
            context = super().load_context(as_of, sessions)
            return replace(
                context,
                universe=tuple(item for item in context.universe if item.code == "600001"),
                industry_intervals=tuple(item for item in context.industry_intervals if item.code == "600001"),
                st_evidence=tuple(
                    replace(item, status="ever_st") if item.code == "600002" else item for item in context.st_evidence
                ),
                source_versions=replace(context.source_versions, dependency_versions=(HISTORY_UNIVERSE_CONTRACT,)),
            )

    assert RunHistoryFixture(config, Excluding(dates, industry="bank"), clock=lambda: NOW).state == "completed"
    snapshot = HistoryControlIndex(config.history_root / "catalog.sqlite3", sqlite_policy=SQLitePolicyFixture()).load_published_state().snapshot
    reader = HistorySnapshotReader(config.history_root, sqlite_policy=SQLitePolicyFixture())
    assert {item.code for item in reader.read_day(dates[0], snapshot)} == {"600001"}
    assert reader.count_range(dates[0], dates[-1], snapshot, codes=("600001", "600002")) == len(dates)
    assert reader.count_range(dates[0], dates[-1], snapshot, codes=("600002",)) == 0
    assert reader.read_code_window("600002", dates, snapshot) == ()
    assert tuple(reader.iter_code("600002", dates[0], dates[-1], snapshot)) == ()
    assert {item.code for item in reader.iter_range(dates[0], dates[-1], snapshot)} == {"600001"}
    assert {item.code for item in reader.iter_range_by_code(dates[0], dates[-1], snapshot)} == {"600001"}
    assert {item.code for item in reader.iter_snapshot_revisions(snapshot)} == {"600001"}
    assert {item.code for item in reader.iter_training_rows(
        snapshot, dates, {"600001", "600002"},
        industry_snapshot=CurrentIndustrySnapshotFixture(("600001", "600002")),
    )} == {"600001"}
    published = SQLitePublishedHistorySnapshot(config.history_root, sqlite_policy=SQLitePolicyFixture())
    manifest = published.manifest()
    assert manifest is not None
    assert manifest.universe_codes == ("600001",)
    assert [item.code for item in published.read_windows(manifest, ("600001", "600002"), sessions=2)] == ["600001"]
    assert [item.code for item in published.iter_windows(manifest, sessions=2)] == ["600001"]
    use_case = ReadPublishedHistoryUseCase(published)
    assert use_case.read_range(manifest, ("600002",), dates[0], dates[-1]) == ()
    first, later = use_case.read_range(
        manifest, ("600002", "600001", "600002", "600003"), dates[0], dates[-1], frozen_outcomes=True
    )
    assert (first.code, later.code) == ("600002", "600001")
    assert tuple(cell.trade_date for cell in first.cells) == dates
    assert all(cell.unadjusted is not None and cell.qfq is not None for cell in first.cells)
    with pytest.raises(ValueError, match="published_history_codes_invalid"):
        use_case.read_range(manifest, ("坏代码",), dates[0], dates[-1], frozen_outcomes=True)

    with (
        SQLiteSession(config.history_root / snapshot.partitions[0].relative_path) as connection,
        SQLiteTransaction(connection),
    ):
        assert connection.run("SELECT COUNT(*) FROM daily_price_revision WHERE code='600002'").fetchone()[0] > 0
