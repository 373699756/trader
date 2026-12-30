"""Demand-driven monthly history quotes, isolated from scoring and Long."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from datetime import time as wall_time
from typing import Protocol

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import FreezeHistoryReaderPort
from trader.recommendation.application.ports.market_data import MarketDataPendingError
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.frozen_performance import FrozenClosePerformance, FrozenPerformance
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.quote_freshness import (
    QuoteFreshnessAgeSeconds,
    QuoteSessionTimes,
    QuoteSnapshotTime,
)
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, TomorrowCloseEvidence
from trader.recommendation.domain.publication.freeze_identity import VisibleScoredSeats
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy

_PRICE_BATCH_SIZE = 16
_DESKTOP_LEASE_SECONDS = 120


@dataclass(frozen=True, slots=True)
class FrozenSeatPrices:
    """Chart points and mature target evidence from the same publication."""

    points: tuple[HistoryPriceAnchor, ...]
    tomorrow: TomorrowCloseEvidence | None = None
    d25: D25CloseEvidence | None = None


@dataclass(frozen=True, slots=True)
class FrozenPriceSource:
    snapshot_hash: str
    data_cutoff: date
    read: Callable[[tuple[str, ...], date, date, Callable[[], None]], Mapping[str, FrozenSeatPrices]]


@dataclass(frozen=True, order=True)
class HistoryQuoteMonth:
    year: int
    month: int

    def __post_init__(self) -> None:
        if (type(self.year) is not int or type(self.month) is not int
                or not date.min.year <= self.year <= date.max.year or not 1 <= self.month <= 12):
            raise ValueError("invalid history calendar month")


@dataclass(frozen=True)
class HistoryQuoteSettings:
    interval_seconds: float = 60
    max_age_seconds: float = 120
    timeout_seconds: float = 10
    lease_seconds: float = _DESKTOP_LEASE_SECONDS
    maximum_viewers: int = 32

    def __post_init__(self) -> None:
        if any(not math.isfinite(v) or v <= 0 for v in (
            self.interval_seconds, self.max_age_seconds, self.timeout_seconds, self.lease_seconds,
        )) or self.maximum_viewers < 1:
            raise ValueError("invalid history quote settings")
        if self.lease_seconds != _DESKTOP_LEASE_SECONDS:
            raise ValueError(f"history quote lease_seconds must be {_DESKTOP_LEASE_SECONDS} for desktop renewal")


class HistoryQuoteSourcePort(Protocol):
    def __call__(self, codes: Sequence[str], now: datetime, deadline: datetime,
                 cancelled: threading.Event) -> Sequence[MarketQuote]: ...


@dataclass(frozen=True)
class _Watch:
    months: tuple[HistoryQuoteMonth, ...]
    expires: float


@dataclass(frozen=True)
class _QuoteWindow:
    market_day: date
    snapshot_at: datetime | None


@dataclass
class _MonthScan:
    directory_position: int = 0
    pending: list[tuple[int, Strategy, date]] = field(default_factory=list)
    position: int = 0
    seats: set[tuple[date, str]] = field(default_factory=set)
    error: str = ""
    retry_at: float = 0


@dataclass(frozen=True)
class _Prices:
    through: date
    snapshot_hash: str
    data_cutoff: date
    evidence: FrozenSeatPrices | None


@dataclass(frozen=True)
class _PriceRetry:
    through: date
    snapshot_hash: str
    retry_at: float


def _closed_days(calendar: tuple[date, ...], now: datetime) -> tuple[date, ...]:
    local = now.astimezone(SHANGHAI)
    today = local.date()
    closed = local.time() >= wall_time(15)
    return tuple(day for day in calendar if day < today or (closed and day == today))


class HistoryQuotes:
    def __init__(self, records: tuple[FreezeHistoryReaderPort, ...], source: HistoryQuoteSourcePort,
                 now: Callable[[], datetime], open_dates: Callable[[], tuple[date, ...]],
                 sessions: QuoteSessionTimes, settings: HistoryQuoteSettings | None = None,
                 monotonic: Callable[[], float] = time.monotonic, *,
                 price_source: Callable[[], FrozenPriceSource] | None = None,
                 board_seats: Callable[[HistoryQuoteMonth], tuple[tuple[date, str], ...]] | None = None,
                 ) -> None:
        self._records, self._source, self._now = records, source, now
        self._board_seats = board_seats
        self._directories = tuple(
            (index, strategy) for index in range(len(records)) for strategy in (Strategy.TOMORROW, Strategy.D25)
        )
        self._open_dates, self._sessions = open_dates, sessions
        self.settings = settings if settings is not None else HistoryQuoteSettings()
        self._monotonic = monotonic
        self._lock = threading.RLock()
        self._watches: dict[str, _Watch] = {}
        self._quotes: dict[str, MarketQuote] = {}
        self._due: dict[str, float] = {}
        self._quote_gaps: set[str] = set()
        self._price_source = price_source
        self._price_error = ""
        self._price_retry_at = 0.0
        self._prices: dict[tuple[date, str], _Prices] = {}
        self._price_retries: dict[tuple[date, str], _PriceRetry] = {}
        self._month_seats: dict[HistoryQuoteMonth, tuple[float, frozenset[tuple[date, str]]]] = {}
        self._month_scans: dict[HistoryQuoteMonth, _MonthScan] = {}
        self._wake, self._stop = threading.Event(), threading.Event()
        self._thread: threading.Thread | None = None
        self._error = ""
        self._scan_error = ""
        self._priority: dict[tuple[date, str], float] = {}
        self._selection_changed = False

    def prioritize(self, record: HistoricalFreezeRecord) -> None:
        """The background reader can prioritize verified seats only inside an active watch."""
        day = record.freeze.trade_date
        month = HistoryQuoteMonth(day.year, day.month)
        with self._lock:
            self._expire()
            # The date read may finish just before the browser's watch arrives. Remember only
            # the verified keys while the immutable board can be reused, never fetch unobserved months.
            expires = self._monotonic() + self.settings.interval_seconds
            for item in VisibleScoredSeats(record.freeze):
                self._priority.pop((day, item.code), None)
                self._priority[day, item.code] = expires
            while len(self._priority) > self.settings.maximum_viewers * 6:
                del self._priority[next(iter(self._priority))]
            if not any(month in watch.months for watch in self._watches.values()):
                return
            self._selection_changed = True
        self._wake.set()

    def watch(self, viewer: str, months: tuple[HistoryQuoteMonth, ...]) -> None:
        if not viewer or len(viewer) > 64 or not 1 <= len(months) <= 2:
            raise ValueError("invalid history watch")
        with self._lock:
            self._expire()
            if viewer not in self._watches and len(self._watches) >= self.settings.maximum_viewers:
                raise OverflowError("history viewer limit reached")
            self._watches[viewer] = _Watch(tuple(sorted(set(months))), self._monotonic() + self.settings.lease_seconds)
        self._wake.set()

    def release(self, viewer: str) -> None:
        with self._lock:
            self._watches.pop(viewer, None)
        self._wake.set()

    def _yield_to_selection(self, deadline: float) -> bool:
        with self._lock:
            return self._stop.is_set() or self._selection_changed or self._monotonic() >= deadline

    def _expire(self) -> None:
        now = self._monotonic()
        self._watches = {key: value for key, value in self._watches.items() if value.expires > now}

    def cached_quotes(self, codes: Sequence[str]) -> Mapping[str, MarketQuote]:
        with self._lock:
            return {code: self._quotes[code] for code in codes if code in self._quotes}

    def price_path(
        self, day: date, code: str, anchor: float | None, now: datetime, quote: MarketQuote | None = None,
    ) -> FrozenPerformance:
        return self.price_evidence(day, code, anchor, now, quote)[0]

    def prediction_dates(self, strategy: Strategy, day: date) -> tuple[date, ...]:
        return PredictionDates(strategy, day, self._open_dates())

    def price_evidence(
        self, day: date, code: str, anchor: float | None, now: datetime, quote: MarketQuote | None,
    ) -> tuple[FrozenPerformance, FrozenSeatPrices | None]:
        """Read the chart and settlement inputs from the same immutable publication."""
        with self._lock:
            prices = self._prices.get((day, code))
            failed = bool(self._price_error) or (day, code) in self._price_retries
        dates = tuple(d for d in _closed_days(self._open_dates(), now) if day <= d)
        if not dates or dates[0] != day:
            return FrozenPerformance((), None, None, "missing"), None
        if prices is None:
            return FrozenPerformance((), None, None, "unavailable" if failed else "loading"), None
        evidence = prices.evidence
        path = FrozenClosePerformance(
            dates, evidence.points if evidence else (), anchor, observed_at=now, snapshot_hash=prices.snapshot_hash,
            quote=quote if quote is not None and quote.code == code and dates[-1] > prices.data_cutoff else None,
        )
        if failed:
            return replace(path, retained_through=min(prices.through, prices.data_cutoff)), None
        if evidence and any(
            item.publication_hash != prices.snapshot_hash or item.code != code or item.signal_date != day
            for item in (evidence.tomorrow, evidence.d25) if item is not None
        ):
            raise ValueError("history_price_identity_mismatch")
        return path, evidence

    def diagnostic(self) -> tuple[str, int, int]:
        with self._lock:
            error = self._scan_error or self._price_error or self._error or ("partial" if self._quote_gaps else "")
            return error, len(self._watches), len(self._quotes)

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None:
                return False
            self._thread = threading.Thread(target=self._run, name="trader-history-quotes", daemon=True)
            self._thread.start()
        return True

    def stop(self, *, wait: bool = True, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if wait and thread is not None:
            thread.join((deadline or ShutdownDeadline.start(self.settings.timeout_seconds + 1)).remaining_seconds())
        alive = thread is not None and thread.is_alive()
        return ShutdownStep("history_quotes", not alive, alive)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.refresh()
            except (OSError, RuntimeError, ValueError) as exc:
                with self._lock:
                    self._error = type(exc).__name__
            self._wake.wait(1)

    def refresh(self) -> None:
        """One bounded worker iteration; injectable clocks make cadence testable."""
        with self._lock:
            self._expire()
            months = {month for watch in self._watches.values() for month in watch.months}
            tick = self._monotonic()
            self._priority = {seat: expires for seat, expires in self._priority.items() if expires > tick}
            priority = {(day, code) for day, code in self._priority if HistoryQuoteMonth(day.year, day.month) in months}
            self._selection_changed = False
        pending_seats = priority.difference(*(seats for _, seats in self._month_seats.values()))
        if pending_seats and not self._stop.is_set():
            if self._price_source is not None:
                self._refresh_prices(pending_seats, self._now().astimezone(SHANGHAI))
            with self._lock:
                self._expire()
                if {month for watch in self._watches.values() for month in watch.months} != months:
                    return
            self._refresh_quotes({code for _, code in pending_seats}, months, self._now().astimezone(SHANGHAI))
        scan_deadline = self._monotonic() + self.settings.timeout_seconds
        self._month_scans = {month: scan for month, scan in self._month_scans.items() if month in months}
        self._month_seats = {month: value for month, value in self._month_seats.items() if month in months}
        resuming = any(not scan.error for scan in self._month_scans.values())
        pending = False
        for month in sorted(months):
            cached = self._month_seats.get(month)
            scan = self._month_scans.get(month)
            now_tick = self._monotonic()
            if scan is not None and scan.retry_at > now_tick:
                continue
            if cached is not None and (cached[0] > now_tick or resuming and scan is None):
                continue
            try:
                monthly = self._scan_month(month, scan_deadline)
            except (OSError, RuntimeError, ValueError) as exc:
                # Retry the failed directory or day in place. Only a complete scan replaces the last good month.
                failed = self._month_scans[month]
                failed.error = type(exc).__name__
                failed.retry_at = self._monotonic() + self.settings.interval_seconds
                continue
            if monthly is None:
                pending = True
                break
            self._month_seats[month] = (self._monotonic() + self.settings.interval_seconds, monthly)
        seats = {seat for _, monthly_seats in self._month_seats.values() for seat in monthly_seats}
        if self._board_seats is not None:
            for month in months:
                seats.update(self._board_seats(month))
        seats.update(priority)
        codes = {code for _, code in seats}
        with self._lock:
            self._scan_error = next(
                (scan.error for scan in self._month_scans.values() if scan.error),
                "history_month_scan_pending" if pending else "",
            )
            if pending or self._stop.is_set():
                return
            self._expire()
            if {month for watch in self._watches.values() for month in watch.months} != months:
                return
            self._quotes = {code: quote for code, quote in self._quotes.items() if code in codes}
            self._due = {code: due for code, due in self._due.items() if code in codes}
            self._quote_gaps.intersection_update(codes)
            self._prices = {seat: prices for seat, prices in self._prices.items() if seat in seats}
            self._price_retries = {seat: retry for seat, retry in self._price_retries.items() if seat in seats}
            if not codes:
                self._error = ""
                self._price_error = ""
                self._price_retry_at = 0.0
                return
        if self._price_source is not None and not self._stop.is_set():
            self._refresh_prices(seats, self._now().astimezone(SHANGHAI))
            with self._lock:
                self._expire()
                if {month for watch in self._watches.values() for month in watch.months} != months:
                    return
        self._refresh_quotes(codes, months, self._now().astimezone(SHANGHAI))

    def _refresh_prices(self, seats: set[tuple[date, str]], now: datetime) -> None:
        dates = _closed_days(self._open_dates(), now)
        if self._price_source is None or not dates or self._monotonic() < self._price_retry_at:
            return
        through = dates[-1]
        deadline = self._monotonic() + self.settings.timeout_seconds
        try:
            source = self._price_source()
        except MarketDataPendingError:
            return
        except (OSError, RuntimeError, ValueError):
            with self._lock:
                self._price_error = "history_publication_unavailable"
                self._price_retry_at = self._monotonic() + self.settings.interval_seconds
            return
        with self._lock:
            self._price_error = ""

        def check() -> None:
            if self._stop.is_set() or self._monotonic() >= deadline:
                raise InterruptedError("history_price_read_cancelled")

        due: dict[tuple[date, int], list[str]] = {}
        for day, code in sorted(seats, reverse=True):
            cached = self._prices.get((day, code))
            retry = self._price_retries.get((day, code))
            if retry and (retry.through != through or retry.snapshot_hash != source.snapshot_hash):
                with self._lock:
                    del self._price_retries[day, code]
                retry = None
            if day > through or (cached and cached.through == through and cached.snapshot_hash == source.snapshot_hash):
                continue
            if retry and retry.retry_at > self._monotonic():
                continue
            # A batch may not fit in one worker tick. Resume its members individually.
            size = 1 if retry else _PRICE_BATCH_SIZE
            due.setdefault((day, size), []).append(code)
        for (day, size), codes in due.items():
            month = HistoryQuoteMonth(day.year, day.month)
            batches = [tuple(codes[i:i + size]) for i in range(0, len(codes), size)]
            while batches:
                if self._yield_to_selection(deadline):
                    return
                batch = batches.pop(0)
                try:
                    evidence = source.read(batch, day, through, check)
                except MarketDataPendingError:
                    # The startup snapshot has not been bound yet. Retry on the next worker tick.
                    return
                except (OSError, RuntimeError, ValueError):
                    if len(batch) > 1 and self._monotonic() < deadline:
                        # Isolate a bad code without delaying the other seats for a full refresh interval.
                        batches[:0] = [(code,) for code in batch]
                        continue
                    evidence = None
                with self._lock:
                    self._expire()
                    if self._stop.is_set() or not any(month in watch.months for watch in self._watches.values()):
                        return
                    tick = self._monotonic()
                    for code in batch:
                        if tick >= deadline or evidence is None:
                            retry_at = tick if len(batch) > 1 else tick + self.settings.interval_seconds
                            self._price_retries[day, code] = _PriceRetry(through, source.snapshot_hash, retry_at)
                        else:
                            self._price_retries.pop((day, code), None)
                            self._prices[day, code] = _Prices(
                                through, source.snapshot_hash, source.data_cutoff, evidence.get(code),
                            )

    def _refresh_quotes(self, codes: set[str], months: set[HistoryQuoteMonth], now: datetime) -> None:
        window = self._quote_window(now)
        if window is None or self._stop.is_set():
            return
        with self._lock:
            due_codes = tuple(sorted(
                code for code in codes
                if self._due.get(code, 0) <= self._monotonic()
                and (window.snapshot_at is None or not self._valid(self._quotes.get(code), now, window))
            ))
            for code in due_codes:
                self._due[code] = self._monotonic() + self.settings.interval_seconds
        if not due_codes:
            return
        try:
            quotes = self._source(due_codes, now, now + timedelta(seconds=self.settings.timeout_seconds), self._stop)
        except (OSError, RuntimeError, ValueError):
            with self._lock:
                self._quote_gaps.update(due_codes)
            raise
        completed = self._now().astimezone(SHANGHAI)
        completed_window = self._quote_window(completed)
        requested = set(due_codes)
        with self._lock:
            self._expire()
            watched_months = {month for watch in self._watches.values() for month in watch.months}
            self._quote_gaps.update(requested)
            if watched_months != months:
                # The discarded request still consumes the refresh interval for retained seats.
                self._quote_gaps.intersection_update(
                    code for month, (_, seats) in self._month_seats.items() if month in watched_months for _, code in seats
                )
                return
            self._error = ""
            for quote in quotes:
                previous = self._quotes.get(quote.code)
                if (quote.code in requested and quote.price is not None and not isinstance(quote.price, bool)
                        and math.isfinite(quote.price) and quote.price > 0
                        and quote.source_time.utcoffset() is not None and quote.source_time <= completed
                        and quote.source_time.astimezone(SHANGHAI).date() == window.market_day
                        and (previous is None or quote.source_time >= previous.source_time)):
                    self._quotes[quote.code] = quote
                    # A retained price can be displayed without satisfying this refresh.
                    if completed_window is not None and self._valid(quote, completed, completed_window):
                        self._quote_gaps.discard(quote.code)

    def _scan_month(self, month: HistoryQuoteMonth, deadline: float) -> frozenset[tuple[date, str]] | None:
        scan = self._month_scans.get(month)
        if scan is None:
            scan = _MonthScan()
            self._month_scans[month] = scan
        while scan.directory_position < len(self._directories):
            if self._yield_to_selection(deadline):
                return None
            index, strategy = self._directories[scan.directory_position]
            dates = self._records[index].list_dates(strategy, year=month.year, month=month.month)
            scan.pending.extend((index, strategy, day) for day in dates)
            scan.directory_position += 1
        while scan.position < len(scan.pending):
            if self._yield_to_selection(deadline):
                return None
            index, strategy, day = scan.pending[scan.position]
            record = self._records[index].load_history(strategy, day)
            if record is not None:
                scan.seats.update((day, item.code) for item in VisibleScoredSeats(record.freeze))
            scan.position += 1
        self._month_scans.pop(month, None)
        return frozenset(scan.seats)

    def _quote_window(self, now: datetime) -> _QuoteWindow | None:
        market_day = max((day for day in self._open_dates() if day <= now.date()), default=None)
        if market_day is None:
            raise ValueError("history trading calendar unavailable")
        if market_day != now.date():
            return _QuoteWindow(market_day, datetime.combine(market_day, wall_time(15), SHANGHAI))
        if now.hour * 60 + now.minute < self._sessions.morning_open:
            return None
        return _QuoteWindow(market_day, QuoteSnapshotTime(now, sessions=self._sessions))

    def _valid(self, quote: MarketQuote | None, now: datetime, window: _QuoteWindow) -> bool:
        if quote is None or quote.source_time.utcoffset() is None or quote.source_time > now:
            return False
        if quote.source_time.astimezone(SHANGHAI).date() != window.market_day:
            return False
        if window.snapshot_at is not None:
            return quote.source_time >= window.snapshot_at
        return QuoteFreshnessAgeSeconds(quote.source_time, now, sessions=self._sessions) <= self.settings.max_age_seconds

    def quote_status(self, quote: MarketQuote, now: datetime) -> str:
        try:
            now = now.astimezone(SHANGHAI)
            window = self._quote_window(now)
        except (OSError, RuntimeError, ValueError):
            return "retained"
        return "live" if window is not None and self._valid(quote, now, window) else "retained"
