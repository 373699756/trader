"""The price event predicted by Tomorrow and verified at settlement."""

from decimal import Decimal
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome


TOMORROW_CLOSE_GAIN_TARGET = "next_close_gain_at_least_5_percent"


def EvaluateTomorrowCloseGain(
    signal_close: Decimal | None,
    next_close: Decimal | None,
    *,
    confirmed_suspended: bool = False,
    next_raw_reference: Decimal | None = None,
    next_raw_close: Decimal | None = None,
    threshold_bps: int = 500,
) -> TargetOutcome:
    """Classify comparable closes without rounding either price or the return.

    The caller supplies prices on a verified common basis and confirms any
    suspension from the target session. Missing evidence remains pending.
    """
    if signal_close is None or not signal_close.is_finite() or signal_close <= 0:
        return TargetOutcome.PENDING
    if confirmed_suspended:
        return TargetOutcome.MISS
    if next_close is None or not next_close.is_finite() or next_close <= 0:
        return TargetOutcome.PENDING

    hit = _meets_threshold(signal_close, next_close, threshold_bps)
    if next_raw_reference is not None and next_raw_close is not None and (
        not next_raw_reference.is_finite()
        or next_raw_reference <= 0
        or not next_raw_close.is_finite()
        or next_raw_close <= 0
        or _meets_threshold(next_raw_reference, next_raw_close, threshold_bps) != hit
    ):
        return TargetOutcome.PENDING
    return TargetOutcome.HIT if hit else TargetOutcome.MISS


def _meets_threshold(signal_close: Decimal, next_close: Decimal, threshold_bps: int) -> bool:
    signal_numerator, signal_denominator = signal_close.as_integer_ratio()
    next_numerator, next_denominator = next_close.as_integer_ratio()
    return 10_000 * next_numerator * signal_denominator >= (10_000 + threshold_bps) * signal_numerator * next_denominator
