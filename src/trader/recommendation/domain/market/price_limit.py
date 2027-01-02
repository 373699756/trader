"""Exchange upper price at the current session's reference price, in yuan."""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from trader.recommendation.domain.market.models import Board, MarketQuote

_TICK = Decimal("0.01")


def AtUpperLimit(quote: MarketQuote) -> bool:
    if quote.has_price_limit is False or quote.price is None or quote.previous_close is None:
        return False
    rate = quote.exchange_limit_pct
    if rate is None:
        if quote.board == Board.UNSUPPORTED:
            return False
        rate = 10.0 if quote.board == Board.MAIN else 20.0
    if not all(math.isfinite(value) and value > 0 for value in (quote.price, quote.previous_close, rate)):
        return False
    base = Decimal(str(quote.previous_close))
    try:
        ceiling = (base * (1 + Decimal(str(rate)) / 100)).quantize(_TICK, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False
    return Decimal(str(quote.price)) >= max(base + _TICK, ceiling)
