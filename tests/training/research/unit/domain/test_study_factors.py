"""Daily factor semantics, observation boundaries and coverage of the published factor index."""

import json
import math
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from trader.download.domain.history_revision import HistoryTrainingPoint
from trader.recommendation.domain.market.models import Board
from trader.training.domain.evaluation.study_factors import (
    STUDY_FACTOR_NAMES,
    STUDY_FACTORS,
    AuditProductionFactors,
    ComputeStudyFactors,
)
from trader.training.domain.evaluation.study_inputs import StudySecurity

_DAY = date(2026, 8, 5)


def _row(code: str, industry: str | None = "A", price: float = 11.06) -> StudySecurity:
    def point(lag: int) -> HistoryTrainingPoint:
        close = 10.05 if lag else price
        return HistoryTrainingPoint(
            trade_date=_DAY - timedelta(days=lag),
            qfq_close_price=close,
            qfq_amount=1_000_000 + lag * 100,
            qfq_open=close - 0.05,
            qfq_high=close + 0.1,
            qfq_low=close - 0.3,
            raw_volume=100.0 + lag,
            raw_open=close - 0.05,
            raw_high=close + 0.1,
            raw_low=close - 0.3,
            raw_close_price=close,
            raw_preclose=10.05,
        )

    return StudySecurity(
        code,
        Board.MAIN,
        tuple(point(lag) for lag in reversed(range(121))),
        industry,
        True,
        1.0,
        2.0,
        limit_pct=10.0,
        limit_history_pct=(10.0,) * 121,
        turnover_pct=1.0,
        turnover_history_pct=(2.0,) * 120 + (1.0,),
        company=(("basic_eps", 0.85), ("major_shareholder_reduction", 2.0), ("risk_count", 3.0)),
    )


def test_index_matches_actual_production_registration_and_all_candidates_are_executable() -> None:
    config = Path(__file__).resolve().parents[5] / "config" / "features.json"
    registered = json.loads(config.read_text(encoding="utf-8"))["factor_index"]
    audit = {item.name: item.disposition for item in AuditProductionFactors()}
    assert len(audit) == len(registered) == 80
    assert audit.keys() == registered.keys()
    assert audit["return_5d"] == "daily_formula"
    assert audit["tail_return_30m"] == "requires_minute_evidence"
    assert len(STUDY_FACTOR_NAMES) == len(set(STUDY_FACTOR_NAMES)) == 160
    assert Counter(item.family for item in STUDY_FACTORS) == {
        "momentum": 16, "trend": 14, "volume": 14, "price_volume": 12, "volatility": 12, "candle": 10,
        "strength": 14, "industry": 14, "market": 12, "liquidity": 8, "financial": 10, "event": 8,
        "relative": 10, "gap": 6,
    }
    rows = (_row("600001"), _row("600002", price=9.5), _row("600003", None, 10.1))
    changed_labels = tuple(replace(row, tomorrow_return_pct=87.0, d25_return_pct=-12.0) for row in rows)
    for offset in range(0, len(STUDY_FACTOR_NAMES), 4):
        names = STUDY_FACTOR_NAMES[offset:offset + 4]
        computed = ComputeStudyFactors(rows, names)
        assert computed == ComputeStudyFactors(changed_labels, names)
        assert len(computed) == len(rows)
        assert all(len(result) == 4 and all(x is None or math.isfinite(x) for x in result) for result in computed)


def test_signal_bar_excluded_from_prior_windows_and_limit_requires_exact_calendar_evidence() -> None:
    row = _row("600001")
    assert ComputeStudyFactors((row,), ("return_5d", "volume_to_5d_average", "prior_high_20d", "close_location"))[
        0
    ] == pytest.approx(((11.06 / 10.05 - 1) * 100, 100 / 103, 10.15, 75))
    names = ("limit_up_count_5d", "first_limit_up_20d", "limit_distance_pct", "turnover_change_5d")
    assert ComputeStudyFactors((row,), names) == ((1.0, 1.0, 0.0, -1.0),)
    unknown = replace(row, limit_history_pct=(), turnover_history_pct=())
    assert ComputeStudyFactors((unknown,), names) == ((None, None, 0.0, None),)
    unknown = replace(unknown, limit_pct=None)
    assert ComputeStudyFactors((unknown,), names) == ((None, None, None, None),)
    mixed = (row, replace(unknown, code="600002"))
    assert ComputeStudyFactors(mixed, ("industry_limit_up_count", "market_limit_up_pct")) == (
        (None, None), (None, None),
    )
    gap = replace(row, history=(*row.history[:-6], None, *row.history[-5:]))
    assert ComputeStudyFactors((gap,), ("return_5d", "volume_to_5d_average", "return_3d"))[0][:2] == (None, None)
    assert ComputeStudyFactors((gap,), ("return_3d",))[0][0] is not None


def test_completed_price_and_liquidity_windows_ignore_the_signal_but_live_returns_change() -> None:
    row = _row("600001")
    point = row.history[-1]
    assert point is not None
    signal = replace(point, qfq_close_price=4, qfq_high=25, qfq_low=1, qfq_amount=10)
    altered = replace(row, history=(*row.history[:-1], signal))
    for batch in (
        ("ma5", "ma20_slope_pct", "volatility_20d", "atr20_pct"),
        ("max_drawdown_20d", "qfq_average_amount_20d", "amount_median_20d", "qfq_amihud_20d"),
    ):
        left, right = ComputeStudyFactors((row, replace(altered, code="600002")), batch)
        assert left == right and None not in left
    assert ComputeStudyFactors((row,), ("return_5d",)) != ComputeStudyFactors((altered,), ("return_5d",))


def test_industry_is_not_inferred_and_verified_company_fields_are_independent() -> None:
    rows = (_row("600001"), _row("600002", price=9.5), _row("600003", None, 10.1))
    columns = ("industry_limit_up_count", "industry_breadth", "industry_member_return_rank", "market_breadth")
    first, second, missing = ComputeStudyFactors(rows, columns)
    assert first == pytest.approx((1, 50, 100, 200 / 3))
    assert second == pytest.approx((1, 50, 0, 200 / 3))
    assert missing[:3] == (None, None, None)
    assert missing[-1] == pytest.approx(200 / 3)
    names = ("basic_eps", "risk_count", "major_shareholder_reduction", "official_investigation_history")
    assert ComputeStudyFactors((rows[0], replace(rows[1], company=())), names) == (
        (0.85, 3, 1, None), (None, None, None, None),
    )
    assert ComputeStudyFactors((rows[0],), ("earnings_yield",))[0][0] == pytest.approx(0.85 / 11.06)


@pytest.mark.parametrize("names", ((), ("unknown",), ("ma5", "ma5"), STUDY_FACTOR_NAMES[:5]))
def test_rejects_unregistered_or_oversized_batches(names: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="study_factor_batch_invalid"):
        ComputeStudyFactors((), names)
