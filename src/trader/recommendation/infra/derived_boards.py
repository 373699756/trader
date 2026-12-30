"""Run independent candidate boards without publishing to any trained profile."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import lru_cache, partial
from pathlib import Path

from trader.download.infra.market_factors import MarketFactors
from trader.download.infra.v8_panel import RequireV8Batches, V8MissingBatches
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings import RuntimeSettings
from trader.infra.settings.parser import ConfigurationError
from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.board_history import BoardHistory
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.application.research_boards import BoardQueries, BoardView, V8Anchor, V8Close, V8Result
from trader.recommendation.domain.market.models import MarketQuote
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.v6_ranking import V6Comparison, V6Ranking, V6Weights
from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WINDOW
from trader.recommendation.domain.v8_intraday import BuildV8LocalBars
from trader.recommendation.domain.v9 import V9Ranking
from trader.recommendation.infra.board_records import BoardRecordError, BoardRecords
from trader.recommendation.infra.market_data.market_feature_service import MarketFeatureService
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.policy_settings import BuildCadencePolicy
from trader.recommendation.infra.settings.models import StrategySettings
from trader.recommendation.infra.v6_settings import LoadV6Settings, V6Settings
from trader.recommendation.infra.v6_sources import LiveV1Industries, LiveV6Quotes, RankV6Observations, V6SourceReader
from trader.recommendation.infra.v8_inference import RunV8Inference
from trader.recommendation.infra.v8_local import CaptureV8Inputs, ReadV8Financials, ReadV8LocalHistory, V8LocalHistory
from trader.recommendation.infra.v8_panel import ReadV8Panel
from trader.recommendation.infra.v9_board import V9Board

_Clock = Callable[[], datetime]
_Calendar = Callable[[], tuple[date, ...]]
_Observer = Callable[[FreezeObservation], None]
_FAILURES = (OSError, ValueError, RuntimeError, sqlite3.Error, ArithmeticError)


def BoardFailure(error: Exception) -> str:
    code = str(error).partition(":")[0]
    return code if re.fullmatch("(?:v[689]|board)_[a-z0-9_]{1,64}", code) else "board_input_unavailable"


@dataclass(frozen=True)
class _Window:
    dates: tuple[date, ...]
    day: date
    phase: str


class BoardEngine:
    """CLI and background runs use the same cutoff, source checks and record paths."""

    def __init__(
        self, settings: RuntimeSettings, strategy: StrategySettings, policy: SQLiteIoPolicy,
        now: _Clock, *, root: Path | None = None, v8_enabled: bool = True,
    ) -> None:
        self.root = root or settings.data_paths.root / "research" / "candidates"
        self._history_root = settings.data_paths.history
        self.factors_path = (root if root is not None else self._history_root) / "daily_factors.sqlite3"
        self.sqlite_policy = policy
        self.now = now
        self._open = settings.pipeline.market_sessions.morning_open
        self._targets = strategy.prediction_targets
        self._weights: V6Settings | None
        try:
            self._weights = LoadV6Settings(settings.config_path.parent)
        except ConfigurationError:
            # Invalid research weights block new V6 rankings only.
            self._weights = None
        self._sources = V6SourceReader(settings.data_paths, sqlite_policy=policy)
        # Two V6 strategy cuts and one shared V8 basket. Retain only matched rows.
        self._load_closing_quotes = lru_cache(maxsize=3)(self._sources.closing_quotes)
        self._records = BoardRecords(self.root)
        self.queries = BoardQueries(now, self._open, settings.pipeline.round_timeout_seconds, v8_enabled=v8_enabled)
        self.history = BoardHistory(now, self.queries)
        self._tomorrow = _Inputs()
        self._d25 = _Inputs()
        self._wake = threading.Event()
        self._sessions = BuildCadencePolicy(settings.pipeline).sessions
        self._timeout = settings.pipeline.round_timeout_seconds
        self.v9 = V9Board(self.root, self._history_root, policy, now, self._timeout)
        self._v9_wake = threading.Event()
        self._v9_live: dict[Strategy, BoardView[V9Ranking]] = {}
        self._v8_wake = threading.Event() if v8_enabled else None
        self._live_history: V8LocalHistory | None = None
        self._financial_age = strategy.long_research.financial_max_age_days
        self._research: PublishedCompanyResearch | None = None
        self._last_live: BoardView[V8Result] | None = None
        self._last_version: str | None = None

    def bind_market(self, market: MarketFeatureService) -> None:
        self.queries.bind_market(market.quotes.candidate_snapshot, market.references.static_reference)
        self._research = market.research

    def _load_history(self, strategy: Strategy | None, before: date, *, v9: bool = False) -> None:
        lane = ("v9" if v9 else "v6") if strategy else "v8"
        known = set(self.history.dates(lane, strategy or Strategy.TOMORROW))
        try:
            dates = self._records.dates(strategy, v9=v9)
        except BoardRecordError:
            return
        for day in dates:
            if day >= before or day in known:
                continue
            try:
                if strategy is None:
                    daily = self._records.read_v8(day)
                    if daily is not None and daily.close is not None:
                        self.history.install_v8(daily)
                elif v9:
                    local = self._records.read_v9(strategy, day)
                    if local is not None:
                        self.history.install_v9(local)
                else:
                    original = self._records.read_v6_history(strategy, day)
                    if original is not None:
                        self.history.install_v6(*original)
            except BoardRecordError:
                # A corrupt day cannot displace another day's verified record.
                continue

    def _weights_for(self, target: PredictionTarget) -> V6Weights:
        if self._weights is None:
            raise ConfigurationError("v6_weights_invalid")
        weights = self._weights.for_strategy(target.strategy)
        if any(self._targets.for_profile(profile, target.strategy) != target for profile in weights.profiles):
            raise ValueError("v6_target_mismatch")
        return weights

    def observers(self, profile: ScoringProfileId) -> tuple[_Observer, ...]:
        if profile == "v1":
            return (partial(self._observe, profile),)
        if self._weights is None or (
            profile not in self._weights.tomorrow.profiles and profile not in self._weights.d25.profiles
        ):
            return ()
        return (partial(self._observe, profile),)

    def _observe(self, profile: ScoringProfileId, observation: FreezeObservation) -> None:
        event = observation.event
        if event.stage == "local" and event.strategy in (Strategy.TOMORROW, Strategy.D25):
            if profile != "v1" and (
                self._weights is None or profile not in self._weights.for_strategy(event.strategy).profiles
            ):
                return
            inputs = self._tomorrow if event.strategy is Strategy.TOMORROW else self._d25
            inputs.add(profile, observation)
            if profile == "v1":
                self._v9_wake.set()
            if inputs is self._tomorrow and profile == "v1" and self._v8_wake is not None:
                self._v8_wake.set()
            self._wake.set()

    def _window(self, calendar: _Calendar, now: datetime) -> _Window:
        dates = calendar()
        day = now.date()
        if not dates or not dates[0] <= day <= dates[-1]:
            raise TradingCalendarUnavailableError("calendar_unavailable")
        known = tuple(item for item in dates if item <= day)
        minute = now.hour * 60 + now.minute
        if known[-1] < day or minute >= 900:
            return _Window(known, known[-1], "closed")
        return _Window(known, day, "preopen" if minute < self._open else "live")

    def closed_v6(self, strategy: Strategy, day: date, *, save: bool) -> V6Ranking:
        target = self._targets.for_profile("v1", strategy)
        now = self.now()
        _require_closed(day, now)
        saved = self._records.read_v6(target, day)
        if saved is not None:
            if (saved.generated_at or saved.observed_at) > now:
                raise ValueError("v6_record_not_visible")
            return saved
        result = self._sources.rank(target, day, as_of=now, weights=self._weights_for(target))
        generated = self.now()
        if generated < now:
            raise ValueError("v6_clock_regressed")
        result = replace(result, generated_at=generated)
        return self._records.publish_v6(target, result) if save else result

    def compare_v6(self, strategy: Strategy, day: date) -> V6Comparison:
        target = self._targets.for_profile("v1", strategy)
        now = self.now()
        _require_closed(day, now)
        return self._sources.compare(target, day, as_of=now, weights=self._weights_for(target))

    def closed_v9(self, strategy: Strategy, dates: tuple[date, ...], *, save: bool) -> V9Ranking:
        if not dates:
            raise ValueError("v9_calendar_missing")
        now, day = self.now(), dates[-1]
        _require_closed(day, now)
        saved = self._records.read_v9(strategy, day)
        if saved is not None:
            if saved.generated_at > now:
                raise ValueError("v9_record_not_visible")
            return saved
        target = self._targets.for_profile("v1", strategy)
        result = self.v9.close(target, dates, now, self._sources)
        if result.generated_at < now:
            raise ValueError("v9_clock_regressed")
        return self._records.publish_v9(result) if save else result

    def eligible_industries(self, day: date, *, as_of: datetime | None = None) -> tuple[tuple[str, str], ...]:
        now = as_of if as_of is not None else self.now()
        _require_closed(day, now)
        return self._sources.eligible_industries(self._targets.v1.tomorrow, day, as_of=now)

    def _previous(self, dates: tuple[date, ...], now: datetime) -> V8Result | None:
        prior = self._records.previous_v8(dates[-1])
        if prior is not None and (prior.trade_date != dates[-2] or prior.generated_at > now):
            raise ValueError("v8_previous_session_missing")
        return prior

    def closed_v8(
        self, dates: tuple[date, ...], *, save: bool, weights: Path | None = None,
    ) -> V8Result:
        if not dates:
            raise ValueError("v8_calendar_missing")
        now, day = self.now(), dates[-1]
        _require_closed(day, now)
        saved = self._records.read_v8(day)
        if saved is not None:
            if saved.generated_at > now:
                raise ValueError("v8_record_not_visible")
            return saved
        weights = weights or self.root / "v8" / "m2alpha-m2m.pt"
        live = self._last_live.result if self._last_live is not None and self._last_live.trade_date == day else None
        signal_codes = frozenset(row.code for row in live.basket.positions) if live else frozenset()
        if not signal_codes and not weights.is_file():
            raise ValueError("v8_weights_missing")
        if len(dates) < V8_WINDOW:
            raise ValueError("v8_window_incomplete")
        capture, digest, industries = self._sources.v8_close(self._targets.v1.tomorrow, day, now)
        observed = capture.native.evaluated_at
        if observed.date() != day or observed.hour < 15 or observed > now:
            raise ValueError("v8_close_capture_mismatch")
        eligible = frozenset(code for code, _ in industries)
        quotes, financials = CaptureV8Inputs(capture, self._financial_age, eligible)
        history = ReadV8LocalHistory(
            self._history_root, trade_dates=dates[-V8_WINDOW:-1], as_of=now, codes=eligible,
            sqlite_policy=self.sqlite_policy, cached=self._live_history,
        )
        bars = BuildV8LocalBars(
            history.rows, quotes, industries, financials=financials, observed=observed,
            sessions=self._sessions, max_age=self._timeout, closing=True, signal_codes=signal_codes,
        )
        prices = {bar.ts_code: bar.close for bar in bars if bar.trade_date == day}
        prior = self._previous(dates, now)
        previous = tuple(row.code for row in prior.basket.positions) if prior else ()
        signal_at = None
        if live and signal_codes and signal_codes.issubset(prices):
            signal_at = live.generated_at
            positions = tuple(replace(row, price=prices[row.code]) for row in live.basket.positions)
            basket = replace(live.basket, positions=positions)
        else:
            if not weights.is_file():
                raise ValueError("v8_weights_missing")
            basket = RunV8Inference(weights, bars, day, eligible, previous)
        if not basket.positions:
            raise ValueError("v8_close_coverage_short")
        by_code = {q.code: q for q in quotes}
        anchors = []
        for row in basket.positions:
            q = by_code[row.code]
            if q.previous_close is None or q.previous_close <= 0 or not q.name.strip():
                raise ValueError("v8_close_capture_mismatch")
            anchors.append(V8Anchor(q.code, q.name, q.board.value, q.source_time, (row.price / q.previous_close - 1) * 100))
        close = V8Close(
            digest, signal_at, tuple(anchors), self._targets.v1.tomorrow.identity, self._targets.v1.d25.identity,
        )
        generated = self.now()
        if generated < now:
            raise ValueError("v8_clock_regressed")
        source = CanonicalDigest((history.source_hash, close, live.source_hash if signal_at and live else None, basket))
        result = V8Result(day, observed, generated, source, prior.trade_date if prior else None, basket, close)
        return self._records.publish_v8(result) if save else result

    def compare_v8_panel(self, dates: tuple[date, ...], *, weights: Path | None = None) -> V8Result:
        now = self.now()
        if not dates:
            raise ValueError("v8_calendar_missing")
        day = dates[-1]
        _require_closed(day, now)
        weights = weights or self.root / "v8" / "m2alpha-m2m.pt"
        if not weights.is_file():
            raise ValueError("v8_weights_missing")
        if not self.factors_path.is_file():
            raise ValueError("v8_panel_missing")
        if len(dates) < V8_WINDOW:
            raise ValueError("v8_window_incomplete")
        store = MarketFactors(self.factors_path, sqlite_policy=self.sqlite_policy)
        RequireV8Batches(store, dates[-V8_WINDOW:], now)
        prior = self._previous(dates, now)
        previous = tuple(position.code for position in prior.basket.positions) if prior else ()
        industries = self.eligible_industries(day, as_of=now)
        panel = ReadV8Panel(
            self._history_root,
            factors_path=self.factors_path,
            sqlite_policy=self.sqlite_policy,
            trade_dates=dates[-V8_WINDOW:],
            as_of=now,
            industries=industries,
        )
        eligible = frozenset(code for code, _ in industries)
        basket = RunV8Inference(weights, panel.rows, day, eligible, previous)
        generated = self.now()
        if generated < now:
            raise ValueError("v8_clock_regressed")
        return V8Result(day, panel.observed_at, generated, panel.source_hash, prior.trade_date if prior else None, basket)

    def _closing_quotes(self, result: V6Ranking | V8Result) -> tuple[MarketQuote, ...]:
        try:
            return self._load_closing_quotes(result)
        except _FAILURES:
            # An unavailable attachment must not remove an immutable winner. Retry next tick.
            return ()

    def _v6(self, strategy: Strategy, window: _Window, now: datetime) -> BoardView[V6Ranking]:
        day = window.day
        inputs = self._tomorrow if strategy is Strategy.TOMORROW else self._d25
        try:
            if window.phase == "live":
                target = self._targets.for_profile("v1", strategy)
                result = inputs.rank(target, day, now, self._weights_for(target), self.now)
            else:
                inputs.clear()
                if window.phase == "preopen":
                    return BoardView("preopen", day)
                result = self.closed_v6(strategy, day, save=True)
                self.history.install_v6(result, self._targets.for_profile("v1", strategy))
            if window.phase == "closed":
                quotes = self._closing_quotes(result)
                failure = "board_quotes_unavailable" if len(quotes) < len(result.seats) else None
                return BoardView("closed", day, result, failure, quotes=quotes)
            return BoardView(window.phase, day, result, quotes=inputs.quotes)
        except _FAILURES as error:
            previous = inputs.previous(day)
            if window.phase == "live" and previous is not None:
                return BoardView("stale", day, previous, BoardFailure(error), quotes=inputs.quotes)
            return BoardView(BoardFailure(error), day)

    def refresh_v6(self, calendar: _Calendar) -> None:
        now = self.now()
        try:
            window = self._window(calendar, now)
        except _FAILURES:
            missing: BoardView[V6Ranking] = BoardView("calendar_unavailable")
            self.queries.update_v6(now.date(), missing, missing)
        else:
            tomorrow = self._v6(Strategy.TOMORROW, window, now)
            d25 = self._v6(Strategy.D25, window, now)
            self.queries.update_v6(now.date(), tomorrow, d25)
        # Reading a previously verified target does not require today's calendar.
        before = now.date() + timedelta(days=1)
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            self._load_history(strategy, before)
        if self._v8_wake is None:
            # With no V8 worker, include any existing close for this session as history only.
            self._load_history(None, before)

    def _intraday(self, window: _Window, now: datetime) -> BoardView[V8Result]:
        day = window.day
        weights = self.root / "v8" / "m2alpha-m2m.pt"
        if not weights.is_file():
            raise ValueError("v8_weights_missing")
        if len(window.dates) < V8_WINDOW:
            raise ValueError("v8_window_incomplete")
        dates = window.dates[-V8_WINDOW:-1]
        observation = self._tomorrow.v1()
        if observation is None or observation.event.trade_date != day:
            raise ValueError("v8_waiting_v1")
        event = observation.event
        if not 0 <= (now - event.observed_at).total_seconds() < self._timeout:
            raise ValueError("v8_round_expired")
        if self._last_version == event.freeze_version and self._last_live is not None and self._last_live.trade_date == day:
            return self._last_live
        if self._research is None:
            raise ValueError("v8_financial_coverage_short")
        industries = LiveV1Industries(observation, self._targets.v1.tomorrow, now)
        eligible = frozenset(code for code, _ in industries)
        if len(eligible) < V8_UNIVERSE_SIZE:
            raise ValueError("v8_universe_incomplete")
        financials = ReadV8Financials(self._research, self._financial_age, eligible, now)
        if len(financials) < V8_UNIVERSE_SIZE:
            raise ValueError("v8_financial_coverage_short")
        quotes = self.queries.snapshot(sorted(eligible), now)
        history = ReadV8LocalHistory(
            self._history_root, trade_dates=dates, as_of=now, codes=eligible,
            sqlite_policy=self.sqlite_policy, cached=self._live_history,
        )
        self._live_history = history
        prior = self._previous(window.dates, now)
        previous = tuple(position.code for position in prior.basket.positions) if prior else ()
        bars = BuildV8LocalBars(
            history.rows, quotes, industries, financials=financials, observed=now,
            sessions=self._sessions, max_age=self._timeout,
        )
        basket = RunV8Inference(weights, bars, day, eligible, previous)
        codes = {item.code for item in basket.positions}
        times = tuple((q.code, q.source_time) for q in quotes if q.code in codes)
        signal_bars = tuple(bar for bar in bars if bar.trade_date == day)
        digest = CanonicalDigest((event.freeze_version, history.source_hash, signal_bars, times))
        generated = self.now()
        if generated < now or generated.date() != day or generated.hour >= 15:
            raise ValueError("v8_intraday_window_closed")
        if (generated - event.observed_at).total_seconds() >= self._timeout:
            raise ValueError("v8_round_expired")
        result = V8Result(day, now, generated, digest, prior.trade_date if prior else None, basket)
        self._last_live = BoardView(
            "live", day, result, quote_times=times, quotes=tuple(q for q in quotes if q.code in codes),
        )
        self._last_version = event.freeze_version
        return self._last_live

    def refresh_v8(self, calendar: _Calendar) -> None:
        if self._v8_wake is None:
            return
        now = self.now()
        try:
            window = self._window(calendar, now)
        except _FAILURES:
            self.queries.update_v8(now.date(), BoardView("calendar_unavailable"))
            return
        view: BoardView[V8Result]
        if window.phase == "preopen" or (self._last_live and self._last_live.trade_date != window.day):
            self._last_live = None
            self._last_version = None
            self._live_history = None
        try:
            if window.phase == "preopen":
                view = BoardView("preopen", window.day)
            elif window.phase == "live":
                view = self._intraday(window, now)
            else:
                result = self.closed_v8(window.dates, save=True)
                self.history.install_v8(result)
                quotes = self._closing_quotes(result)
                failure = "board_quotes_unavailable" if len(quotes) < len(result.basket.positions) else None
                view = BoardView("closed", window.day, result, failure, quotes=quotes)
                self._last_live = None
                self._live_history = None
        except _FAILURES as error:
            failure = BoardFailure(error)
            gaps = error.days if isinstance(error, V8MissingBatches) else ()
            prior = self._last_live
            if window.phase == "live" and prior is not None and prior.trade_date == window.day:
                view = replace(prior, status="stale", failure=failure, missing_days=gaps)
            else:
                view = BoardView(failure, window.day, missing_days=gaps)
        self.queries.update_v8(now.date(), view)
        self._load_history(None, window.day)

    def _v9(self, strategy: Strategy, window: _Window, now: datetime) -> BoardView[V9Ranking]:
        prior = self._v9_live.get(strategy)
        if window.phase != "live" or (prior and prior.trade_date != window.day):
            self._v9_live.pop(strategy, None)
            prior = None
        try:
            if window.phase == "preopen":
                return BoardView("preopen", window.day)
            if window.phase == "closed":
                result = self.closed_v9(strategy, window.dates, save=True)
                self.history.install_v9(result)
                return BoardView("closed", window.day, result)
            inputs = self._tomorrow if strategy is Strategy.TOMORROW else self._d25
            target = self._targets.for_profile("v1", strategy)
            view = self.v9.live(target, window.dates, now, inputs.v1(), self.queries)
            self._v9_live[strategy] = view
            return view
        except _FAILURES as error:
            failure = BoardFailure(error)
            if failure.startswith("v6_"):
                failure = "v9_input_unavailable"
            if prior:
                return replace(prior, status="stale", failure=failure)
            return BoardView(failure, window.day)

    def refresh_v9(self, calendar: _Calendar) -> None:
        now = self.now()
        try:
            window = self._window(calendar, now)
        except _FAILURES:
            missing: BoardView[V9Ranking] = BoardView("calendar_unavailable")
            self.queries.update_v9(now.date(), missing, missing)
        else:
            tomorrow = self._v9(Strategy.TOMORROW, window, now)
            d25 = self._v9(Strategy.D25, window, now)
            self.queries.update_v9(now.date(), tomorrow, d25)
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            self._load_history(strategy, now.date() + timedelta(days=1), v9=True)

    def workers(self, calendar: _Calendar) -> tuple[BoardWorker, ...]:
        v6 = BoardWorker("v6", partial(self.refresh_v6, calendar), self._wake)
        v9 = BoardWorker("v9", partial(self.refresh_v9, calendar), self._v9_wake)
        if self._v8_wake is None:
            return v6, v9
        return v6, v9, BoardWorker("v8", partial(self.refresh_v8, calendar), self._v8_wake)


def _require_closed(day: date, now: datetime) -> None:
    if day > now.date() or (day == now.date() and now.hour < 15):
        raise ValueError("board_session_not_closed")


class _Inputs:
    """Keep at most one local observation per profile, never a backlog of populations."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._v1: FreezeObservation | None = None
        self._v2: FreezeObservation | None = None
        self._v3: FreezeObservation | None = None
        self._v5: FreezeObservation | None = None
        self._result: V6Ranking | None = None
        self.quotes: tuple[MarketQuote, ...] = ()

    def clear(self) -> None:
        with self._lock:
            self._v1 = self._v2 = self._v3 = self._v5 = self._result = None
            self.quotes = ()

    def add(self, profile: ScoringProfileId, observation: FreezeObservation) -> None:
        with self._lock:
            if profile == "v1":
                self._v1 = observation
            elif profile == "v2":
                self._v2 = observation
            elif profile == "v3":
                self._v3 = observation
            elif profile == "v5":
                self._v5 = observation

    def v1(self) -> FreezeObservation | None:
        with self._lock:
            return self._v1

    def previous(self, day: date) -> V6Ranking | None:
        return self._result if self._result and self._result.trade_date == day else None

    def rank(
        self, target: PredictionTarget, day: date, now: datetime, weights: V6Weights, clock: _Clock,
    ) -> V6Ranking:
        with self._lock:
            first, second, third, tcn = self._v1, self._v2, self._v3, self._v5
        if first is None or second is None or third is None or (weights.tcn > 0 and tcn is None):
            raise ValueError("v6_waiting_sources")
        versions = tuple(item.event.freeze_version for item in (first, second, third, tcn) if item is not None)
        if self._result is not None and self._result.trade_date == day and self._result.source_versions == versions:
            return self._result
        result = RankV6Observations(
            first, second, third, target=target, trade_date=day, as_of=now, weights=weights, v5=tcn,
        )
        generated = clock()
        if generated < now or generated.date() != day or generated.hour >= 15:
            raise ValueError("v6_intraday_window_closed")
        self._result = replace(result, generated_at=generated)
        self.quotes = LiveV6Quotes(first, self._result)
        return self._result


class BoardWorker:
    """Owned and joined by the same supervisor as the read-only history services."""

    def __init__(self, name: str, refresh: Callable[[], None], wake: threading.Event) -> None:
        self._name = f"research-{name}"
        self._refresh = refresh
        self._wake = wake
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if self._thread is None and not self._stop.is_set():
            self._thread = threading.Thread(target=self._run, name=self._name, daemon=True)
            self._thread.start()
        return self._thread is not None and self._thread.is_alive()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            if self._stop.is_set():
                return
            self._refresh()
            self._wake.wait(30.0)

    def stop(self, *, wait: bool, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        self._stop.set()
        self._wake.set()
        if wait and self._thread is not None:
            self._thread.join(deadline.remaining_seconds() if deadline is not None else 5.0)
        done = self._thread is None or not self._thread.is_alive()
        return ShutdownStep(self._name, done, wait and not done)


__all__ = ["BoardEngine", "BoardFailure", "BoardWorker"]
