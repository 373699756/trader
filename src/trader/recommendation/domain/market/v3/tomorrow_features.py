"""Tomorrow V3 price and volume signals shared by training and live quotes."""

from __future__ import annotations

import math

V3_PRIOR_SESSIONS = 20
V3_SIGNAL_NAMES = ("return_1d", "return_5d", "volume_to_5d_average", "volatility_20d")
V3_SIGNAL_KEYS = tuple(f"tomorrow_v3_{name}" for name in V3_SIGNAL_NAMES)


def BuildV3Signals(
    closes: tuple[float | None, ...],
    volumes: tuple[float | None, ...],
    price: float | None,
    volume: float | None,
) -> tuple[float | None, ...]:
    """Use chronological prior sessions, including gaps, and a price on the same basis as closes."""
    one = five = relative_volume = volatility = None
    if price is not None and price > 0 and math.isfinite(price):
        if closes and (prior := closes[-1]) is not None and prior > 0:
            one = price / prior - 1
        if len(closes) >= 5 and (anchor := closes[-5]) is not None and anchor > 0:
            five = price / anchor - 1
        if len(closes) >= V3_PRIOR_SESSIONS:
            previous = price
            changes = []
            for close in reversed(closes[-V3_PRIOR_SESSIONS:]):
                if close is None or not math.isfinite(close) or close <= 0:
                    break
                changes.append(previous / close - 1)
                previous = close
            else:
                mean = math.fsum(changes) / V3_PRIOR_SESSIONS
                volatility = math.sqrt(math.fsum((x - mean) ** 2 for x in changes) / V3_PRIOR_SESSIONS)
    if volume is not None and math.isfinite(volume) and volume >= 0 and len(volumes) >= 5:
        prior_volumes = tuple(v for v in volumes[-5:] if v is not None and math.isfinite(v) and v >= 0)
        if len(prior_volumes) == 5 and (total := math.fsum(prior_volumes)) > 0:
            relative_volume = volume / (total / 5)
    return one, five, relative_volume, volatility
