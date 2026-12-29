"""Sina full-market quote fallback adapter."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, TypedDict
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from typing_extensions import Unpack

from trader.infra.http_contracts import HttpError, HttpTimeout, HttpTransport
from trader.infra.workers import (
    BoundedExecutor,
    InjectedExecutor,
    SubmitOrReject,
)
from trader.recommendation.domain.market.eligibility import HasStOrDelistingName
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.infra.normalization.quote import (
    BuildMarketQuote,
    MarketQuoteInput,
    NormalizeQuotes,
    ParseVolume,
    ToFloat,
)

SessionFactory = Callable[[], HttpTransport]
COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
QUOTE_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
_REQUEST_ATTEMPTS = 2
_MAX_PAGE_SIZE = 100
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_SOURCE_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SOURCE_CLOCK = re.compile(r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?")
_SOURCE_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})?"
)


@dataclass(frozen=True)
class _SinaRequest:
    as_json: bool
    session: HttpTransport | None = None
    deadline: datetime | None = None
    cancel_event: threading.Event | None = None


@dataclass(frozen=True)
class _SinaPage:
    rows: tuple[Mapping[str, object], ...]
    received_at: datetime


class _SinaRequiredOptions(TypedDict):
    timeout_seconds: float
    session_factory: SessionFactory
    worker_pool: BoundedExecutor | None


class _SinaOptionalOptions(TypedDict, total=False):
    workers: int
    page_size: int
    cancel_requested: Callable[[], bool]
    wall_clock: Callable[[], datetime]


class _SinaOptions(_SinaRequiredOptions, _SinaOptionalOptions):
    pass


class SinaClient:
    def __init__(
        self,
        **options: Unpack[_SinaOptions],
    ) -> None:
        self._timeout_seconds = options["timeout_seconds"]
        self._workers = max(1, options.get("workers", 5))
        self._page_size = max(20, min(_MAX_PAGE_SIZE, options.get("page_size", 80)))
        self._session_factory = options["session_factory"]
        self._worker_pool = options["worker_pool"]
        self._cancel_requested = options.get("cancel_requested", lambda: False)
        self._wall_clock = options.get("wall_clock", lambda: datetime.now(timezone.utc))

    def fetch_market(
        self,
        now: datetime | None = None,
        *,
        deadline: datetime | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[MarketQuote, ...]:
        self._ensure_running(deadline, cancel_event)
        with ExitStack() as sessions:
            session = sessions.enter_context(self._session_factory())
            total_text = self._get_text(
                COUNT_URL,
                {"node": "hs_a"},
                session=session,
                deadline=deadline,
                cancel_event=cancel_event,
            )
            total_match = re.search(r"\d+", total_text)
            if total_match is None:
                raise RuntimeError("sina quote count was invalid")
            total = int(total_match.group(0))
            page_count = max(1, math.ceil(total / self._page_size))
            pages: dict[int, _SinaPage] = {}
            pool = InjectedExecutor(self._worker_pool)
            # One exclusive transport per in-flight page. Reuse it only after
            # completion so Requests' per-handle lock cannot serialize pages.
            available = [session]
            futures: dict[Future[_SinaPage], tuple[int, HttpTransport]] = {}
            next_page = 1
            possible_rows = 0
            undated_rows = 0
            try:
                while next_page <= page_count or futures:
                    while next_page <= page_count and len(futures) < self._workers:
                        self._ensure_running(deadline, cancel_event)
                        transport = available.pop() if available else sessions.enter_context(self._session_factory())
                        future = SubmitOrReject(
                            pool,
                            self._fetch_page,
                            next_page,
                            session=transport,
                            deadline=deadline,
                            cancel_event=cancel_event,
                        )
                        futures[future] = next_page, transport
                        next_page += 1
                    completed, _ = wait(futures, return_when=FIRST_COMPLETED)
                    for future in completed:
                        page, transport = futures.pop(future)
                        available.append(transport)
                        payload = future.result()
                        pages[page] = payload
                        # A clock alone can never become dated by waiting for the last page.
                        # Count even outstanding requests at the full provider page limit.
                        undated = sum(_missing_source_date(row) for row in payload.rows)
                        undated_rows += undated
                        possible_rows += len(payload.rows) - undated
                        remaining_pages = page_count - len(pages)
                        if undated_rows and possible_rows + remaining_pages * _MAX_PAGE_SIZE < total:
                            raise RuntimeError("sina_source_time_unknown")
            finally:
                wait(futures)
        # Cross sections are grouped by the full-market batch, independently of page receipt.
        last_receipt = now or max(page.received_at for page in pages.values())
        batch_version = f"sina:{int(last_receipt.timestamp())}"
        quotes = tuple(
            quote
            for number in range(1, page_count + 1)
            for quote in NormalizeQuotes(
                pages[number].rows,
                now or pages[number].received_at,
                normalizer=lambda row, received: _quote_from_row(row, received, batch_version),
            )
        )
        unique_codes = {quote.code for quote in quotes}
        if len(unique_codes) < total:
            if any(_source_time(row, now or page.received_at) is None for page in pages.values() for row in page.rows):
                raise RuntimeError("sina_source_time_unknown")
            raise RuntimeError(f"sina quote coverage is incomplete: {len(quotes)}/{total}")
        return quotes

    def probe_market(self) -> None:
        with self._session_factory() as session:
            total_text = self._get_text(COUNT_URL, {"node": "hs_a"}, session=session)
        total_match = re.search(r"\d+", total_text)
        if total_match is None or int(total_match.group(0)) <= 0:
            raise RuntimeError("sina recovery probe returned an invalid count")

    def _fetch_page(
        self,
        page: int,
        *,
        session: HttpTransport | None = None,
        deadline: datetime | None = None,
        cancel_event: threading.Event | None = None,
    ) -> _SinaPage:
        result = self._request(
            QUOTE_URL,
            {
                "page": str(page),
                "num": str(self._page_size),
                "sort": "symbol",
                "asc": "1",
                "node": "hs_a",
                "symbol": "",
                "_s_r_a": "page",
            },
            _SinaRequest(as_json=True, session=session, deadline=deadline, cancel_event=cancel_event),
        )
        if not isinstance(result, _SinaPage):
            raise RuntimeError(f"sina page {page} was not a list")
        return result

    def _get_text(
        self,
        url: str,
        params: Mapping[str, str],
        *,
        session: HttpTransport | None = None,
        deadline: datetime | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        value = self._request(
            url,
            params,
            _SinaRequest(
                as_json=False,
                session=session,
                deadline=deadline,
                cancel_event=cancel_event,
            ),
        )
        if not isinstance(value, str):
            raise RuntimeError("sina text response was invalid")
        return value

    def _request(
        self,
        url: str,
        params: Mapping[str, str],
        request: _SinaRequest,
    ) -> str | _SinaPage:
        last_error: Exception | None = None
        for _attempt in range(_REQUEST_ATTEMPTS):
            self._ensure_running(request.deadline, request.cancel_event)
            try:
                with self._session_factory() if request.session is None else nullcontext(request.session) as session:
                    response = session.get(
                        url,
                        params=dict(params),
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=self._remaining_timeout(request.deadline),
                        cancel_requested=lambda: (
                            self._cancel_requested()
                            or (request.cancel_event is not None and request.cancel_event.is_set())
                        ),
                    )
                    response.raise_for_status()
                    if request.as_json:
                        # Capture receipt in the worker, before decoding or waiting for any other page.
                        received_at = self._wall_clock()
                        rows = response.json()
                        if not isinstance(rows, list):
                            raise RuntimeError("sina quote page was not a list")
                        result: str | _SinaPage = _SinaPage(tuple(row for row in rows if isinstance(row, dict)), received_at)
                    else:
                        result = response.text
            except (HttpError, ValueError, OSError) as exc:
                last_error = exc
                continue
            self._ensure_running(request.deadline, request.cancel_event)
            return result
        raise RuntimeError(f"sina request failed after {_REQUEST_ATTEMPTS} attempts: {last_error}") from last_error

    def _remaining_timeout(self, deadline: datetime | None) -> float:
        if deadline is None:
            return self._timeout_seconds
        remaining = min(self._timeout_seconds, (deadline - self._wall_clock()).total_seconds())
        if remaining <= 0:
            raise HttpTimeout("sina_deadline_exceeded")
        return remaining

    def _ensure_running(
        self,
        deadline: datetime | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if self._worker_pool is not None and not self._worker_pool.is_running():
            raise RuntimeError("sina worker executor stopped")
        if self._cancel_requested():
            raise RuntimeError("sina source lane stopped")
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("sina hedge cancelled")
        if deadline is not None and self._wall_clock() >= deadline:
            raise RuntimeError("sina deadline exceeded")


def _quote_code(row: Mapping[str, object]) -> str | None:
    code, symbol = row.get("code"), row.get("symbol")
    if "code" in row and (not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code)):
        return None
    if "symbol" not in row:
        return code if isinstance(code, str) else None
    if not isinstance(symbol, str) or not re.fullmatch(r"(?:sh6|sz[03]|bj[489])[0-9]{5}", symbol):
        return None
    if code is not None and code != symbol[2:]:
        return None
    return symbol[2:]


def _quote_from_row(row: Mapping[str, object], received_at: datetime, batch_version: str) -> MarketQuote | None:
    code = _quote_code(row)
    if code is None:
        return None
    source_time = _source_time(row, received_at)
    if source_time is None:
        return None
    name = str(row.get("name") or "").strip()
    high = ToFloat(row.get("high"))
    low = ToFloat(row.get("low"))
    pct_change = ToFloat(row.get("changepercent"))
    price = ToFloat(row.get("trade"))
    settlement = ToFloat(row.get("settlement"))
    return BuildMarketQuote(
        MarketQuoteInput(
            code=code,
            name=name,
            price=price,
            previous_close=settlement,
            open_price=ToFloat(row.get("open")),
            high=high,
            low=low,
            pct_change=pct_change,
            change_5m=None,
            speed=None,
            volume_ratio=None,
            turnover_rate=ToFloat(row.get("turnoverratio")),
            amount=ToFloat(row.get("amount")),
            volume=ParseVolume(row.get("volume")),
            amplitude=_amplitude(high, low, settlement),
            market_cap=_scaled_market_cap(row.get("mktcap")),
            industry="",
            source="sina",
            source_time=source_time,
            received_time=received_at,
            data_version=batch_version,
            is_st=HasStOrDelistingName(name),
            is_suspended=price is None or price <= 0,
        )
    )


def _missing_source_date(row: Mapping[str, object]) -> bool:
    stamp = row.get("ticktime")
    return (
        not row.get("day") and not row.get("date")
        and isinstance(stamp, str) and _SOURCE_CLOCK.fullmatch(stamp.strip()) is not None
    )


def _source_time(row: Mapping[str, object], received_at: datetime) -> datetime | None:
    raw_time = row.get("ticktime")
    if not isinstance(raw_time, str) or received_at.tzinfo is None or received_at.utcoffset() is None:
        return None
    stamp = raw_time.strip()
    supplied_dates: list[date] = []
    for field in ("day", "date"):
        raw_date = row.get(field)
        if raw_date is None or raw_date == "":
            continue
        if not isinstance(raw_date, str) or _SOURCE_DATE.fullmatch(raw_date.strip()) is None:
            return None
        try:
            supplied_dates.append(date.fromisoformat(raw_date.strip()))
        except ValueError:
            return None
    if len(set(supplied_dates)) > 1:
        return None
    if _SOURCE_TIMESTAMP.fullmatch(stamp) is None:
        # HQNodeData commonly supplies only a clock. Its quote date cannot be
        # inferred from when an old or repeated response happens to arrive.
        if not supplied_dates or _SOURCE_CLOCK.fullmatch(stamp) is None:
            return None
        stamp = f"{supplied_dates[0].isoformat()}T{stamp}"
    try:
        parsed = datetime.fromisoformat(f"{stamp[:-1]}+00:00" if stamp.endswith("Z") else stamp)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=_SHANGHAI)
    source_time = parsed.astimezone(_SHANGHAI)
    if supplied_dates and source_time.date() != supplied_dates[0]:
        return None
    return source_time if source_time <= received_at else None


def _amplitude(high: float | None, low: float | None, previous_close: float | None) -> float | None:
    if high is None or low is None or previous_close is None or previous_close <= 0:
        return None
    return (high - low) / previous_close * 100.0


def _scaled_market_cap(raw: object) -> float | None:
    value = ToFloat(raw)
    return value * 10_000 if value is not None else None


__all__ = ["SinaClient"]
