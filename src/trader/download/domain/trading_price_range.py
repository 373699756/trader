"""Price admission for trading sessions in daily and training projections."""

import math


def ValidateTradingPriceRange(
    opening: float | None, high: float | None, low: float | None, close: float | None,
) -> None:
    """Trading bars must enclose both open and close, including one-price sessions."""
    if (opening is None or high is None or low is None or close is None
        or not (0 < low <= opening <= high and low <= close <= high and math.isfinite(high))):
        raise ValueError("trading daily OHLC prices are inconsistent")
