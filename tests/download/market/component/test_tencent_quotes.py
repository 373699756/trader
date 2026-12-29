"""Tencent close observations through the same protocol as live recommendation quotes."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trader.download.infra.market_factors import FactorRow
from trader.download.infra.tencent_quotes import FetchTencentClose
from trader.infra.http_contracts import HttpResponse, HttpTransport

_NOW = datetime(2026, 12, 29, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _quote(
    symbol: str, *, stamp: str = "20261229150001", status: str = "F", previous: str = "10",
    change: str = "1.2", volume: str = "12345",
) -> bytes:
    fields = [""] * 50
    fields[1:7] = ["测试股份", symbol[2:], "10.12", previous, "10.05", volume]
    fields[30], fields[32], fields[40] = stamp, change, status
    return f'v_{symbol}="{"~".join(fields)}";\n'.encode("gb18030")


def _fetch(
    transport: HttpTransport, codes: tuple[str, ...], *, now: Callable[[], datetime] = lambda: _NOW,
) -> tuple[FactorRow, ...]:
    return FetchTencentClose(transport, codes=codes, day=_NOW.date(), now=now, timeout_seconds=3.5)


def test_tencent_close_uses_bounded_requests_and_symbol_specific_lots() -> None:
    codes = ("688001", "000001", "689009", *(str(600000 + index) for index in range(1_000)))
    transport = Mock(spec=HttpTransport)

    def respond(url: str, **kwargs: object) -> HttpResponse:
        assert url.startswith("https://qt.gtimg.cn/q=")
        assert kwargs["timeout"] == 3.5 and kwargs["max_response_bytes"] == 1024 * 1024
        symbols = url.partition("q=")[2].split(",")
        assert 1 <= len(symbols) <= 120
        return HttpResponse(200, b"".join(_quote(symbol) for symbol in reversed(symbols)))

    transport.get.side_effect = respond
    rows = _fetch(transport, codes)
    assert transport.get.call_count == 9
    assert tuple(row.code for row in rows) == tuple(sorted(codes))
    assert rows[0] == FactorRow("000001", (10, 1.2, 12345))
    assert rows[1] == FactorRow("600000", (10, 1.2, 12345))
    assert rows[-2] == FactorRow("688001", (10, 1.2, 123.45))
    assert rows[-1] == FactorRow("689009", (10, 1.2, 123.45))


def test_tencent_close_excludes_suspended_stale_premarket_and_future_rows() -> None:
    transport = Mock(spec=HttpTransport)
    transport.get.return_value = HttpResponse(200, b"".join((
        _quote("sh600001"),
        _quote("sh600002", status="S", volume="0"),
        _quote("sh600003", stamp="20261228160200"),
        _quote("sh600004", stamp="20261229145959"),
        _quote("sh600005", stamp="20261229160001"),
    )))
    assert _fetch(transport, tuple(str(600001 + i) for i in range(5))) == (FactorRow("600001", (10, 1.2, 12345)),)


def test_tencent_close_rejects_a_premature_or_regressing_receipt() -> None:
    transport = Mock(spec=HttpTransport)
    transport.get.return_value = HttpResponse(200, _quote("sh600001"))
    close = _NOW.replace(hour=15)
    with pytest.raises(ValueError, match="market_not_closed"):
        _fetch(transport, ("600001",), now=lambda: close - timedelta(seconds=1))
    with pytest.raises(ValueError, match="day_invalid"):
        _fetch(transport, ("600001",), now=lambda: _NOW + timedelta(days=1))
    transport.get.assert_not_called()
    assert not _fetch(transport, ("600001",), now=lambda: close + timedelta(seconds=20))
    with pytest.raises(ValueError, match="clock_regressed"):
        _fetch(transport, ("600001",), now=Mock(side_effect=[_NOW, close]))
    with pytest.raises(ValueError, match="day_invalid"):
        _fetch(transport, ("600001",), now=Mock(side_effect=[_NOW, _NOW + timedelta(days=1)]))


@pytest.mark.parametrize(("payload", "reason"), [
    (_quote("sh600001") * 2, "duplicate"),
    (_quote("sh600001").replace(b"v_sh", b"v_sz"), "row_invalid"),
    (_quote("sh600001").replace(b"~600001~", b"~600002~"), "row_invalid"),
    (b'v_sh600001="1~short~600001";', "row_invalid"),
    (_quote("sh600001")[:-3], "response_incomplete"),
    (_quote("sh600001", stamp="20261329150003"), "time_invalid"),
    (_quote("sh600001", previous="NaN"), "number_invalid"),
    (_quote("sh600001", volume="-1"), "factor_range_invalid"),
    (_quote("sh600001", change="2"), "change_mismatch"),
])
def test_tencent_close_rejects_unsafe_responses(payload: bytes, reason: str) -> None:
    transport = Mock(spec=HttpTransport)
    transport.get.return_value = HttpResponse(200, payload)
    with pytest.raises(ValueError, match=reason):
        _fetch(transport, ("600001",))
    assert transport.get.call_count == 1


def test_tencent_close_rejects_duplicate_requests_and_incomplete_responses() -> None:
    transport = Mock(spec=HttpTransport)
    transport.get.return_value = HttpResponse(200, _quote("sh600001"))
    with pytest.raises(ValueError, match="codes_invalid"):
        _fetch(transport, ("600001", "600001"))
    transport.get.assert_not_called()
    with pytest.raises(ValueError, match="response_incomplete"):
        _fetch(transport, ("600001", "600002"))
