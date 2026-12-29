"""Synthetic quotes and feature inputs shared by download, training and delivery tests."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Protocol

import pytest

if TYPE_CHECKING:
    from trader.recommendation.domain.market.models import FeatureSnapshot


class _ApplicationFeatureFactory(Protocol):
    def __call__(self, code: str, observed_at: datetime, *, industry: str = "工业") -> FeatureSnapshot: ...


@pytest.fixture
def observed_at() -> datetime:
    return datetime(2026, 7, 16, 10, 0, tzinfo=timezone.utc)


@pytest.fixture
def feature_factory(observed_at):
    from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

    def build(
        *,
        code: str = "600001",
        pct_change: float = 3.0,
        industry: str = "工业",
        values: dict[str, float | None] | None = None,
        **quote_overrides,
    ) -> FeatureSnapshot:
        quote_values = {
            "code": code,
            "name": "测试股份",
            "price": 12.0,
            "previous_close": 11.65,
            "open_price": 11.8,
            "high": 12.2,
            "low": 11.7,
            "pct_change": pct_change,
            "change_5m": 1.0,
            "speed": 0.8,
            "volume_ratio": 2.0,
            "turnover_rate": 3.0,
            "amount": 300_000_000.0,
            "amplitude": 4.0,
            "market_cap": 30_000_000_000.0,
            "industry": industry,
            "source": "fixture",
            "source_time": observed_at,
            "received_time": observed_at,
            "data_version": "fixture",
        }
        quote_values.update(quote_overrides)
        base_values = {
            "amount_median_20d": 200_000_000.0,
            "amount_percentile_20d": 70.0,
            "speed_percentile": 70.0,
            "relative_strength_3d": 65.0,
            "relative_strength_5d": 65.0,
            "relative_strength_10d": 60.0,
            "relative_strength_20d": 60.0,
            "industry_strength": 60.0,
            "industry_breadth": 60.0,
            "industry_trend": 60.0,
            "news_sentiment": 55.0,
            "evidence_freshness": 70.0,
            "market_breadth": 55.0,
            "low_volatility_score": 65.0,
            "low_drawdown_score": 70.0,
            "low_crowding_score": 65.0,
            "volatility_20d": 2.0,
            "max_drawdown_20d": -8.0,
            "atr20_pct": 2.0,
            "ma5": 11.9,
            "ma10": 11.8,
            "ma20": 11.6,
            "ma20_slope_pct": 1.0,
            "volume_to_5d_average": 1.0,
            "prior_high_20d": 12.8,
            "breakout_deviation_pct": -6.25,
            "entry_quality": 65.0,
            "price_volume_confirmation": 65.0,
            "moderate_daily_return": 70.0,
            "ma20_60_position": 65.0,
            "ma20_60_structure": 65.0,
            "ma_slope": 60.0,
            "breakout_20d": 55.0,
            "risk_adjusted_return_20d": 60.0,
            "upward_consistency": 65.0,
            "capacity_score": 75.0,
            "moderate_amplitude": 70.0,
            "limit_distance_safety": 70.0,
            "tail_return_30m_pct": 0.4,
            "tail_return_30m": 60.0,
            "tail_volume_ratio_raw": 1.2,
            "tail_volume_ratio": 60.0,
            "close_location": 70.0,
            "price_executability": 70.0,
            "ma20_deviation_inverse": 60.0,
            "return_20d": 10.0,
            "trend_breakdown": 0.0,
            "short_term_overheat": 0.0,
            "intraday_reversal": 0.0,
            "trend_score": 60.0,
            "value_score": 60.0,
            "growth_score": 65.0,
            "quality_score": 70.0,
            "industry_policy_score": 55.0,
            "risk_protection_score": 70.0,
        }
        base_values.update(values or {})
        return FeatureSnapshot(
            quote=MarketQuote(**quote_values),
            values=base_values,
            observed_at=observed_at,
            history_days=60,
        )

    return build


@pytest.fixture
def application_feature_factory() -> _ApplicationFeatureFactory:
    from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

    def build(code: str, observed_at: datetime, *, industry: str = "工业") -> FeatureSnapshot:
        quote = MarketQuote(
            code=code,
            name=f"测试{code}",
            price=12.0,
            previous_close=11.65,
            open_price=11.8,
            high=12.2,
            low=11.7,
            pct_change=3.0,
            change_5m=1.0,
            speed=0.8,
            volume_ratio=2.0,
            turnover_rate=3.0,
            amount=300_000_000.0,
            amplitude=4.0,
            market_cap=30_000_000_000.0,
            industry=industry,
            source="fixture",
            source_time=observed_at,
            received_time=observed_at,
            data_version=f"fixture:{observed_at.isoformat()}",
        )
        values = {
            "amount_median_20d": 200_000_000.0,
            "amount_percentile_20d": 75.0,
            "speed_percentile": 75.0,
            "relative_strength_3d": 75.0,
            "relative_strength_5d": 75.0,
            "relative_strength_10d": 70.0,
            "relative_strength_20d": 70.0,
            "industry_strength": 70.0,
            "industry_breadth": 70.0,
            "industry_trend": 70.0,
            "news_sentiment": 60.0,
            "evidence_freshness": 70.0,
            "market_breadth": 60.0,
            "low_volatility_score": 70.0,
            "low_drawdown_score": 70.0,
            "low_crowding_score": 70.0,
            "volatility_20d": 2.0,
            "max_drawdown_20d": -8.0,
            "atr20_pct": 2.0,
            "ma5": 11.9,
            "ma10": 11.8,
            "ma20": 11.6,
            "ma20_slope_pct": 1.0,
            "volume_to_5d_average": 1.0,
            "prior_high_20d": 12.8,
            "breakout_deviation_pct": -6.25,
            "entry_quality": 70.0,
            "price_volume_confirmation": 70.0,
            "moderate_daily_return": 75.0,
            "ma20_60_position": 75.0,
            "ma20_60_structure": 75.0,
            "ma_slope": 70.0,
            "breakout_20d": 65.0,
            "risk_adjusted_return_20d": 70.0,
            "upward_consistency": 70.0,
            "capacity_score": 80.0,
            "moderate_amplitude": 75.0,
            "limit_distance_safety": 75.0,
            "tail_return_30m_pct": 0.8,
            "tail_return_30m": 70.0,
            "tail_volume_ratio_raw": 1.4,
            "tail_volume_ratio": 70.0,
            "close_location": 75.0,
            "price_executability": 75.0,
            "ma20_deviation_inverse": 70.0,
            "return_20d": 10.0,
            "trend_score": 70.0,
            "value_score": 70.0,
            "growth_score": 70.0,
            "quality_score": 70.0,
            "industry_policy_score": 70.0,
            "risk_protection_score": 70.0,
            "limit_proximity": 0.3,
            "price_volume_divergence": 0.0,
            "latest_disclosed_report_loss": 0.0,
            "financial_deterioration": 0.0,
            "reduction_or_unlock": 0.0,
            "shareholder_reduction_level": 0.0,
            "unlock_risk": 0.0,
            "pledge_risk": 0.0,
            "negative_announcement_level": 0.0,
            "major_shareholder_reduction": 0.0,
            "financial_fraud_history": 0.0,
            "official_investigation_history": 0.0,
            "major_illegal_history": 0.0,
            "fund_occupation_history": 0.0,
            "illegal_guarantee_history": 0.0,
            "forced_delisting_risk": 0.0,
            "corporate_risk_window_unavailable": 0.0,
            "trend_breakdown": 0.0,
            "short_term_overheat": 0.0,
            "intraday_reversal": 0.0,
        }
        return FeatureSnapshot(quote=quote, values=values, observed_at=observed_at, history_days=60)

    return build
