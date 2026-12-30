"""Serve verified V6 and V8 freezes through the same history view as trained profiles."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from decimal import Decimal
from threading import Lock

from trader.infra.serialization.canonical_codec import CanonicalDigest, EncodeCanonicalValue
from trader.recommendation.application.history_quotes import HistoryQuoteMonth, HistoryQuotes
from trader.recommendation.application.pipeline.freeze_publish.freeze_coverage import FreezeCoverage
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import FreezeItemView, FreezeView
from trader.recommendation.application.research_boards import BoardQueries, V8Result
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.outcomes.models import OutcomeHorizons
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
    PredictionTarget,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6Ranking


@dataclass(frozen=True, slots=True)
class _Seat:
    code: str
    name: str
    board: str
    industry: str
    rank: int
    price: float
    change: float | None
    at: datetime
    score: float
    local: float | None
    reason: str
    voters: tuple[ReturnProbabilities, ...] = ()


@dataclass(frozen=True, slots=True)
class _Board:
    target: PredictionTarget
    frozen_at: datetime
    digest: str
    population: int
    seats: tuple[_Seat, ...]
    source: str
    veto_count: int = 0


def _ranking_digest(result: V6Ranking) -> str:
    if result.veto_count is not None:
        return CanonicalDigest(result)
    # Preserve the original history identity when no vote data was collected.
    raw = EncodeCanonicalValue(result)
    if not isinstance(raw, dict) or not isinstance(raw["seats"], list):
        raise ValueError("invalid_v6_ranking")
    del raw["veto_count"]
    for seat in raw["seats"]:
        if not isinstance(seat, dict):
            raise ValueError("invalid_v6_seat")
        del seat["voter_downside"], seat["voter_neutral"]
    return CanonicalDigest(raw)


def _settle(item: FreezeItemView, target: PredictionTarget, prices: tuple[HistoryPriceAnchor, ...]) -> FreezeItemView:
    path = item.performance
    if path is None or path.retained_through is not None or path.status not in ("complete", "incomplete"):
        return item
    if not path.closes:
        return item
    paired = {point.trade_date: point for point in prices}
    base = paired.get(path.closes[0].trade_date)
    if base is None or base.raw_close != item.anchor_price:
        return item
    if item.anchor_daily_return_pct is None:
        prior = next((point for point in prices if point.trade_date < base.trade_date), None)
        if prior is not None:
            item = replace(item, anchor_daily_return_pct=(base.qfq_close / prior.qfq_close - 1) * 100)
    indices = OutcomeHorizons(target.strategy)
    if len(path.closes) <= indices[-1]:
        return item
    days = tuple(path.closes[index] for index in indices)
    if any(point.trade_date not in paired or point.price != paired[point.trade_date].raw_close for point in days):
        return item
    anchor = Decimal(str(base.qfq_close))
    future = tuple(Decimal(str(paired[point.trade_date].qfq_close)) for point in days)
    label = EvaluatePredictionTarget(target, anchor, future)
    gain = ComparableCloseReturn(anchor, future, sessions=len(indices))
    if label is TargetOutcome.PENDING or gain is None:
        return item
    if target.strategy is Strategy.TOMORROW:
        return replace(item, tomorrow_outcome=label, actual_return_pct=float(gain * 100))
    gains = tuple(float((value / anchor - 1) * 100) for value in future)
    return replace(item, d25_outcome=label, actual_return_pct=float(gain * 100),
                   d25_returns_pct=(gains[0], gains[1], gains[2], gains[3]))


class BoardHistory:
    """Only background workers install verified winners. GET never scans storage."""

    def __init__(self, now: Callable[[], datetime], queries: BoardQueries) -> None:
        self._now, self._queries = now, queries
        self._lock = Lock()
        self._boards: dict[tuple[str, Strategy, date], _Board] = {}

    def install_v6(self, result: V6Ranking, target: PredictionTarget) -> None:
        seats = tuple(_Seat(
            row.code, "", row.board, row.industry, row.rank, row.price, None, row.quote_source_time,
            row.score, row.local_score, row.execution_gate or "v6_fusion", row.voters,
        ) for row in result.seats)
        board = _Board(
            target, result.observed_at, _ranking_digest(result), result.common_count,
            seats, "fusion", result.veto_count or 0,
        )
        with self._lock:
            self._boards.setdefault(("v6", result.strategy, result.trade_date), board)

    def install_v8(self, result: V8Result) -> None:
        close = result.close
        if close is None:
            raise ValueError("v8_close_capture_missing")
        seats = tuple(_Seat(
            row.code, anchor.name, anchor.board, row.industry, rank, row.price, anchor.pct_change,
            anchor.source_time, row.score, None, row.reason,
        ) for rank, (row, anchor) in enumerate(zip(result.basket.positions, close.anchors, strict=True), 1))
        digest = CanonicalDigest(result)
        targets = tuple(ParsePredictionTargetIdentity(key) for key in (close.tomorrow_target, close.d25_target))
        with self._lock:
            for target in targets:
                if target is None:
                    raise ValueError("invalid_v8_targets")
                board = _Board(target, result.generated_at, digest, result.basket.universe_size, seats, "local_estimate")
                self._boards.setdefault(("v8", target.strategy, result.trade_date), board)

    def dates(
        self, profile: str, strategy: Strategy, month: tuple[int, int] | None = None,
    ) -> tuple[date, ...]:
        now = self._now()
        with self._lock:
            return tuple(sorted((
                day for (lane, scope, day), board in self._boards.items()
                if lane == profile and strategy is scope and board.frozen_at <= now
                and (month is None or (day.year, day.month) == month)
            ), reverse=True))

    def seats(self, month: HistoryQuoteMonth) -> tuple[tuple[date, str], ...]:
        now = self._now()
        with self._lock:
            return tuple({
                (day, seat.code) for (_, _, day), board in self._boards.items()
                if day.year == month.year and day.month == month.month and board.frozen_at <= now
                for seat in board.seats
            })

    def history(
        self, profile: str, strategy: Strategy, day: date, owner: HistoryQuotes | None,
    ) -> FreezeView | None:
        now = self._now()
        with self._lock:
            board = self._boards.get((profile, strategy, day))
        if board is None or board.frozen_at > now:
            return None
        codes = {row.code for row in board.seats}
        names = {issuer.code: issuer.name for issuer in self._queries.issuers(codes, now)}
        quotes = owner.cached_quotes(sorted(codes)) if owner else {}
        items = []
        reasons: set[str] = set()
        dates: tuple[date, ...] = ()
        if owner:
            try:
                dates = owner.prediction_dates(strategy, day)
            except (OSError, RuntimeError, ValueError):
                reasons.add("history_prices_unavailable")
        for seat in board.seats:
            q = quotes.get(seat.code)
            if q and (q.source_time < seat.at or q.source_time > now or q.received_time > now):
                q = None
            change = seat.change
            if change is None and q and q.price == seat.price and q.source_time.date() == day and q.source_time.hour >= 15:
                change = q.pct_change
            item = FreezeItemView(
                code=seat.code, name=seat.name or names.get(seat.code) or (q.name if q else ""),
                industry=seat.industry, board=seat.board, group=None, selected=True, rank=seat.rank,
                selection_rank=seat.rank, action="observe", action_reason=seat.reason, score_status="scored",
                candidate_score=None, local_score=seat.local, deepseek_score=None, deepseek_risk_penalty=None,
                final_score=seat.score, risk_codes=(), anchor_price=seat.price, anchor_source=board.source,
                voters=seat.voters,
                anchor_time=seat.at, anchor_daily_return_pct=change,
                price=q.price if q else None, pct_change=q.pct_change if q else None, amount=q.amount if q else None,
                turnover_rate=q.turnover_rate if q else None, market_cap=q.market_cap if q else None,
                quote_source=q.source if q else None, quote_time=q.source_time if q else None,
                quote_status=owner.quote_status(q, now) if q and owner else "missing",
                anchor_to_now_pct=(q.price / seat.price - 1) * 100 if q and q.price else None,
            )
            if owner:
                try:
                    path, prices = owner.price_evidence(day, seat.code, seat.price, now, q)
                    item = _settle(replace(item, performance=path), board.target, prices)
                except (OSError, RuntimeError, ValueError):
                    reasons.add("history_prices_unavailable")
            items.append(item)
        kind = "scheduled" if board.frozen_at.date() == day and board.frozen_at.time() == time(15) else "close_fallback"
        version = f"freeze:{strategy.value}:{day}:{profile}:{board.digest}:formal"
        return FreezeView(
            status="ready", strategy=strategy, trade_date=day, view="history", score_status="scored",
            freeze_version=version, content_hash=board.digest, observed_at=board.frozen_at, data_age_seconds=None,
            stage="local", frozen=True, frozen_at=board.frozen_at, freeze_kind=kind,
            input_versions=(("prediction_target", board.target.identity), ("factor_source", board.source)),
            coverage=FreezeCoverage(board.population, board.population, board.veto_count, len(items), 0, len(items)),
            filter_reason_counts=(("v6_downside_vote", board.veto_count),) if board.veto_count else (),
            degraded_reasons=(), items=tuple(items), board_prediction_dates=dates,
            read_reasons=tuple(sorted(reasons)), etag=CanonicalDigest((version, dates, items, sorted(reasons))),
        )
