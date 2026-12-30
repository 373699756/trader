import json
from argparse import Namespace
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from scripts.download.history import tencent_download
from trader.infra.http_contracts import HttpRequest, HttpResponse


@pytest.mark.parametrize("returned,status", ((640, "degraded"), (0, "degraded"), (799, "degraded"), (800, "passed")))
def test_real_calendar_probe_does_not_call_a_short_response_passed(monkeypatch, returned, status):
    days = tuple(date(2018, 1, 1) + timedelta(days=i) for i in range(800))

    class Supplier:
        def __init__(self, *_args):
            pass

        def load_calendar(self, _end, sessions):
            assert sessions == 800
            return SimpleNamespace(open_dates=days)

        def fetch_window(self, _security, dates, *, request_count, allow_interior_padding):
            assert dates == days and request_count == 800 and allow_interior_padding
            return SimpleNamespace(
                cells=tuple(
                    SimpleNamespace(status="complete", trade_date=day, unadjusted=True, qfq=True)
                    for day in days[-returned:]
                    if returned
                )
            )

    reports = []
    monkeypatch.setattr(tencent_download, "TencentQfqSupplier", Supplier)
    monkeypatch.setattr(tencent_download, "EmitReport", reports.append)
    result = tencent_download._whole_window_probe(
        Namespace(codes=("600001",), timeout_seconds=1, tencent_history_host="proxy")
    )
    assert result == 0
    assert reports[0]["status"] == status
    assert reports[0]["summary"]["requested_rows_per_side"] == 800
    assert reports[0]["summary"]["samples"][0]["missing_sessions"] == 800 - returned


def test_response_metadata_counts_nonpositive_qfq_without_exposing_prices():
    rows = [
        ["2026-01-01", "-1", "-1", "0", "-2"],
        ["2026-01-02", "1", "1", "1", "1"],
    ]
    request = HttpRequest(
        "GET",
        "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?param=sz000937,day,2026-01-01,2026-01-02,2,qfq",
        1,
    )
    response = HttpResponse(200, ("v=" + json.dumps({"data": {"sz000937": {"qfqday": rows}}})).encode())
    observations = []

    tencent_download._observe_history_response(observations, request, response)

    assert observations[0]["nonpositive_ohlc_rows"] == 1
    assert observations[0]["first_nonpositive"] == "2026-01-01"
    assert "-1" not in str(observations[0])
