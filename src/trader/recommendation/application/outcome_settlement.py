"""Background-only settlement of immutable formal scored freezes."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from trader.recommendation.application.ports.market_data import MarketDataPendingError, MarketDataUnavailableError
from trader.recommendation.application.ports.outcomes import (
    OutcomeEvidenceConflictError,
    OutcomeScanConflictError,
    OutcomeSettlementMarketDataPort,
    OutcomeTargetReaderPort,
    OutcomeWriterPort,
)
from trader.recommendation.application.ports.runtime import SettlementUnavailableError
from trader.recommendation.application.runtime.schedule import ShanghaiNow
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.outcomes.evaluation import CanonicalOutcomeEvaluator, OutcomeEvaluationRequest
from trader.recommendation.domain.outcomes.models import (
    BenchmarkConstituentReturn,
    BenchmarkReturn,
    OutcomeHorizons,
    OutcomeTarget,
)

_BenchmarkStatus = Literal["existing", "recorded", "pending"]


@dataclass(frozen=True)
class SettlementResult:
    target_count: int
    outcome_count: int
    completed_count: int
    retryable_count: int
    benchmark_status: _BenchmarkStatus


class OutcomeSettlementService:
    def __init__(
        self,
        market_data: OutcomeSettlementMarketDataPort,
        targets: OutcomeTargetReaderPort,
        writer: OutcomeWriterPort,
        *,
        session_distance: Callable[[str, str], int | None],
        target_limit: int = 500,
    ) -> None:
        self._market_data = market_data
        self._targets = targets
        self._writer = writer
        self._session_distance = session_distance
        self._target_limit = target_limit
        self._evaluator = CanonicalOutcomeEvaluator()

    def requires_benchmark_input(self, at: datetime) -> bool:
        return self._targets.benchmark_return(ShanghaiNow(at).date().isoformat()) is None

    def settle(self, now: datetime, market_features: Sequence[FeatureSnapshot]) -> SettlementResult:
        local = ShanghaiNow(now)
        current_date = local.date().isoformat()
        benchmark_status: _BenchmarkStatus = "existing"
        if self._targets.benchmark_return(current_date) is None:
            benchmark = self._equal_weight_benchmark(current_date, market_features)
            if benchmark is None:
                benchmark_status = "pending"
            else:
                self._writer.record_benchmark_return(benchmark, observed_at=now)
                benchmark_status = "recorded"
        try:
            targets = tuple(self._targets.pending_outcome_targets(limit=self._target_limit))
        except OutcomeScanConflictError as exc:
            self._settle_targets(now, current_date, benchmark_status, exc.valid_targets)
            raise
        return self._settle_targets(now, current_date, benchmark_status, targets)

    def _settle_targets(
        self, now: datetime, current_date: str, benchmark_status: _BenchmarkStatus, targets: tuple[OutcomeTarget, ...],
    ) -> SettlementResult:
        if not targets:
            return SettlementResult(0, 0, 0, 0, benchmark_status)
        codes = tuple(dict.fromkeys(target.stock_code for target in targets))
        histories = self._market_data.read_outcome_bars(codes, now)
        outcomes = []
        for target in targets:
            elapsed = self._session_distance(target.recommend_date, current_date)
            if elapsed is None:
                continue
            bars = tuple(
                bar
                for bar in histories.get(target.stock_code, ())
                if target.recommend_date <= bar.trade_date <= current_date
            )
            for horizon in target.pending_horizons or OutcomeHorizons(target.strategy):
                if elapsed < horizon:
                    continue
                loaded = tuple(self._targets.benchmark_returns_after(target.recommend_date, limit=horizon))
                benchmarks = self._aligned_benchmarks(target.recommend_date, loaded, horizon)
                expected_dates = tuple(item.trade_date for item in benchmarks)
                outcomes.append(
                    self._evaluator.evaluate(
                        OutcomeEvaluationRequest(
                            target=target,
                            bars=bars,
                            horizon=horizon,
                            benchmark_returns=tuple(item.return_pct for item in benchmarks),
                            expected_trade_dates=expected_dates,
                            settled_at=now,
                        )
                    )
                )
        terminal_outcomes = tuple(item for item in outcomes if not item.is_retryable)
        if terminal_outcomes:
            self._writer.save_recommendation_outcomes(terminal_outcomes)
        return SettlementResult(
            len(targets),
            len(outcomes),
            sum(item.status == "complete" for item in outcomes),
            sum(item.is_retryable for item in outcomes),
            benchmark_status,
        )

    def _equal_weight_benchmark(
        self,
        trade_date: str,
        market_features: Sequence[FeatureSnapshot],
    ) -> BenchmarkReturn | None:
        if any(
            ShanghaiNow(feature.quote.source_time).date().isoformat() != trade_date
            or ShanghaiNow(feature.quote.source_time).hour < 15
            for feature in market_features
        ):
            return None
        constituents = tuple(
            BenchmarkConstituentReturn(feature.quote.code, trade_date, value)
            for feature in market_features
            if (value := feature.quote.pct_change) is not None and math.isfinite(value)
        )
        if len(constituents) != len(market_features):
            return None
        return self._evaluator.equal_weight_benchmark(trade_date, constituents)

    def _aligned_benchmarks(
        self,
        recommend_date: str,
        values: tuple[BenchmarkReturn, ...],
        horizon: int,
    ) -> tuple[BenchmarkReturn, ...]:
        if len(values) < horizon:
            return ()
        selected = values[:horizon]
        if any(
            self._session_distance(recommend_date, item.trade_date) != index for index, item in enumerate(selected, 1)
        ):
            return ()
        return selected


class OutcomeSettlementAdapter:
    """Run outcome settlement only from the scheduler's after-close control lane."""

    def __init__(
        self,
        market_data: OutcomeSettlementMarketDataPort,
        service: OutcomeSettlementService,
    ) -> None:
        self._market_data = market_data
        self._service = service

    def settle(self, at: datetime) -> None:
        try:
            features = self._market_data.fetch_market_features(at, force=True) if self._service.requires_benchmark_input(at) else ()
            result = self._service.settle(at, features)
        except MarketDataPendingError as exc:
            raise SettlementUnavailableError("settlement_inputs_pending") from exc
        except MarketDataUnavailableError as exc:
            raise SettlementUnavailableError("settlement_market_data_unavailable") from exc
        except OutcomeEvidenceConflictError as exc:
            raise SettlementUnavailableError("settlement_evidence_conflict") from exc
        if result.retryable_count:
            raise SettlementUnavailableError("settlement_outcomes_incomplete")
        if result.benchmark_status == "pending":
            raise SettlementUnavailableError("settlement_inputs_pending")


__all__ = [
    "OutcomeSettlementService",
    "SettlementResult",
    "OutcomeSettlementAdapter",
]
