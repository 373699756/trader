"""Run independent candidate boards without publishing to any trained profile."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from pathlib import Path

from trader.download.infra.market_factors import MarketFactors
from trader.download.infra.v8_panel import RequireV8Batches, V8MissingBatches
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings import RuntimeSettings
from trader.infra.settings.parser import ConfigurationError
from trader.infra.shutdown import ShutdownDeadline, ShutdownStep
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.application.research_boards import BoardQueries, BoardView, V8Result
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.v6_ranking import V6Ranking, V6Weights
from trader.recommendation.domain.v8 import V8_UNIVERSE_SIZE, V8_WINDOW
from trader.recommendation.domain.v8_intraday import EstimateV8Intraday
from trader.recommendation.infra.board_records import BoardRecords
from trader.recommendation.infra.market_data.published_company_research import PublishedCompanyResearch
from trader.recommendation.infra.policy_settings import BuildCadencePolicy
from trader.recommendation.infra.v6_settings import LoadV6Settings, V6Settings
from trader.recommendation.infra.v6_sources import LiveV1Industries, RankV6Observations, V6SourceReader
from trader.recommendation.infra.v8_inference import RunV8Inference
from trader.recommendation.infra.v8_local import ReadV8Financials, ReadV8LocalHistory, V8LocalHistory
from trader.recommendation.infra.v8_panel import ReadV8Panel

_Clock = Callable[[], datetime]
_Calendar = Callable[[], tuple[date, ...]]
_Observer = Callable[[FreezeObservation], None]
_FAILURES = (OSError, ValueError, RuntimeError, sqlite3.Error, ArithmeticError)


def BoardFailure(error: Exception) -> str:
    code = str(error).partition(":")[0]
    return code if re.fullmatch("(?:v[68]|board)_[a-z0-9_]{1,64}", code) else "board_input_unavailable"


@dataclass(frozen=True)
class _Window:
    dates: tuple[date, ...]
    day: date
    phase: str


class BoardEngine:
    """CLI and background runs use the same cutoff, source checks and record paths."""

    def __init__(
        self, settings: RuntimeSettings, targets: PredictionTargets, policy: SQLiteIoPolicy,
        now: _Clock, *, root: Path | None = None,
    ) -> None:
        self.root = root or settings.data_paths.root / "research" / "candidates"
        self._history_root = settings.data_paths.history
        self.factors_path = (root if root is not None else self._history_root) / "daily_factors.sqlite3"
        self.sqlite_policy = policy
        self.now = now
        self._open = settings.pipeline.market_sessions.morning_open
        self._targets = targets
        self._weights: V6Settings | None
        try:
            self._weights = LoadV6Settings(settings.config_path.parent)
        except ConfigurationError:
            # Invalid research weights block new V6 rankings only.
            self._weights = None
        self._sources = V6SourceReader(settings.data_paths, sqlite_policy=policy)
        self._records = BoardRecords(self.root)
        self.queries = BoardQueries(now, self._open, settings.pipeline.round_timeout_seconds)
        self._tomorrow = _Inputs()
        self._d25 = _Inputs()
        self._wake = threading.Event()
        self._sessions = BuildCadencePolicy(settings.pipeline).sessions
        self._timeout = settings.pipeline.round_timeout_seconds
        self._v8_wake = threading.Event()
        self._live_history: V8LocalHistory | None = None
        self._research: tuple[PublishedCompanyResearch, int] | None = None
        self._last_live: BoardView[V8Result] | None = None
        self._last_version: str | None = None

    def bind_research(self, research: PublishedCompanyResearch, maximum_age_days: int) -> None:
        self._research = (research, maximum_age_days)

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
            if inputs is self._tomorrow and profile == "v1":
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
            if saved.observed_at > now:
                raise ValueError("v6_record_not_visible")
            return saved
        result = self._sources.rank(target, day, as_of=now, weights=self._weights_for(target))
        return self._records.publish_v6(target, result) if save else result

    def eligible_industries(self, day: date, *, as_of: datetime | None = None) -> tuple[tuple[str, str], ...]:
        now = as_of if as_of is not None else self.now()
        _require_closed(day, now)
        return self._sources.eligible_industries(self._targets.v1.tomorrow, day, as_of=now)

    def _previous(self, dates: tuple[date, ...], now: datetime) -> V8Result | None:
        prior = self._records.previous_v8(dates[-1])
        if prior is not None and (prior.trade_date != dates[-2] or prior.generated_at > now):
            raise ValueError("v8_previous_session_missing")
        return prior

    def closed_v8(self, dates: tuple[date, ...], *, save: bool, weights: Path | None = None) -> V8Result:
        now = self.now()
        if not dates:
            raise ValueError("v8_calendar_missing")
        day = dates[-1]
        _require_closed(day, now)
        saved = self._records.read_v8(day)
        if saved is not None:
            if saved.generated_at > now:
                raise ValueError("v8_record_not_visible")
            return saved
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
        result = V8Result(day, panel.observed_at, generated, panel.source_hash, prior.trade_date if prior else None, basket)
        return self._records.publish_v8(result) if save else result

    def _v6(self, strategy: Strategy, window: _Window, now: datetime) -> BoardView[V6Ranking]:
        day = window.day
        inputs = self._tomorrow if strategy is Strategy.TOMORROW else self._d25
        try:
            if window.phase == "live":
                target = self._targets.for_profile("v1", strategy)
                result = inputs.rank(target, day, now, self._weights_for(target))
            else:
                inputs.clear()
                if window.phase == "preopen":
                    return BoardView("preopen", day)
                result = self.closed_v6(strategy, day, save=True)
            return BoardView(window.phase, day, result)
        except _FAILURES as error:
            previous = inputs.previous(day)
            if window.phase == "live" and previous is not None:
                return BoardView("stale", day, previous, BoardFailure(error))
            return BoardView(BoardFailure(error), day)

    def refresh_v6(self, calendar: _Calendar) -> None:
        now = self.now()
        try:
            window = self._window(calendar, now)
        except _FAILURES:
            missing: BoardView[V6Ranking] = BoardView("calendar_unavailable")
            self.queries.update_v6(now.date(), missing, missing)
            return
        tomorrow = self._v6(Strategy.TOMORROW, window, now)
        d25 = self._v6(Strategy.D25, window, now)
        self.queries.update_v6(now.date(), tomorrow, d25)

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
        financials = ReadV8Financials(*self._research, eligible, now)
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
        bars = EstimateV8Intraday(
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
        self._last_live = BoardView("live", day, result, quote_times=times)
        self._last_version = event.freeze_version
        return self._last_live

    def refresh_v8(self, calendar: _Calendar) -> None:
        now = self.now()
        try:
            window = self._window(calendar, now)
        except _FAILURES:
            self.queries.update_v8(now.date(), BoardView("calendar_unavailable"))
            return
        view: BoardView[V8Result]
        if window.phase != "live":
            self._last_live = None
            self._last_version = None
            self._live_history = None
        try:
            if window.phase == "preopen":
                view = BoardView("preopen", window.day)
            elif window.phase == "live":
                view = self._intraday(window, now)
            else:
                view = BoardView("closed", window.day, self.closed_v8(window.dates, save=True))
        except _FAILURES as error:
            failure = BoardFailure(error)
            gaps = error.days if isinstance(error, V8MissingBatches) else ()
            prior = self._last_live
            if prior is not None and prior.trade_date == window.day:
                view = BoardView("stale", window.day, prior.result, failure, gaps, prior.quote_times)
            else:
                view = BoardView(failure, window.day, missing_days=gaps)
        self.queries.update_v8(now.date(), view)

    def workers(self, calendar: _Calendar) -> tuple[BoardWorker, BoardWorker]:
        return (
            BoardWorker("v6", partial(self.refresh_v6, calendar), self._wake),
            BoardWorker("v8", partial(self.refresh_v8, calendar), self._v8_wake),
        )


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

    def clear(self) -> None:
        with self._lock:
            self._v1 = self._v2 = self._v3 = self._v5 = self._result = None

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

    def rank(self, target: PredictionTarget, day: date, now: datetime, weights: V6Weights) -> V6Ranking:
        with self._lock:
            first, second, third, tcn = self._v1, self._v2, self._v3, self._v5
        if first is None or second is None or third is None or (weights.tcn > 0 and tcn is None):
            raise ValueError("v6_waiting_sources")
        versions = tuple(item.event.freeze_version for item in (first, second, third, tcn) if item is not None)
        if self._result is not None and self._result.trade_date == day and self._result.source_versions == versions:
            return self._result
        self._result = RankV6Observations(
            first, second, third, target=target, trade_date=day, as_of=now, weights=weights, v5=tcn,
        )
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
