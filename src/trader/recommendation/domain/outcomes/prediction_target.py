"""Configurable closing-price events shared by model fitting and settlement."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import lcm

from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.outcomes.tomorrow_target import (
    TOMORROW_CLOSE_GAIN_TARGET,
    EvaluateTomorrowCloseGain,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId

_TOMORROW_PREFIX = "next_close_gain_at_least_"
_D25_PREFIX = "mean_close_gain_d2_d5_at_least_"
_THRESHOLD = re.compile(r"(0|[1-9][0-9]*)_bps\Z")


@dataclass(frozen=True)
class PredictionTarget:
    strategy: Strategy
    threshold_bps: int

    def __post_init__(self) -> None:
        if self.strategy is not Strategy.TOMORROW and self.strategy is not Strategy.D25:
            raise ValueError("prediction target requires Tomorrow or D25")
        if type(self.threshold_bps) is not int or self.threshold_bps < 0:
            raise ValueError("prediction target requires nonnegative integer basis points")

    @property
    def identity(self) -> str:
        prefix = _TOMORROW_PREFIX if self.strategy is Strategy.TOMORROW else _D25_PREFIX
        return f"{prefix}{self.threshold_bps}_bps"


@dataclass(frozen=True)
class ProfilePredictionTargets:
    tomorrow: PredictionTarget
    d25: PredictionTarget

    def __post_init__(self) -> None:
        if self.tomorrow.strategy is not Strategy.TOMORROW or self.d25.strategy is not Strategy.D25:
            raise ValueError("profile must provide one target for each scored strategy")


@dataclass(frozen=True)
class PredictionTargets:
    v1: ProfilePredictionTargets
    v2: ProfilePredictionTargets
    v3: ProfilePredictionTargets
    v5: ProfilePredictionTargets

    def for_profile(self, profile: ScoringProfileId, strategy: Strategy) -> PredictionTarget:
        targets = (self.v1, self.v2, self.v3, self.v5)[SCORING_PROFILE_IDS.index(profile)]
        if strategy is Strategy.TOMORROW:
            return targets.tomorrow
        if strategy is Strategy.D25:
            return targets.d25
        raise ValueError("Long has no prediction target")

def ParsePredictionTargetIdentity(identity: str | None) -> PredictionTarget | None:
    if identity is None:
        return None
    if identity == TOMORROW_CLOSE_GAIN_TARGET:
        return PredictionTarget(Strategy.TOMORROW, 500)
    for strategy, prefix in ((Strategy.TOMORROW, _TOMORROW_PREFIX), (Strategy.D25, _D25_PREFIX)):
        if identity.startswith(prefix) and (match := _THRESHOLD.fullmatch(identity[len(prefix):])):
            return PredictionTarget(strategy, int(match[1]))
    return None


def EvaluatePredictionTarget(
    target: PredictionTarget,
    signal_close: Decimal | None,
    future_closes: tuple[Decimal | None, ...],
    *,
    confirmed_suspended: bool = False,
    next_raw_reference: Decimal | None = None,
    next_raw_close: Decimal | None = None,
) -> TargetOutcome:
    """Judge an event using already-qualified closes on a common price basis."""
    if target.strategy is Strategy.TOMORROW:
        if len(future_closes) != 1:
            return TargetOutcome.PENDING
        return EvaluateTomorrowCloseGain(
            signal_close,
            future_closes[0],
            confirmed_suspended=confirmed_suspended,
            next_raw_reference=next_raw_reference,
            next_raw_close=next_raw_close,
            threshold_bps=target.threshold_bps,
        )
    ratio = _close_return_ratio(signal_close, future_closes, sessions=4)
    if ratio is None:
        return TargetOutcome.PENDING
    gain, basis = ratio
    return TargetOutcome.HIT if gain * 10_000 >= basis * target.threshold_bps else TargetOutcome.MISS


def EvaluateReturnClass(
    target: PredictionTarget,
    signal_close: Decimal | None,
    future_closes: tuple[Decimal | None, ...],
    *,
    confirmed_suspended: bool = False,
    next_raw_reference: Decimal | None = None,
    next_raw_close: Decimal | None = None,
) -> int | None:
    """Map a comparable return to loss, nonnegative miss or hit without rounding."""
    if target.strategy is Strategy.D25:
        ratio = _close_return_ratio(signal_close, future_closes, sessions=4)
        if ratio is None:
            return None
        gain, basis = ratio
        return 0 if gain < 0 else 1 + int(gain * 10_000 >= basis * target.threshold_bps)
    if confirmed_suspended or len(future_closes) != 1:
        return None
    outcome = EvaluateTomorrowCloseGain(
        signal_close, future_closes[0], next_raw_reference=next_raw_reference,
        next_raw_close=next_raw_close, threshold_bps=target.threshold_bps,
    )
    if outcome is TargetOutcome.PENDING:
        return None
    if outcome is TargetOutcome.HIT:
        return 2
    # A disagreement about the sign also invalidates the class, even if both missed.
    sign = EvaluateTomorrowCloseGain(
        signal_close, future_closes[0], next_raw_reference=next_raw_reference,
        next_raw_close=next_raw_close, threshold_bps=0,
    )
    return None if sign is TargetOutcome.PENDING else int(sign is TargetOutcome.HIT)


def ComparableCloseReturn(
    signal_close: Decimal | None,
    future_closes: tuple[Decimal | None, ...],
    *,
    sessions: int,
) -> Fraction | None:
    ratio = _close_return_ratio(signal_close, future_closes, sessions=sessions)
    return None if ratio is None else Fraction(*ratio)


def _close_return_ratio(
    signal_close: Decimal | None,
    future_closes: tuple[Decimal | None, ...],
    *,
    sessions: int,
) -> tuple[int, int] | None:
    """Keep prices exact without rounding the mean or reducing intermediate fractions."""
    if signal_close is None or not signal_close.is_finite() or signal_close <= 0 or sessions < 1 or len(future_closes) != sessions:
        return None
    total, scale = 0, 1
    for close in future_closes:
        if close is None or not close.is_finite() or close <= 0:
            return None
        units, denominator = close.as_integer_ratio()
        common = lcm(scale, denominator)
        total = total * (common // scale) + units * (common // denominator)
        scale = common
    signal, divisor = signal_close.as_integer_ratio()
    basis = sessions * signal * scale
    return total * divisor - basis, basis
