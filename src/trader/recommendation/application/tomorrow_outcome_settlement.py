"""Background settlement for the absolute next-close target."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from trader.recommendation.application.ports.outcomes import (
    OutcomeCalendarConflictError,
    OutcomeScanConflictError,
    TomorrowOutcomeEvidencePort,
    TomorrowSettlementMarketDataPort,
)
from trader.recommendation.domain.outcomes.models import OutcomeTarget, TomorrowRecommendationOutcome
from trader.recommendation.domain.outcomes.prediction_target import (
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome


@dataclass(frozen=True, slots=True)
class TomorrowSettlementResult:
    targets: int
    settled: int


@dataclass(frozen=True, slots=True)
class TomorrowOutcomeSettlementService:
    market_data: TomorrowSettlementMarketDataPort
    outcomes: TomorrowOutcomeEvidencePort
    target_limit: int = 500

    def settle(self, observed_at: datetime) -> TomorrowSettlementResult:
        try:
            targets = tuple(self.outcomes.pending_tomorrow_targets(limit=self.target_limit))
        except OutcomeScanConflictError as exc:
            self._settle_targets(observed_at, exc.valid_targets)
            raise
        return self._settle_targets(observed_at, targets)

    def _settle_targets(self, observed_at: datetime, targets: tuple[OutcomeTarget, ...]) -> TomorrowSettlementResult:
        if not targets:
            return TomorrowSettlementResult(0, 0)
        evidence = {
            (item.code, item.signal_date.isoformat()): item
            for item in self.market_data.read_tomorrow_close_evidence(targets, observed_at)
        }
        results: list[TomorrowRecommendationOutcome] = []
        calendar_conflict = False
        for target in targets:
            item = evidence.get((target.stock_code, target.recommend_date))
            prediction = ParsePredictionTargetIdentity(target.prediction_target)
            if prediction is None or item is None:
                continue
            if not target.matches_prediction_dates((item.next_date,)):
                calendar_conflict = True
                continue
            if item.signal_raw_close != Decimal(str(target.anchor_raw_price)):
                continue
            label = EvaluatePredictionTarget(
                prediction,
                item.signal_close,
                (item.next_close,),
                confirmed_suspended=item.confirmed_suspended,
                next_raw_reference=item.next_raw_reference,
                next_raw_close=item.next_raw_close,
            )
            if label is not TargetOutcome.PENDING:
                results.append(TomorrowRecommendationOutcome(target, item, label, observed_at))
        if results:
            self.outcomes.save_tomorrow_outcomes(results)
        if calendar_conflict:
            raise OutcomeCalendarConflictError("Tomorrow close differs from the frozen prediction date")
        return TomorrowSettlementResult(len(targets), len(results))
