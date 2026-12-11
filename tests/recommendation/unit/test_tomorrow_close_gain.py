from decimal import Decimal, localcontext

import pytest

from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.outcomes.tomorrow_target import EvaluateTomorrowCloseGain


@pytest.mark.parametrize(
    ("next_close", "result"),
    (
        ("104.99", TargetOutcome.MISS),
        ("104.9999", TargetOutcome.MISS),
        ("105.00", TargetOutcome.HIT),
        ("105.01", TargetOutcome.HIT),
        ("NaN", TargetOutcome.PENDING),
    ),
)
def test_tomorrow_label_uses_exact_prices(next_close: str, result: TargetOutcome) -> None:
    with localcontext() as context:
        context.prec = 3
        assert EvaluateTomorrowCloseGain(Decimal("100"), Decimal(next_close)) is result


def test_confirmation_distinguishes_suspension_and_missing_prices() -> None:
    assert EvaluateTomorrowCloseGain(Decimal("100"), None) is TargetOutcome.PENDING
    assert EvaluateTomorrowCloseGain(Decimal("100"), None, confirmed_suspended=True) is TargetOutcome.MISS
    assert EvaluateTomorrowCloseGain(None, None, confirmed_suspended=True) is TargetOutcome.PENDING


def test_conflicting_source_precision_leaves_the_label_pending() -> None:
    assert EvaluateTomorrowCloseGain(
        Decimal("100"), Decimal("105"), next_raw_reference=Decimal("100"), next_raw_close=Decimal("104.99")
    ) is TargetOutcome.PENDING
