"""Tushare SDK boundary and record-to-observation conversion."""

from __future__ import annotations

import importlib
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as datetime_time
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from trader.download.domain.security_master import CHINEXT_PREFIXES
from trader.infra.http_contracts import HttpTransport
from trader.infra.market_data.observations import JsonScalar, SourceObservation

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DAY_END = datetime_time(23, 59, 59)
_CALENDAR_CHUNK_DAYS = 3650
_MAX_CALENDAR_CHUNKS = 8


@dataclass(frozen=True)
class _ObservationRequest:
    dataset: str
    subject_key: str
    fields: Mapping[str, JsonScalar]
    observed_at: datetime
    received_at: datetime
    effective_at: datetime
    data_version: str
    missing_reasons: Mapping[str, str] | None = None


class _TushareApiError(RuntimeError):
    def __init__(self, provider_code: int) -> None:
        super().__init__("Tushare API returned a non-success status")
        self.provider_code = provider_code


class TushareSdk(Protocol):
    def stock_basic(self, *, exchange: str, list_status: str, fields: str) -> object: ...

    def trade_cal(self, *, exchange: str, start_date: str, end_date: str, fields: str) -> object: ...

    def daily(self, *, ts_code: str, start_date: str, end_date: str, fields: str) -> object: ...


class _TushareModule(Protocol):
    def pro_api(self, token: str, *, timeout: float) -> TushareSdk: ...


class _TushareSdkClientAdapter:
    def __init__(
        self,
        pro: TushareSdk,
        token: str,
        timeout_seconds: float,
        session_factory: Callable[[], HttpTransport],
    ) -> None:
        self._pro = pro
        self._token = token
        self._timeout_seconds = timeout_seconds
        self._session_factory = session_factory

    def stock_basic(self, *, exchange: str, list_status: str, fields: str) -> object:
        return self._pro.stock_basic(exchange=exchange, list_status=list_status, fields=fields)

    def trade_cal(self, *, exchange: str, start_date: str, end_date: str, fields: str) -> object:
        return self._pro.trade_cal(exchange=exchange, start_date=start_date, end_date=end_date, fields=fields)

    def daily(self, *, ts_code: str, start_date: str, end_date: str, fields: str) -> object:
        params = {"ts_code": ts_code, "start_date": start_date, "end_date": end_date}
        with self._session_factory() as session:
            return self._daily_response(session, params, fields)

    def _daily_response(self, session: HttpTransport, params: Mapping[str, object], fields: str) -> object:
        response = session.post(
            "https://api.tushare.pro",
            json={
                "api_name": "daily",
                "token": self._token,
                "params": params,
                "fields": fields,
            },
            timeout=self._timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, Mapping):
            raise ValueError("Tushare API response must be an object")
        if payload.get("code") != 0:
            provider_code = _numeric_provider_code(payload.get("code"))
            if provider_code == 40203:
                raise PermissionError("Tushare API permission denied")
            if provider_code is not None:
                raise _TushareApiError(provider_code)
            raise RuntimeError("Tushare API returned an error")
        table = payload.get("data")
        if not isinstance(table, Mapping):
            raise ValueError("Tushare API data must be an object")
        columns = table.get("fields")
        items = table.get("items")
        if not isinstance(columns, list) or not isinstance(items, list):
            raise ValueError("Tushare API data must be record-oriented")
        names = tuple(str(column) for column in columns)
        return [dict(zip(names, row, strict=False)) for row in items if isinstance(row, list)]


def BuildTushareSdk(
    token: str,
    timeout_seconds: float,
    *,
    session_factory: Callable[[], HttpTransport],
) -> TushareSdk:
    module = cast(_TushareModule, importlib.import_module("tushare"))
    pro_api = module.pro_api
    return _TushareSdkClientAdapter(pro_api(token, timeout=timeout_seconds), token, timeout_seconds, session_factory)


def ReadTushareRecords(value: object) -> list[Mapping[str, object]]:
    if hasattr(value, "to_dict"):
        raw = value.to_dict(orient="records")
    else:
        raw = value
    if not isinstance(raw, list):
        raise ValueError("Tushare SDK response must be record-oriented")
    return [row for row in raw if isinstance(row, Mapping)]


def BuildTushareSecurityMasterObservation(
    row: Mapping[str, object],
    observed_at: datetime,
    received_at: datetime,
    data_version: str,
) -> SourceObservation | None:
    code = _code_from_row(row)
    if code is None:
        return None
    listing_date = _compact_date(row.get("list_date"))
    board = _board_from_market(str(row.get("market") or ""), code)
    fields: dict[str, JsonScalar] = {
        "name": str(row.get("name") or ""),
        "industry": str(row.get("industry") or ""),
        "board": board,
        "exchange": str(row.get("exchange") or _exchange_for_code(code)),
        "listing_date": listing_date.isoformat() if listing_date is not None else None,
    }
    effective_at = datetime.combine(
        listing_date or observed_at.astimezone(_SHANGHAI).date(),
        datetime_time.min,
        _SHANGHAI,
    )
    return _observation(
        _ObservationRequest(
            "security_master",
            code,
            fields,
            observed_at,
            received_at,
            effective_at,
            data_version,
            {
                "is_relisted_first_session": "source_field_unavailable",
                "is_delisting_period_first_session": "source_field_unavailable",
            },
        )
    )


def BuildTushareCalendarObservation(
    row: Mapping[str, object],
    observed_at: datetime,
    received_at: datetime,
    data_version: str,
) -> SourceObservation | None:
    calendar_date = _compact_date(row.get("cal_date"))
    if calendar_date is None:
        return None
    fields: dict[str, JsonScalar] = {
        "exchange": str(row.get("exchange") or "SSE"),
        "calendar_date": calendar_date.isoformat(),
        "is_open": _truthy(row.get("is_open")),
        "previous_trade_date": (_compact_date(row.get("pretrade_date")) or calendar_date).isoformat(),
    }
    effective_at = datetime.combine(calendar_date, datetime_time.min, _SHANGHAI)
    return _observation(
        _ObservationRequest(
            "trading_calendar",
            calendar_date.isoformat(),
            fields,
            observed_at,
            received_at,
            effective_at,
            data_version,
        )
    )


def BuildTushareObservation(
    dataset: str,
    row: Mapping[str, object],
    observed_at: datetime,
    received_at: datetime,
    data_version: str,
) -> SourceObservation:
    code = _code_from_row(row) or dataset
    fields = {str(key): value for key, raw in row.items() if (value := _json_scalar(raw)) is not None}
    effective_date = _compact_date(row.get("trade_date") or row.get("ann_date") or row.get("end_date"))
    effective_at = datetime.combine(
        effective_date or observed_at.astimezone(_SHANGHAI).date(),
        _DAY_END,
        _SHANGHAI,
    )
    return _observation(
        _ObservationRequest(dataset, code, fields, observed_at, received_at, effective_at, data_version)
    )


def _observation(
    request: _ObservationRequest,
) -> SourceObservation:
    return SourceObservation(
        source="tushare",
        subject_key=request.subject_key,
        observed_at=request.observed_at,
        source_time=request.received_at,
        received_at=request.received_at,
        effective_at=request.effective_at,
        data_version=request.data_version,
        fields=request.fields,
        missing_reasons=request.missing_reasons or {},
        payload_hash="",
        status="success",
        error_code=None,
    )


def BuildFailedTushareObservation(
    dataset: str,
    observed_at: datetime,
    received_at: datetime,
    error_code: str,
    *,
    subject_key: str | None = None,
) -> SourceObservation:
    return SourceObservation(
        source="tushare",
        subject_key=subject_key or dataset,
        observed_at=observed_at,
        source_time=received_at,
        received_at=received_at,
        effective_at=received_at,
        data_version="tushare-unavailable",
        fields={},
        missing_reasons={dataset: error_code},
        payload_hash="",
        status="failed",
        error_code=error_code,
    )


def BuildTushareDataVersion(dataset: str, observed_at: datetime, received_at: datetime) -> str:
    return f"tushare-{dataset}:{observed_at.isoformat()}:{received_at.isoformat()}"


def ClassifyTushareError(exc: Exception) -> str:
    if isinstance(exc, (_TushareApiError, ModuleNotFoundError)):
        return f"provider_error_{exc.provider_code}" if isinstance(exc, _TushareApiError) else "sdk_not_installed"
    if isinstance(exc, PermissionError):
        return "permission_denied"
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return "timeout"
    message = str(exc).lower()
    if "429" in message or "quota" in message or "频次" in message or "权限" in message:
        return "quota_or_rate_limit"
    if "timeout" in message or "timed out" in message:
        return "timeout"
    return "sdk_error"


def _numeric_provider_code(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lstrip("-").isdigit() and len(value.lstrip("-")) <= 9:
        return int(value)
    return None


def _code_from_row(row: Mapping[str, object]) -> str | None:
    value = str(row.get("symbol") or row.get("ts_code") or "").split(".", 1)[0]
    return value if len(value) == 6 and value.isdigit() else None


def FormatTushareCode(code: str) -> str:
    return f"{code}.SH" if code.startswith(("600", "601", "603", "605", "688", "689")) else f"{code}.SZ"


def _exchange_for_code(code: str) -> str:
    return "SSE" if FormatTushareCode(code).endswith(".SH") else "SZSE"


def _board_from_market(market: str, code: str) -> str:
    normalized = market.strip().lower()
    if "创业" in market or "chinext" in normalized or code.startswith(CHINEXT_PREFIXES):
        return "chinext"
    if "科创" in market or "star" in normalized or code.startswith(("688", "689")):
        return "star"
    if code.startswith(("000", "001", "002", "003", "600", "601", "603", "605")):
        return "main"
    return "unsupported"


def _compact_date(value: object) -> date | None:
    text = str(value or "").strip().replace("-", "")
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _json_scalar(value: object) -> JsonScalar:
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _truthy(value: object) -> bool:
    return value is True or value == 1 or str(value).strip() == "1"


def BuildTushareCalendarRanges(start_date: date, end_date: date) -> tuple[tuple[date, date], ...]:
    ranges: list[tuple[date, date]] = []
    cursor = start_date
    while cursor <= end_date:
        if len(ranges) >= _MAX_CALENDAR_CHUNKS:
            raise ValueError("Tushare calendar range exceeds the bounded request limit")
        chunk_end = min(end_date, cursor + timedelta(days=_CALENDAR_CHUNK_DAYS - 1))
        ranges.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return tuple(ranges)


def CalculateTushareLatencyPercentile(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(quantile * len(ordered)) - 1)
    return round(ordered[index], 2)


def RequireTushareAwareTime(value: datetime) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Tushare observed_at must be timezone-aware")


__all__ = [
    "BuildTushareSdk",
    "TushareSdk",
    "BuildTushareCalendarObservation",
    "BuildTushareCalendarRanges",
    "BuildTushareDataVersion",
    "ClassifyTushareError",
    "BuildFailedTushareObservation",
    "BuildTushareObservation",
    "CalculateTushareLatencyPercentile",
    "ReadTushareRecords",
    "RequireTushareAwareTime",
    "BuildTushareSecurityMasterObservation",
    "FormatTushareCode",
]
