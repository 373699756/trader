"""Atomic free security-master snapshot from the official SSE and SZSE lists."""

from __future__ import annotations

import threading
import time
import warnings
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime
from datetime import time as datetime_time
from io import BytesIO
from typing import Protocol, TypedDict, cast
from zipfile import BadZipFile
from zoneinfo import ZoneInfo

from typing_extensions import Unpack

from trader.infra.http_contracts import HttpConnectionError, HttpResponse, HttpStatusError, HttpTimeout
from trader.infra.market_data import observations
from trader.infra.market_data.observations import SourceObservation
from trader.infra.market_data.source_health import SecurityMasterSourceHealth
from trader.infra.revisions import ValueRevision

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SSE_URL = "https://query.sse.com.cn/sseQuery/commonQuery.do"
_SZSE_URL = "https://www.szse.cn/api/report/ShowReport"
_SOURCE = "exchange_security_master"
_REVISION_PREFIX = "exchange-security-master"
_SUPPORTED_BOARDS = frozenset({"main", "chinext", "star"})
_SUPPORTED_EXCHANGES = frozenset({"SSE", "SZSE"})


class OfficialGetFunction(Protocol):
    def __call__(
        self,
        url: str,
        *,
        params: Mapping[str, str],
        headers: Mapping[str, str] | None,
        timeout: float,
        connect_timeout_seconds: float,
    ) -> HttpResponse: ...


class _RequiredClientOptions(TypedDict):
    timeout_seconds: float
    wall_clock: Callable[[], datetime]
    sse_fetcher: observations.ListingFetcher
    szse_fetcher: observations.ListingFetcher


class _OptionalClientOptions(TypedDict, total=False):
    minimum_rows: int
    monotonic: Callable[[], float]


class _ClientOptions(_RequiredClientOptions, _OptionalClientOptions):
    pass


class _ExchangeSourceError(RuntimeError):
    def __init__(self, source: str, cause: Exception) -> None:
        super().__init__(f"{source} security master fetch failed")
        self.source = source
        self.cause = cause


class ExchangeSecurityMasterClient:
    """Fetch and validate one all-or-nothing supported A-share identity snapshot."""

    def __init__(self, **options: Unpack[_ClientOptions]) -> None:
        timeout_seconds = options["timeout_seconds"]
        minimum_rows = options.get("minimum_rows", 4_000)
        if timeout_seconds <= 0.0:
            raise ValueError("exchange security master timeout must be positive")
        if minimum_rows <= 0:
            raise ValueError("exchange security master minimum rows must be positive")
        self._revisions = ValueRevision[tuple[observations.ExchangeSecurityMasterListing, ...]](_REVISION_PREFIX)
        self._timeout_seconds = float(timeout_seconds)
        self._minimum_rows = minimum_rows
        self._sse_fetcher = options["sse_fetcher"]
        self._szse_fetcher = options["szse_fetcher"]
        self._monotonic = options.get("monotonic", time.monotonic)
        self._wall_clock = options["wall_clock"]
        self._lock = threading.Lock()
        self._planned_count = 0
        self._success_count = 0
        self._error_count = 0
        self._timeout_count = 0
        self._consecutive_failures = 0
        self._latencies_ms: list[float] = []
        self._last_error: str | None = None
        self._snapshot_rows = 0
        self._listing_date_rows = 0
        self._last_source_time: datetime | None = None

    def fetch(self, observed_at: datetime) -> tuple[SourceObservation, ...]:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ValueError("exchange security master observed_at must be timezone-aware")
        started = self._monotonic()
        with self._lock:
            self._planned_count += 1
        try:
            try:
                sse_listings = tuple(self._sse_fetcher(self._timeout_seconds))
            except Exception as exc:
                raise _ExchangeSourceError("sse", exc) from exc
            try:
                szse_listings = tuple(self._szse_fetcher(self._timeout_seconds))
            except Exception as exc:
                raise _ExchangeSourceError("szse", exc) from exc
            listings = sse_listings + szse_listings
            normalized = _validate_snapshot(listings, self._minimum_rows, observed_at)
            received_at = self._wall_clock()
            if received_at.tzinfo is None or received_at.utcoffset() is None:
                raise ValueError("exchange security master wall clock must be timezone-aware")
            version = self._revisions.accept(normalized)
            observations = tuple(
                _to_observation(listing, observed_at=observed_at, received_at=received_at, version=version)
                for listing in normalized
            )
        except Exception as exc:
            self._record_failure(exc, started)
            raise
        self._record_success(len(observations), received_at, started)
        return observations

    def health(self) -> SecurityMasterSourceHealth:
        with self._lock:
            latencies = tuple(self._latencies_ms)
            return SecurityMasterSourceHealth(
                enabled=True,
                planned_count=self._planned_count,
                success_count=self._success_count,
                error_count=self._error_count,
                timeout_count=self._timeout_count,
                consecutive_failures=self._consecutive_failures,
                last_latency_ms=round(latencies[-1], 2) if latencies else None,
                p50_latency_ms=_percentile(latencies, 0.50),
                p95_latency_ms=_percentile(latencies, 0.95),
                last_error=self._last_error,
                snapshot_rows=self._snapshot_rows,
                listing_date_rows=self._listing_date_rows,
                last_source_time=self._last_source_time,
                timeout_seconds=self._timeout_seconds,
            )

    def _record_success(self, rows: int, source_time: datetime, started: float) -> None:
        with self._lock:
            self._success_count += 1
            self._consecutive_failures = 0
            self._last_error = None
            self._snapshot_rows = rows
            self._listing_date_rows = rows
            self._last_source_time = source_time
            self._record_latency_locked(started)

    def _record_failure(self, exc: Exception, started: float) -> None:
        error_code = _error_code(exc)
        with self._lock:
            self._error_count += 1
            self._consecutive_failures += 1
            self._timeout_count += int(error_code == "timeout" or error_code.endswith("_timeout"))
            self._last_error = error_code
            self._record_latency_locked(started)

    def _record_latency_locked(self, started: float) -> None:
        self._latencies_ms.append(max(0.0, (self._monotonic() - started) * 1_000.0))
        del self._latencies_ms[:-128]


def _validate_snapshot(
    listings: Sequence[observations.ExchangeSecurityMasterListing],
    minimum_rows: int,
    observed_at: datetime,
) -> tuple[observations.ExchangeSecurityMasterListing, ...]:
    by_code: dict[str, observations.ExchangeSecurityMasterListing] = {}
    local_date = observed_at.astimezone(_SHANGHAI).date()
    invalid = False
    for listing in listings:
        if (
            len(listing.code) != 6
            or not listing.code.isdigit()
            or not listing.name.strip()
            or listing.board not in _SUPPORTED_BOARDS
            or listing.exchange not in _SUPPORTED_EXCHANGES
            or listing.listing_date > local_date
        ):
            invalid = True
            continue
        previous = by_code.get(listing.code)
        if previous is not None:
            invalid = True
        by_code[listing.code] = listing
    exchanges = {listing.exchange for listing in by_code.values()}
    if invalid or len(by_code) < minimum_rows or exchanges != _SUPPORTED_EXCHANGES:
        raise ValueError("exchange security master snapshot is incomplete or conflicting")
    return tuple(by_code[code] for code in sorted(by_code))


def _to_observation(
    listing: observations.ExchangeSecurityMasterListing,
    *,
    observed_at: datetime,
    received_at: datetime,
    version: str,
) -> SourceObservation:
    fields = {
        "name": listing.name,
        "board": listing.board,
        "board_reliability": "verified",
        "exchange": listing.exchange,
        "listing_date": listing.listing_date.isoformat(),
    }
    return SourceObservation(
        source=_SOURCE,
        subject_key=listing.code,
        observed_at=observed_at,
        source_time=received_at,
        received_at=received_at,
        effective_at=datetime.combine(listing.listing_date, datetime_time.min, _SHANGHAI),
        data_version=version,
        fields=fields,
        missing_reasons={},
        payload_hash="",
        status="success",
        error_code=None,
    )


def FetchSseListings(
    timeout_seconds: float, *, get: OfficialGetFunction
) -> tuple[observations.ExchangeSecurityMasterListing, ...]:
    headers = {
        "Host": "query.sse.com.cn",
        "Pragma": "no-cache",
        "Referer": "https://www.sse.com.cn/assortment/stock/list/share/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
        ),
    }
    listings: list[observations.ExchangeSecurityMasterListing] = []
    for stock_type, board in (("1", "main"), ("8", "star")):
        response = _official_get(
            _SSE_URL,
            get=get,
            params={
                "STOCK_TYPE": stock_type,
                "REG_PROVINCE": "",
                "CSRC_CODE": "",
                "STOCK_CODE": "",
                "sqlId": "COMMON_SSE_CP_GPJCTPZ_GPLB_GP_L",
                "COMPANY_STATUS": "2,4,5,7,8",
                "type": "inParams",
                "isPagination": "true",
                "pageHelp.cacheSize": "1",
                "pageHelp.beginPage": "1",
                "pageHelp.pageSize": "10000",
                "pageHelp.pageNo": "1",
                "pageHelp.endPage": "1",
            },
            headers=headers,
            timeout=timeout_seconds,
        )
        payload = response.json()
        if not isinstance(payload, Mapping) or not isinstance(payload.get("result"), list):
            raise ValueError("SSE security master response shape is invalid")
        page = payload.get("pageHelp")
        if (
            not isinstance(page, Mapping)
            or any(type(page.get(field)) is not int for field in ("total", "pageNo", "pageCount"))
            or page["pageNo"] != 1 or page["pageCount"] != 1
            or not payload["result"] or page["total"] != len(payload["result"])
        ):
            raise ValueError(f"SSE {board} security master response is incomplete")
        for raw in cast(list[object], payload["result"]):
            if not isinstance(raw, Mapping):
                raise ValueError("SSE security master row shape is invalid")
            listings.append(
                observations.ExchangeSecurityMasterListing(
                    code=_code(raw.get("A_STOCK_CODE")),
                    name=str(raw.get("SEC_NAME_CN") or "").strip(),
                    listing_date=_date_value(raw.get("LIST_DATE")),
                    board=board,
                    exchange="SSE",
                )
            )
    return tuple(listings)


def FetchSzseListings(
    timeout_seconds: float, *, get: OfficialGetFunction
) -> tuple[observations.ExchangeSecurityMasterListing, ...]:
    response = _official_get(
        _SZSE_URL,
        get=get,
        params={
            "SHOWTYPE": "xlsx",
            "CATALOGID": "1110",
            "TABKEY": "tab1",
            "random": f"{time.time():.6f}",
        },
        headers={
            "Referer": "https://www.szse.cn/market/product/stock/list/index.html",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
            ),
        },
        timeout=timeout_seconds,
    )
    content = response.content
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from openpyxl.worksheet.worksheet import Worksheet

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        try:
            workbook = load_workbook(BytesIO(content), read_only=False, data_only=True)
        except (BadZipFile, InvalidFileException, KeyError, OSError, SyntaxError) as exc:
            raise ValueError("SZSE security master workbook is invalid") from exc
    try:
        sheet = workbook.active
        if not isinstance(sheet, Worksheet):
            raise ValueError("SZSE security master worksheet is missing")
        rows = sheet.iter_rows(values_only=True)
        try:
            headers = tuple(str(value).strip() if value is not None else "" for value in next(rows))
        except StopIteration as exc:
            raise ValueError("SZSE security master workbook is empty") from exc
        required = ("板块", "A股代码", "A股简称", "A股上市日期")
        try:
            indices = {name: headers.index(name) for name in required}
        except ValueError as exc:
            raise ValueError("SZSE security master workbook columns are invalid") from exc
        listings: list[observations.ExchangeSecurityMasterListing] = []
        for row in rows:
            code = _code(row[indices["A股代码"]])
            if not code:
                continue
            board = _szse_board(row[indices["板块"]])
            if board is None:
                continue
            listings.append(
                observations.ExchangeSecurityMasterListing(
                    code=code,
                    name=str(row[indices["A股简称"]] or "").strip(),
                    listing_date=_date_value(row[indices["A股上市日期"]]),
                    board=board,
                    exchange="SZSE",
                )
            )
    finally:
        workbook.close()
    return tuple(listings)


def _official_get(
    url: str,
    *,
    get: OfficialGetFunction,
    params: Mapping[str, str],
    timeout: float,
    headers: Mapping[str, str] | None = None,
) -> HttpResponse:
    last_error: Exception | None = None
    retry_delays = (1.0, 3.0, 5.0)
    for attempt in range(4):
        try:
            response = get(
                url,
                params=params,
                headers=headers,
                timeout=timeout,
                connect_timeout_seconds=min(4.0, timeout),
            )
            response.raise_for_status()
            return response
        except (HttpConnectionError, HttpTimeout) as exc:
            last_error = exc
        except HttpStatusError as exc:
            if exc.status_code < 500:
                raise
            last_error = exc
        if attempt < len(retry_delays):
            time.sleep(retry_delays[attempt])
    assert last_error is not None
    raise last_error


def _code(value: object) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(int(value)).zfill(6)
    text = str(value).strip().partition(".")[0]
    return text.zfill(6) if text.isdigit() else ""


def _date_value(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return date.fromisoformat(text)


def _szse_board(value: object) -> str | None:
    text = str(value or "").strip()
    if "创业板" in text:
        return "chinext"
    if "主板" in text:
        return "main"
    return None


def _error_code(exc: Exception) -> str:
    if isinstance(exc, _ExchangeSourceError):
        return f"{exc.source}_{_error_code(exc.cause)}"
    if isinstance(exc, (HttpTimeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, ValueError):
        return "invalid_snapshot"
    if isinstance(exc, HttpStatusError):
        return "http_error"
    if isinstance(exc, (HttpConnectionError, OSError)):
        return "connection_failed"
    return "adapter_error"


def _percentile(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(len(ordered) * quantile + 0.999999) - 1))
    return round(ordered[index], 2)


__all__ = [
    "ExchangeSecurityMasterClient",
]
