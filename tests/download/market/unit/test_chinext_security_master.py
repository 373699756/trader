"""Offline security-master adapters must agree when no explicit market name is provided."""

from datetime import datetime
from unittest.mock import Mock

from trader.download.domain.baostock_daily import BaoStockDailySpec
from trader.download.infra.baostock_gateway import BaoStockRowGateway, BaoStockSdkPort
from trader.download.infra.tushare_records import BuildTushareSecurityMasterObservation


def test_baostock_and_tushare_recognize_302_without_accepting_other_exchange_or_303() -> None:
    now = datetime.fromisoformat("2026-12-15T10:00:00+08:00")
    sdk = Mock(spec=BaoStockSdkPort)
    sdk.__version__ = "fixture"
    result = sdk.query_stock_basic.return_value
    result.error_code = "0"
    result.fields = ("code", "code_name", "ipoDate", "outDate", "type")
    result.next.side_effect = (True, True, True, False)
    result.get_row_data.side_effect = (
        ("sz.302132", "创业板", "2020-01-02", "", "1"),
        ("sh.302132", "交易所错误", "2020-01-02", "", "1"),
        ("sz.303132", "范围外", "2020-01-02", "", "1"),
    )
    security, = BaoStockRowGateway(sdk).fetch_universe(BaoStockDailySpec(sessions=2, source_cutoff=now.date()))
    assert (security.code, security.board, security.exchange) == ("302132", "chinext", "SZSE")

    for code, expected in (("302132", "chinext"), ("303132", "unsupported")):
        row = BuildTushareSecurityMasterObservation({"ts_code": f"{code}.SZ"}, now, now, "fixture")
        assert row is not None
        assert (row.subject_key, row.fields["board"], row.fields["exchange"]) == (code, expected, "SZSE")
