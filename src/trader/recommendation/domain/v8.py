"""Immutable M-2-M daily inputs and target portfolio, never execution orders."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from math import isfinite

V8_WEIGHT_SHA256 = "1588b22a7dbde0fda06f7db17c50d80c5d5250423bfd0cc326bab38e50432cd5"
V8_WINDOW = 68
V8_UNIVERSE_SIZE = 1_000
_POSITION_LIMIT = 5
_INDUSTRY_LIMIT = 3
_RETENTION_RANK = 50


@dataclass(frozen=True, slots=True)
class V8Price:
    """Unadjusted daily prices, volume in lots and amount in thousands of yuan."""

    trade_date: date
    ts_code: str
    open: float
    high: float
    low: float
    close: float
    vol: float
    amount: float
    vwap: float
    turnover_rate: float


@dataclass(frozen=True, slots=True)
class V8Signal(V8Price):
    pct_chg: float
    industry: str
    float_market_cap: float


@dataclass(frozen=True, slots=True)
class V8LocalFinancial:
    code: str
    available_at: datetime
    basic_eps: float
    book_value_per_share: float
    revenue_growth_pct: float


@dataclass(frozen=True, slots=True)
class V8LocalSignal(V8Signal):
    financial: V8LocalFinancial


@dataclass(frozen=True, slots=True)
class V8Bar(V8Signal):
    """Complete end-of-day observation. Order flows in ten thousands of yuan."""

    pre_close: float
    turnover_rate_f: float
    volume_ratio: float
    pe_ttm: float
    pb: float
    ps_ttm: float
    net_mf_amount: float
    buy_sm_amount: float
    buy_lg_amount: float
    buy_elg_amount: float


@dataclass(frozen=True, slots=True)
class V8Position:
    code: str
    industry: str
    rank: int
    score: float
    weight: float
    reason: str
    price: float


@dataclass(frozen=True, slots=True)
class V8Exit:
    code: str
    reason: str


@dataclass(frozen=True, slots=True)
class V8Basket:
    positions: tuple[V8Position, ...]
    exits: tuple[V8Exit, ...]
    universe_size: int


@dataclass(frozen=True, slots=True)
class V8Score:
    bar: V8Signal
    score: float

    @property
    def is_restricted(self) -> bool:
        # Same-day approximation from the upstream benchmark. Never consult tomorrow's bar.
        threshold = 19.95 if self.bar.ts_code.startswith(("300", "688")) else 9.95
        return self.bar.vol <= 0 or abs(self.bar.pct_chg) >= threshold


def SelectV8Basket(
    scores: tuple[V8Score, ...],
    eligible_codes: frozenset[str],
    previous_codes: tuple[str, ...],
) -> V8Basket:
    """Retain restricted incumbents and tradable names within rank 50, then fill by score."""
    if len(previous_codes) > _POSITION_LIMIT or len(set(previous_codes)) != len(previous_codes):
        raise ValueError("v8_invalid_previous")
    if any(len(code) != 6 or not code.isascii() or not code.isdigit() for code in previous_codes):
        raise ValueError("v8_invalid_previous")
    if not scores or any(not isfinite(row.score) for row in scores):
        raise ValueError("v8_invalid_scores")
    if len({row.bar.ts_code for row in scores}) != len(scores):
        raise ValueError("v8_duplicate_score")
    qualified = {row.bar.ts_code: row for row in scores if row.bar.ts_code in eligible_codes}
    ordered = sorted(
        (row for row in qualified.values() if not row.is_restricted),
        key=lambda row: (-row.score, row.bar.ts_code),
    )
    ranks = {row.bar.ts_code: index for index, row in enumerate(ordered, 1)}
    selected: list[tuple[V8Score, str]] = []
    exits: list[V8Exit] = []
    industries: Counter[str] = Counter()
    for code in previous_codes:
        row = qualified.get(code)
        if row is None:
            exits.append(V8Exit(code, "ineligible" if code not in eligible_codes else "outside_universe"))
        elif row.is_restricted:
            selected.append((row, "restricted_hold"))
            industries[row.bar.industry] += 1
    if any(count > _INDUSTRY_LIMIT for count in industries.values()):
        raise ValueError("v8_restricted_industry_conflict")
    for row in ordered:
        code = row.bar.ts_code
        if code not in previous_codes:
            continue
        if ranks[code] > _RETENTION_RANK:
            exits.append(V8Exit(code, "outside_top50"))
        elif industries[row.bar.industry] >= _INDUSTRY_LIMIT:
            exits.append(V8Exit(code, "industry_limit"))
        else:
            selected.append((row, "retained_top50"))
            industries[row.bar.industry] += 1
    for row in ordered:
        if len(selected) == _POSITION_LIMIT:
            break
        if row.bar.ts_code in previous_codes or industries[row.bar.industry] >= _INDUSTRY_LIMIT:
            continue
        selected.append((row, "new_entry"))
        industries[row.bar.industry] += 1
    positions = tuple(
        V8Position(
            code=row.bar.ts_code,
            industry=row.bar.industry,
            rank=0 if row.is_restricted else ranks[row.bar.ts_code],
            score=row.score,
            weight=1.0 / len(selected),
            reason=reason,
            price=row.bar.close,
        )
        for row, reason in selected
    )
    return V8Basket(positions, tuple(exits), len(scores))
