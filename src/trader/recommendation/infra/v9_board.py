"""Bind the local return models to a verified eligibility and quotation cut."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import FreezeObservation
from trader.recommendation.application.research_boards import BoardQueries, BoardView
from trader.recommendation.domain.market.models import Board, MarketQuote
from trader.recommendation.domain.market.quote_freshness import QuoteFreshnessAgeSeconds
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import ScoredDisposition, Strategy
from trader.recommendation.domain.v9 import RankV9Candidates, V9Candidate, V9Ranking
from trader.recommendation.infra.v6_sources import LiveV1Population, V6SourceReader
from trader.training.application.research_audit import ResearchPopulationAudit

if TYPE_CHECKING:
    from trader.training.infra.v9 import V9Model, V9Receipt
    from trader.training.infra.v9_history import V9History


def _fit_dates(strategy: Strategy) -> int:
    if strategy is Strategy.TOMORROW:
        return 250
    if strategy is Strategy.D25:
        return 500
    raise ValueError("v9_invalid_strategy")


def _eligible(rows: tuple[ResearchPopulationAudit, ...]) -> tuple[ResearchPopulationAudit, ...]:
    return tuple(row for row in rows if (
        row.disposition in (ScoredDisposition.PASS.value, ScoredDisposition.OBSERVE_ONLY.value)
        and not row.is_st and not row.has_delisting_name and row.decision is not None
        and row.board in (Board.MAIN.value, Board.CHINEXT.value, Board.STAR.value)
    ))


def _match(
    rows: tuple[ResearchPopulationAudit, ...], quotes: tuple[MarketQuote, ...], observed: datetime, timeout: float,
) -> tuple[MarketQuote, ...]:
    sources = {row.code: row for row in rows}
    matched: dict[str, MarketQuote] = {}
    for quote in quotes:
        row = sources.get(quote.code)
        if row is None or row.decision is None:
            continue
        if (
            quote.source_time == row.quote_source_time and row.decision.received_at == quote.received_time
            and quote.price == row.decision.price and quote.amount == row.decision.amount
            and quote.data_version == row.data_version and quote.source == row.quote_source
            and quote.name.strip() and quote.source_time <= quote.received_time <= observed
            and row.feature_observed_at <= observed
            and QuoteFreshnessAgeSeconds(quote.source_time, observed) < timeout
        ):
            matched[quote.code] = quote
    if not matched:
        raise ValueError("v9_input_unavailable")
    return tuple(matched.values())


class V9Board:
    """One worker owns the history cache. Each strategy uses a separately trained artifact."""

    def __init__(
        self, root: Path, history: Path, policy: SQLiteIoPolicy, now: Callable[[], datetime], timeout: float,
    ) -> None:
        self._models = root / "v9" / "models"
        self._root, self._policy, self._now, self._timeout = history, policy, now, timeout
        self._history: V9History | None = None
        self._cache: dict[Strategy, tuple[tuple[int, int, int], V9Model]] = {}

    def train(self, strategy: Strategy, check: Callable[[], None]) -> V9Receipt:
        from trader.training.infra.v9 import TrainV9

        return TrainV9(
            self._root, self._models, strategy, sqlite_policy=self._policy,
            now=self._now, check=check, fit_dates=_fit_dates(strategy),
        )

    def _model(self, strategy: Strategy) -> V9Model:
        try:
            info = (self._models / strategy.value / "model.json").stat()
            key = (info.st_ino, info.st_mtime_ns, info.st_size)
            cached = self._cache.get(strategy)
            if cached is not None and cached[0] == key:
                return cached[1]
            from trader.training.infra.v9 import LoadV9

            model = LoadV9(self._models, strategy, fit_dates=_fit_dates(strategy))
        except FileNotFoundError as exc:
            raise ValueError("v9_model_missing") from exc
        except (OSError, ValueError) as exc:
            raise ValueError("v9_model_invalid") from exc
        self._cache[strategy] = (key, model)
        return model

    def live(
        self, target: PredictionTarget, dates: tuple[date, ...], now: datetime,
        observation: FreezeObservation | None, queries: BoardQueries,
    ) -> BoardView[V9Ranking]:
        model = self._model(target.strategy)
        if observation is None or observation.event.trade_date != now.date():
            raise ValueError("v9_waiting_v1")
        observed = observation.event.observed_at
        if not 0 <= (now - observed).total_seconds() < self._timeout:
            raise ValueError("v9_round_expired")
        population = LiveV1Population(observation, target, now)
        rows = _eligible(population)
        quotes = queries.snapshot(tuple(row.code for row in rows), observed)
        matched = _match(rows, quotes, observed, self._timeout)
        result = self._rank(
            target, dates, model, observed, rows, matched, len(population), observation.event.freeze_version,
        )
        if (
            result.generated_at.date() != now.date() or result.generated_at.hour >= 15
            or (result.generated_at - observed).total_seconds() >= self._timeout
        ):
            raise ValueError("v9_round_expired")
        codes = {seat.code for seat in result.seats}
        return BoardView("live", now.date(), result, quotes=tuple(q for q in matched if q.code in codes))

    def close(
        self, target: PredictionTarget, dates: tuple[date, ...], now: datetime, sources: V6SourceReader,
    ) -> V9Ranking:
        model = self._model(target.strategy)
        population, quotes, digest, observed = sources.v9_close(target, dates[-1], now)
        if observed.date() != dates[-1] or observed.hour < 15 or observed > now:
            raise ValueError("v9_close_capture_mismatch")
        rows = _eligible(population)
        matched = _match(rows, quotes, observed, self._timeout)
        return self._rank(target, dates, model, observed, rows, matched, len(population), digest)

    def _rank(
        self, target: PredictionTarget, dates: tuple[date, ...], model: V9Model, observed: datetime,
        rows: tuple[ResearchPopulationAudit, ...], quotes: tuple[MarketQuote, ...], population: int, source: str,
    ) -> V9Ranking:
        from trader.training.domain.v9 import V9_LOOKBACK
        from trader.training.infra.v9_history import ReadV9History

        day = dates[-1]
        if (
            model.strategy is not target.strategy or model.source_cutoff >= day
            or model.trained_at > min(observed, datetime.combine(day, time(15), tzinfo=observed.tzinfo))
        ):
            raise ValueError("v9_model_not_visible")
        history = ReadV9History(
            self._root, trade_dates=dates[-V9_LOOKBACK - 1:-1], codes=frozenset(q.code for q in quotes),
            as_of=observed, sqlite_policy=self._policy, cached=self._history,
        )
        self._history = history
        predictions = model.predict(history, quotes)
        eligibility = {row.code: row for row in rows}
        market = {quote.code: quote for quote in quotes}
        candidates = []
        for prediction in predictions:
            quote = market.get(prediction.code)
            row = eligibility.get(prediction.code)
            if quote is None or row is None or row.decision is None or quote.price is None or quote.amount is None:
                raise ValueError("v9_invalid_predictions")
            candidates.append(V9Candidate(
                row.code, quote.name, row.board, row.industry, quote.price, quote.amount, quote.source_time,
                row.disposition, row.decision.execution_gate, prediction.expected_excess, prediction.rank_score,
                prediction.severe_loss_probability,
            ))
        seats = RankV9Candidates(tuple(candidates))
        digest = CanonicalDigest((source, history.source_hash, model.model_hash, predictions))
        generated = self._now()
        if generated < observed:
            raise ValueError("v9_clock_regressed")
        return V9Ranking(
            target.strategy, day, target.identity, observed, generated, model.trained_at, model.source_cutoff,
            model.model_hash, digest, population, len(candidates), seats,
        )
