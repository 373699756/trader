"""Settle D25 close-return events from frozen targets and published evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trader.recommendation.application.ports.outcomes import (
    D25OutcomeEvidencePort,
    D25SettlementMarketDataPort,
    OutcomeCalendarConflictError,
    OutcomeScanConflictError,
)
from trader.recommendation.domain.outcomes.models import D25RecommendationOutcome, OutcomeTarget
from trader.recommendation.domain.outcomes.prediction_target import (
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy


@dataclass(frozen=True, slots=True)
class D25SettlementResult:
    targets: int
    settled: int


@dataclass(frozen=True, slots=True)
class D25OutcomeSettlementService:
    market_data: D25SettlementMarketDataPort
    outcomes: D25OutcomeEvidencePort
    target_limit: int = 500

    def settle(self, observed_at: datetime) -> D25SettlementResult:
        try:
            targets = tuple(self.outcomes.pending_d25_targets(limit=self.target_limit))
        except OutcomeScanConflictError as exc:
            self._settle_targets(observed_at, exc.valid_targets)
            raise
        return self._settle_targets(observed_at, targets)

    def _settle_targets(self, observed_at: datetime, targets: tuple[OutcomeTarget, ...]) -> D25SettlementResult:
        if not targets:
            return D25SettlementResult(0, 0)
        evidence = {
            (item.code, item.signal_date.isoformat()): item
            for item in self.market_data.read_d25_close_evidence(targets, observed_at)
        }
        results: list[D25RecommendationOutcome] = []
        calendar_conflict = False
        for target in targets:
            contract = ParsePredictionTargetIdentity(target.prediction_target)
            item = evidence.get((target.stock_code, target.recommend_date))
            if contract is None or contract.strategy is not Strategy.D25 or item is None:
                continue
            if not target.matches_prediction_dates(item.dates):
                calendar_conflict = True
                continue
            if item.signal_raw_close != Decimal(str(target.anchor_raw_price)):
                continue
            label = EvaluatePredictionTarget(contract, item.signal_close, item.closes)
            if label is not TargetOutcome.PENDING:
                results.append(D25RecommendationOutcome(target, item, label, observed_at))
        if results:
            self.outcomes.save_d25_outcomes(results)
        if calendar_conflict:
            raise OutcomeCalendarConflictError("D25 closes differ from the frozen prediction dates")
        return D25SettlementResult(len(targets), len(results))
