import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from tests.helpers.download.history.baostock_gateway import (
    BaoStockLoginSdk,
    BaoStockResult,
    BaoStockSdk,
    SparseRangeSdk,
)
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailyCell, BaoStockDailySpec
from trader.download.domain.published_history import ProjectHistoryCell, PublishedHistoryCell, PublishedHistoryWindow
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.baostock_gateway import (
    BaoStockRowGateway,
    ParseBaoStockDailySide,
    QfqSourceWindows,
    ReadBaoStockResultRows,
)
from trader.download.infra.baostock_session import LoginBaostock, RateLimitedBaoStockSdk
from trader.download.infra.tencent_daily import DecodeTencentDailyRows, TencentDailyQuery
from trader.download.infra.tencent_qfq_supplier import _parse_side
from trader.recommendation.domain.market.history_metrics import BuildHistoryContext
from trader.recommendation.domain.outcomes.models import OutcomeTradingStatus
from trader.recommendation.domain.scoring.scoring_calculations import (
    BuildScoringDistributions,
    NormalizeScoringFeatures,
)
from trader.recommendation.infra.market_data.aligned_history_bars import BuildAlignedHistoryBars
from trader.recommendation.infra.market_data.published_history_bars import OutcomeBars


def test_sparse_sdk_range_projects_prices_and_facts_to_the_same_dates():
    sdk = SparseRangeSdk()
    dates = (date(2026, 9, 8), date(2026, 9, 10))
    gateway = BaoStockRowGateway(sdk, python_version="fixture", dependency_versions=())
    result = gateway.fetch_code_download(
        BaoStockDailySpec(sessions=2, source_cutoff=dates[-1]),
        ListedSecurity("600001", "fixture", "main", date(2000, 1, 1), None, "fixture"),
        BaoStockCalendar(dates),
    )
    assert tuple(cell.trade_date for cell in result.batch.cells) == dates
    assert tuple(fact.trade_date for fact in result.daily_facts) == dates
    assert all(cell.obtained for cell in result.batch.cells)
    assert result.batch.out_of_window_rows == result.batch.null_rows == 0
    assert len(sdk.calls) == 2


def test_sparse_cross_year_queries_are_bounded_and_dense_history_is_not_fragmented():
    sdk = SparseRangeSdk()
    gateway = BaoStockRowGateway(sdk, python_version="fixture", dependency_versions=())
    security = ListedSecurity("600001", "fixture", "main", date(2000, 1, 1), None, "fixture")
    dates = (date(2018, 9, 8), date(2026, 9, 10))
    result = gateway.fetch_code_download(
        BaoStockDailySpec(sessions=2, source_cutoff=dates[-1]), security, BaoStockCalendar(dates)
    )
    assert all(cell.obtained for cell in result.batch.cells)
    assert len(sdk.calls) == 4
    assert all(start == end for start, end, _ in sdk.calls)
    sdk.calls.clear()
    dates = tuple(date(2026, 1, 1) + timedelta(days=index) for index in range(251))
    gateway.fetch_code_download(
        BaoStockDailySpec(sessions=251, source_cutoff=dates[-1]), security, BaoStockCalendar(dates)
    )
    assert len(sdk.calls) == 2
    sdk.calls.clear()
    dates = tuple(date(year, 1, 1) for year in range(2018, 2027))
    gateway.fetch_code_download(
        BaoStockDailySpec(sessions=len(dates), source_cutoff=dates[-1]), security, BaoStockCalendar(dates)
    )
    assert len(sdk.calls) == 8


def test_sparse_projection_does_not_hide_genuinely_out_of_range_rows():
    class Outside(SparseRangeSdk):
        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            return super().query_history_k_data_plus(code, fields, "2026-09-07", end_date, **kwargs)

    dates = (date(2026, 9, 8), date(2026, 9, 10))
    gateway = BaoStockRowGateway(Outside(), python_version="fixture", dependency_versions=())
    with pytest.raises(RuntimeError, match="supplier_daily_window_conflict"):
        gateway.fetch_code_download(
            BaoStockDailySpec(sessions=2, source_cutoff=dates[-1]),
            ListedSecurity("600001", "fixture", "main", date(2000, 1, 1), None, "fixture"),
            BaoStockCalendar(dates),
        )


def test_gateway_consumes_only_baostock_row_iteration_boundary() -> None:
    gateway = BaoStockRowGateway(BaoStockSdk(), python_version="3.14.0", dependency_versions=(("pandas", "2.3.0"),))
    spec = BaoStockDailySpec(sessions=2)

    calendar = gateway.fetch_calendar(spec)
    universe = gateway.fetch_universe(spec)
    download = gateway.fetch_code_download(spec, universe[0], calendar)
    batch = download.batch

    assert len(calendar.open_dates) == 2
    assert universe[0].code == "600001"
    assert len(batch.cells) == 2
    assert all(cell.status == "complete" for cell in batch.cells)
    assert batch.cells[0].unadjusted is not None
    assert batch.cells[0].unadjusted.pct_change == pytest.approx(3.03)
    assert batch.cells[0].unadjusted.turnover == pytest.approx(1.2)
    assert download.daily_facts[0].is_st is False
    assert download.daily_facts[1].is_st is True


def test_baostock_and_tencent_turnover_use_the_same_scoring_unit(feature_factory):
    dates = tuple(date(2026, 9, 1) + timedelta(days=offset) for offset in range(20))
    wire = [[day.isoformat(), "9", "9", "10", "8", "100", {}, "2", "9"] for day in dates]
    text = json.dumps({"code": 0, "data": {"sh600001": {"day": wire}}})
    rows = DecodeTencentDailyRows(text, TencentDailyQuery("sh600001", dates[0], dates[-1], "bfq", 20))
    tencent = PublishedHistoryWindow("600001", tuple(
        PublishedHistoryCell("600001", row.day, "complete", _parse_side("600001", row, "bfq"), _parse_side("600001", row, "qfq"))
        for row in rows
    ))
    source = {"open": "9", "close": "9", "high": "10", "low": "8", "volume": "10000", "amount": "90000",
              "preclose": "9", "pctChg": "0", "turn": "2", "tradestatus": "1"}
    baostock = PublishedHistoryWindow("600001", tuple(
        ProjectHistoryCell(BaoStockDailyCell(
            "600001", day, "complete", ParseBaoStockDailySide("600001", day, "unadjusted", source),
            ParseBaoStockDailySide("600001", day, "qfq", source),
        )) for day in dates
    ))
    for window in (baostock, tencent):
        aligned = BuildAlignedHistoryBars(window, dates)
        profile = BuildHistoryContext(aligned.bars).profile
        assert profile.median_turnover_20d == 2.0
        feature = feature_factory(turnover_rate=2.0, values={"turnover_median_20d": profile.median_turnover_20d})
        normalized, _ = NormalizeScoringFeatures((feature,), BuildScoringDistributions((feature,)), "fixture")
        assert normalized[0].optional_value("turnover_shock_20") == 1.0


def test_baostock_percentage_unit_reaches_one_price_outcome_without_rescaling():
    day = date(2026, 9, 10)
    source = {"open": "9", "close": "9", "high": "9", "low": "9", "volume": "10000", "amount": "90000",
              "preclose": "10", "pctChg": "-10", "turn": "2", "tradestatus": "1"}
    raw = ParseBaoStockDailySide("600001", day, "unadjusted", source)
    qfq = ParseBaoStockDailySide("600001", day, "qfq", source)
    cell = ProjectHistoryCell(BaoStockDailyCell("600001", day, "complete", raw, qfq))

    assert cell.unadjusted.pct_change == -10.0
    assert cell.unadjusted.turnover == 2.0
    assert cell.qfq.preclose is cell.qfq.pct_change is cell.qfq.turnover is None
    assert OutcomeBars((cell,))[0].trading_status is OutcomeTradingStatus.ONE_PRICE_LIMIT_DOWN


def test_raw_evidence_queries_no_baostock_qfq_and_retains_training_metadata() -> None:
    class RawOnlySdk(BaoStockSdk):
        def query_history_k_data_plus(self, *args, **kwargs):
            assert kwargs["adjustflag"] == "3"
            return super().query_history_k_data_plus(*args, **kwargs)

    gateway = BaoStockRowGateway(RawOnlySdk())
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    result = gateway.fetch_raw_code(spec, gateway.fetch_universe(spec)[0], calendar)
    assert all(cell.qfq is None for cell in result.batch.cells)
    assert result.daily_facts[-1].is_st is True
    assert result.batch.cells[0].unadjusted.preclose == 9.9


def test_gateway_uses_real_historical_code_for_qfq_before_code_identity_change() -> None:
    class _AliasSdk(BaoStockSdk):
        def __init__(self) -> None:
            self.requests: list[tuple[str, str, str, str]] = []

        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            self.requests.append((code, kwargs["adjustflag"], start_date, end_date))
            rows = []
            for day, expected_code, close in (
                ("2019-06-05", "sz.000043", "9"),
                ("2019-06-06", "sz.001914", "11"),
            ):
                if start_date <= day <= end_date and (kwargs["adjustflag"] == "3" or code == expected_code):
                    rows.append(
                        (
                            day,
                            code,
                            close,
                            close,
                            close,
                            close,
                            close,
                            "100",
                            "1000",
                            kwargs["adjustflag"],
                            "1",
                            "1",
                            "0",
                            "0",
                        )
                    )
            return BaoStockResult(tuple(fields.split(",")), tuple(rows))

    sdk = _AliasSdk()
    gateway = BaoStockRowGateway(sdk, python_version="3.14.0")
    spec = BaoStockDailySpec(sessions=2)
    calendar = BaoStockCalendar((date(2019, 6, 5), date(2019, 6, 6)))
    security = ListedSecurity("001914", "招商积余", "main", date(1994, 9, 28), None, "fixture")

    batch = gateway.fetch_code_download(spec, security, calendar).batch

    assert tuple(cell.qfq.close_price for cell in batch.cells if cell.qfq is not None) == (9.0, 11.0)
    assert all(cell.status == "complete" for cell in batch.cells)
    assert sdk.requests == [
        ("sz.001914", "3", "2019-06-05", "2019-06-06"),
        ("sz.000043", "2", "2019-06-05", "2019-06-05"),
        ("sz.001914", "2", "2019-06-06", "2019-06-06"),
    ]


def test_gateway_reconstructs_explicit_early_listing_qfq_gap() -> None:
    class _UnavailableFirstQfqSdk(BaoStockSdk):
        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            result = super().query_history_k_data_plus(code, fields, start_date, end_date, **kwargs)
            if kwargs["adjustflag"] != "2":
                return result
            rows = []
            while result.next():
                row = list(result.get_row_data())
                if row[0] == "2026-08-29":
                    row[9] = "3"
                rows.append(tuple(row))
            return BaoStockResult(tuple(fields.split(",")), tuple(rows))

    gateway = BaoStockRowGateway(_UnavailableFirstQfqSdk(), python_version="3.14.0")
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    security = gateway.fetch_universe(spec)[0]

    batch = gateway.fetch_code_download(spec, security, calendar).batch

    assert all(cell.status == "complete" for cell in batch.cells)
    assert batch.cells[0].qfq is not None
    assert batch.cells[0].qfq.close_price == pytest.approx(9.9)
    assert batch.cells[0].qfq.reconstructed_from == batch.cells[1].trade_date
    assert batch.cells[1].qfq is not None and batch.cells[1].qfq.reconstructed_from is None


def test_gateway_preserves_explicit_suspended_qfq_gap() -> None:
    class _SuspendedQfqSdk(BaoStockSdk):
        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            result = super().query_history_k_data_plus(code, fields, start_date, end_date, **kwargs)
            rows = []
            while result.next():
                row = list(result.get_row_data())
                if row[0] == "2026-08-29":
                    row[11] = "0"
                    if kwargs["adjustflag"] == "2":
                        row[9] = "3"
                rows.append(tuple(row))
            return BaoStockResult(tuple(fields.split(",")), tuple(rows))

    gateway = BaoStockRowGateway(_SuspendedQfqSdk(), python_version="3.14.0")
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    security = gateway.fetch_universe(spec)[0]

    batch = gateway.fetch_code_download(spec, security, calendar).batch

    assert batch.cells[0].status == "supplier_marked_suspended"
    assert batch.cells[0].qfq is not None
    assert batch.cells[0].qfq.reconstructed_from == batch.cells[0].trade_date


def test_qfq_source_windows_follow_the_confirmed_001872_code_change() -> None:
    dates = (date(2018, 12, 25), date(2018, 12, 26))

    assert QfqSourceWindows("sz.001872", dates) == (
        ("sz.000022", (date(2018, 12, 25),)),
        ("sz.001872", (date(2018, 12, 26),)),
    )


def test_gateway_fetches_missing_training_facts_without_redownloading_qfq() -> None:
    class _FactsOnlySdk(BaoStockSdk):
        def __init__(self) -> None:
            self.adjustflags: list[str] = []
            self.windows: list[tuple[str, str]] = []
            self.requested_fields: list[str] = []

        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            self.adjustflags.append(kwargs["adjustflag"])
            self.windows.append((start_date, end_date))
            self.requested_fields.append(fields)
            rows = (
                ("2026-08-29", code, "1", "0"),
                ("2026-08-30", code, "1", "1"),
            )
            return BaoStockResult(tuple(fields.split(",")), tuple(row for row in rows if row[0] >= start_date))

    sdk = _FactsOnlySdk()
    gateway = BaoStockRowGateway(sdk, python_version="3.14.0")
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    security = gateway.fetch_universe(spec)[0]

    facts = gateway.fetch_daily_facts(spec, security, calendar, start_on=calendar.open_dates[1])

    assert tuple(item.is_st for item in facts) == (True,)
    assert sdk.adjustflags == ["3"]
    assert sdk.windows == [("2026-08-30", "2026-08-30")]
    assert sdk.requested_fields == ["date,code,tradestatus,isST"]


def test_gateway_reads_prices_without_querying_baostock_industry() -> None:
    class IndustryForbiddenSdk(BaoStockSdk):
        def query_stock_industry(self, **_kwargs):
            raise AssertionError("BaoStock industry queries have been removed")

    gateway = BaoStockRowGateway(IndustryForbiddenSdk(), python_version="3.14.0")
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    universe = gateway.fetch_universe(spec)

    download = gateway.fetch_code_download(spec, universe[0], calendar)

    assert all(cell.status == "complete" for cell in download.batch.cells)
    assert len(download.daily_facts) == 2


def test_sdk_queries_are_started_at_most_once_every_one_point_five_seconds() -> None:
    sdk = BaoStockSdk()
    now = [0.0]
    delays: list[float] = []

    def advance(seconds: float) -> None:
        delays.append(seconds)
        now[0] += seconds

    limited = RateLimitedBaoStockSdk(sdk, monotonic=lambda: now[0], sleep=advance)
    limited.query_trade_dates(start_date="2026-08-29", end_date="2026-08-30")
    limited.query_stock_basic()
    limited.query_history_k_data_plus(
        "sh.600001",
        "date,code,open,high,low,close,preclose,volume,amount,adjustflag,turn,tradestatus,pctChg",
        "2026-08-29",
        "2026-08-30",
        frequency="d",
        adjustflag="3",
    )

    assert delays == [1.5, 1.5]


def test_sdk_queries_report_each_supplier_call_start_and_completion() -> None:
    activity: list[str] = []
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    limited = RateLimitedBaoStockSdk(
        BaoStockSdk(),
        activity=activity.append,
        monotonic=lambda: now[0],
        sleep=advance,
    )

    limited.query_trade_dates(start_date="2026-08-29", end_date="2026-08-30")
    limited.query_stock_basic()

    assert activity == ["started", "completed", "started", "completed"]
    assert now == [1.5]


def test_gap_session_preserves_login_guard_then_uses_daily_interval() -> None:
    now = [0.0]

    def advance(seconds: float) -> None:
        now[0] += seconds

    limited = RateLimitedBaoStockSdk(BaoStockSdk(), monotonic=lambda: now[0], sleep=advance)
    limited.protect_after_login()
    limited.query_history_k_data_plus("sh.600001", "date", "2026-08-29", "2026-08-30", frequency="d", adjustflag="3")
    assert now == [2.0]
    limited.query_history_k_data_plus("sh.600001", "date", "2026-08-29", "2026-08-30", frequency="d", adjustflag="2")
    assert now == [3.5]
    limited.protect_after_login()
    limited.query_history_k_data_plus("sh.600001", "date", "2026-08-29", "2026-08-30", frequency="d", adjustflag="3")
    assert now == [5.5]


def test_login_preserves_legacy_anonymous_call_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAOSTOCK_USER_ID", raising=False)
    monkeypatch.delenv("BAOSTOCK_PASSWORD", raising=False)
    monkeypatch.delenv("BAOSTOCK_API_KEY", raising=False)

    class _AnonymousOnlySdk:
        def login(self) -> SimpleNamespace:
            return SimpleNamespace(error_code="0")

    sdk = _AnonymousOnlySdk()

    LoginBaostock(sdk)  # type: ignore[arg-type]


def test_login_maps_blacklist_and_sdk_socket_bug_to_controlled_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BAOSTOCK_USER_ID", raising=False)
    monkeypatch.delenv("BAOSTOCK_PASSWORD", raising=False)
    monkeypatch.delenv("BAOSTOCK_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="supplier_login_failed_blacklisted"):
        LoginBaostock(BaoStockLoginSdk("10001011"))  # type: ignore[arg-type]

    class _BrokenLoginSdk(BaoStockLoginSdk):
        def login(self) -> SimpleNamespace:
            raise UnboundLocalError("mySockect")

    with pytest.raises(RuntimeError, match="supplier_login_transport_failed"):
        LoginBaostock(_BrokenLoginSdk())  # type: ignore[arg-type]


def test_gateway_maps_baostock_blacklist_to_run_level_failure() -> None:
    class _BlacklistedSdk(BaoStockSdk):
        def query_history_k_data_plus(self, code, fields, start_date, end_date, **kwargs):
            result = BaoStockResult(tuple(fields.split(",")), ())
            result.error_code = "10001011"
            result.error_msg = "bounded vendor failure"
            return result

    gateway = BaoStockRowGateway(
        _BlacklistedSdk(),
        python_version="3.14.0",
        dependency_versions=(("pandas", "2.3.0"),),
    )
    spec = BaoStockDailySpec(sessions=2)
    calendar = gateway.fetch_calendar(spec)
    security = gateway.fetch_universe(spec)[0]

    with pytest.raises(RuntimeError, match="supplier_query_failed_blacklisted"):
        gateway.fetch_code_batch(spec, security, calendar)


def test_gateway_does_not_treat_a_blacklisted_followup_page_as_complete() -> None:
    class _PagedBlacklistResult(BaoStockResult):
        def next(self):
            has_row = super().next()
            if not has_row:
                self.error_code = "10001011"
            return has_row

    result = _PagedBlacklistResult(("value",), (("first-page",),))

    with pytest.raises(RuntimeError, match="supplier_query_failed_blacklisted"):
        ReadBaoStockResultRows(result, "unadjusted_daily_query_failed")


@pytest.mark.parametrize("vendor_code", ("10001001", "10002001", "10002008"))
def test_gateway_marks_login_and_transport_query_errors_as_session_failures(vendor_code: str) -> None:
    result = BaoStockResult(("value",), ())
    result.error_code = vendor_code

    with pytest.raises(RuntimeError, match="supplier_query_session_failed"):
        ReadBaoStockResultRows(result, "qfq_daily_query_failed")
