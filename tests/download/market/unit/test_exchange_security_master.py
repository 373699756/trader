from __future__ import annotations

from datetime import date, datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from trader.download.infra import exchange_security_master as exchange_module
from trader.download.infra.exchange_security_master import (
    ExchangeSecurityMasterClient,
)
from trader.infra.http_contracts import HttpConnectionError, HttpStatusError, HttpTimeout
from trader.infra.market_data.observations import ExchangeSecurityMasterListing

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_OBSERVED_AT = datetime(2026, 8, 28, 10, 0, tzinfo=_SHANGHAI)


def test_http_status_is_not_misclassified_as_a_connection_failure():
    assert exchange_module._error_code(HttpStatusError(503)) == "http_error"


def _listing(code: str, board: str, exchange: str) -> ExchangeSecurityMasterListing:
    return ExchangeSecurityMasterListing(
        code=code,
        name=f"证券{code}",
        listing_date=date(2020, 1, 2),
        board=board,
        exchange=exchange,
    )


@pytest.mark.parametrize("rows,total,pages,valid", ((0, 0, 1, False), (1, 2, 1, False), (1, 2, 2, False), (1, 1, 1, True)))
def test_sse_requires_complete_response_per_board(rows, total, pages, valid):
    def get(_url, *, params, **_kwargs):
        star = params["STOCK_TYPE"] == "8"
        row = {"A_STOCK_CODE": "688001" if star else "600001", "SEC_NAME_CN": "fixture", "LIST_DATE": "2020-01-02"}
        response = Mock()
        response.json.return_value = {
            "result": [row] * (rows if star else 1),
            "pageHelp": {"total": total if star else 1, "pageNo": 1, "pageCount": pages if star else 1},
        }
        return response

    if valid:
        assert tuple(row.board for row in exchange_module.FetchSseListings(1, get=get)) == ("main", "star")
    else:
        with pytest.raises(ValueError, match="SSE star"):
            exchange_module.FetchSseListings(1, get=get)


def test_invalid_szse_workbook_preserves_parser_cause_as_source_failure():
    from zipfile import BadZipFile

    with pytest.raises(ValueError, match="SZSE") as caught:
        exchange_module.FetchSzseListings(1, get=lambda *_args, **_kwargs: Mock(content=b"<html>unavailable</html>"))
    assert isinstance(caught.value.__cause__, BadZipFile)


@pytest.mark.parametrize("fetch", (exchange_module.FetchSseListings, exchange_module.FetchSzseListings))
def test_exchange_listings_leave_time_for_another_address_and_the_body(fetch, monkeypatch):
    waits = []
    calls = []
    monkeypatch.setattr(exchange_module.time, "sleep", waits.append)

    def get(_url, *, timeout, connect_timeout_seconds, **_kwargs):
        calls.append((timeout, connect_timeout_seconds))
        raise HttpTimeout("fixture")

    with pytest.raises(HttpTimeout):
        fetch(15.0, get=get)
    assert calls == [(15.0, 4.0)] * 4
    assert waits == [1.0, 3.0, 5.0]


def test_exchange_security_master_builds_one_complete_atomic_snapshot() -> None:
    client = ExchangeSecurityMasterClient(
        timeout_seconds=3.0,
        minimum_rows=3,
        sse_fetcher=lambda _timeout: (
            _listing("600001", "main", "SSE"),
            _listing("688001", "star", "SSE"),
        ),
        szse_fetcher=lambda _timeout: (_listing("300001", "chinext", "SZSE"),),
        wall_clock=lambda: _OBSERVED_AT,
    )

    observations = client.fetch(_OBSERVED_AT)

    assert tuple(item.subject_key for item in observations) == ("300001", "600001", "688001")
    assert all(item.source == "exchange_security_master" for item in observations)
    assert all(item.fields["listing_date"] == "2020-01-02" for item in observations)
    assert {item.fields["board"] for item in observations} == {"main", "chinext", "star"}
    assert len({item.data_version for item in observations}) == 1
    health = client.health()
    assert health.planned_count == 1
    assert health.success_count == 1
    assert health.error_count == 0
    assert health.snapshot_rows == 3
    assert health.listing_date_rows == 3
    assert health.last_error is None


def test_exchange_security_master_rejects_partial_or_conflicting_snapshot_without_returning_rows() -> None:
    client = ExchangeSecurityMasterClient(
        timeout_seconds=3.0,
        minimum_rows=3,
        sse_fetcher=lambda _timeout: (_listing("600001", "main", "SSE"),),
        szse_fetcher=lambda _timeout: (_listing("600001", "chinext", "SZSE"),),
        wall_clock=lambda: _OBSERVED_AT,
    )

    with pytest.raises(ValueError, match="security master snapshot"):
        client.fetch(_OBSERVED_AT)

    health = client.health()
    assert health.success_count == 0
    assert health.error_count == 1
    assert health.snapshot_rows == 0
    assert health.last_error == "invalid_snapshot"


def test_exchange_security_master_rejects_duplicate_code_even_when_rows_match() -> None:
    duplicate = _listing("600001", "main", "SSE")
    client = ExchangeSecurityMasterClient(
        timeout_seconds=3.0,
        minimum_rows=2,
        sse_fetcher=lambda _timeout: (duplicate, duplicate),
        szse_fetcher=lambda _timeout: (_listing("300001", "chinext", "SZSE"),),
        wall_clock=lambda: _OBSERVED_AT,
    )

    with pytest.raises(ValueError, match="security master snapshot"):
        client.fetch(_OBSERVED_AT)


def test_exchange_security_master_counts_source_staged_timeout() -> None:
    def timed_out(_timeout: float) -> tuple[ExchangeSecurityMasterListing, ...]:
        raise HttpTimeout("timed out")

    client = ExchangeSecurityMasterClient(
        timeout_seconds=3.0,
        minimum_rows=2,
        sse_fetcher=timed_out,
        szse_fetcher=lambda _timeout: (_listing("300001", "chinext", "SZSE"),),
        wall_clock=lambda: _OBSERVED_AT,
    )

    with pytest.raises(RuntimeError, match="sse security master fetch failed"):
        client.fetch(_OBSERVED_AT)

    health = client.health()
    assert health.error_count == 1
    assert health.timeout_count == 1
    assert health.last_error == "sse_timeout"


def test_exchange_security_master_does_not_accept_future_listing_date() -> None:
    future = ExchangeSecurityMasterListing(
        code="600001",
        name="未来证券",
        listing_date=date(2026, 8, 29),
        board="main",
        exchange="SSE",
    )
    client = ExchangeSecurityMasterClient(
        timeout_seconds=3.0,
        minimum_rows=2,
        sse_fetcher=lambda _timeout: (future,),
        szse_fetcher=lambda _timeout: (_listing("300001", "chinext", "SZSE"),),
        wall_clock=lambda: _OBSERVED_AT,
    )

    with pytest.raises(ValueError, match="security master snapshot"):
        client.fetch(_OBSERVED_AT)


def test_official_exchange_request_retries_one_transient_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status() -> None:
            return None

    attempts = 0
    delays: list[float] = []

    def get(*_args: object, **_kwargs: object) -> Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise HttpConnectionError("transient disconnect")
        return Response()

    monkeypatch.setattr(exchange_module.time, "sleep", delays.append)

    response = exchange_module._official_get(
        "https://example.invalid",
        get=get,
        params={"kind": "security-master"},
        timeout=1.0,
    )

    assert response.status_code == 200
    assert attempts == 2
    assert delays == [1.0]
