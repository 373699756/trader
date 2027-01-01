"""Unit tests for DeepSeekCompletionClient, ModelCapabilities, model catalog, and
CandidateFeatureEvidenceRenderer.
"""

from __future__ import annotations

import warnings
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone

import pytest

from trader.recommendation.infra.deepseek.candidate_feature_evidence import (
    RenderBatchCandidateFeatureEvidence,
    RenderCandidateFeatureEvidence,
)
from trader.recommendation.infra.deepseek.completion_client_contract import (
    DisabledDeepSeekClient,
    ModelCapabilities,
)
from trader.recommendation.infra.deepseek.model_capabilities import MODELS, Capabilities
from trader.recommendation.infra.deepseek.model_catalog import ValidateModel

# ---------------------------------------------------------------------------
# ModelCapabilities
# ---------------------------------------------------------------------------


class TestModelCapabilities:
    def test_defaults(self) -> None:
        caps = ModelCapabilities(preferred_structured_method="json_object")
        assert caps.requires_reasoning_roundtrip is False
        assert caps.supports_tool_choice is False
        assert caps.reasoning_effort is None

    def test_reasoner_config(self) -> None:
        caps = ModelCapabilities(
            preferred_structured_method="json_object",
            requires_reasoning_roundtrip=True,
            reasoning_effort="high",
        )
        assert caps.requires_reasoning_roundtrip is True
        assert caps.reasoning_effort == "high"

    def test_frozen(self) -> None:
        caps = ModelCapabilities(preferred_structured_method="json_object")
        with pytest.raises(FrozenInstanceError):
            caps.requires_reasoning_roundtrip = True  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Model capabilities registry
# ---------------------------------------------------------------------------


class TestModelCapabilitiesIndex:
    def test_known_supplier_models(self) -> None:
        assert Capabilities("deepseek-v4-flash").requires_reasoning_roundtrip is False
        assert Capabilities("deepseek-v4-pro").requires_reasoning_roundtrip is True
        assert Capabilities("deepseek-v4-pro").reasoning_effort == "high"

    def test_unknown_uses_conservative_defaults(self) -> None:
        caps = Capabilities("nonexistent-model")
        assert caps.preferred_structured_method == "json_object"
        assert caps.requires_reasoning_roundtrip is False

    def test_structured_method_uniform(self) -> None:
        for model in MODELS:
            assert MODELS[model].preferred_structured_method == "json_object", (
                f"{model} must use json_object structured method"
            )


# ---------------------------------------------------------------------------
# Model catalog validation
# ---------------------------------------------------------------------------


class TestModelCatalog:
    def test_known_model_no_warning(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            ValidateModel("deepseek-v4-flash")
        assert len(caught) == 0

    def test_unknown_model_warns(self) -> None:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            ValidateModel("unknown-model-xyz")
        assert len(caught) == 1
        assert issubclass(caught[0].category, RuntimeWarning)
        assert "unknown-model-xyz" in str(caught[0].message)

    def test_strict_unknown_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown DeepSeek model"):
            ValidateModel("unknown-model-xyz", strict=True)


# ---------------------------------------------------------------------------
# Disabled legacy transport
# ---------------------------------------------------------------------------


def test_retired_client_cannot_reserve_or_send() -> None:
    client = DisabledDeepSeekClient()
    result = client.complete(
        base_url="https://api.example.com",
        api_key="fixture",
        model="deepseek-v4-flash",
        messages=[],
        timeout_seconds=10,
        max_tokens=100,
        reserve_attempt=lambda: pytest.fail("unexpected reservation"),
    )
    assert result.error == "disabled" and result.attempts == 0
    assert client.capabilities("deepseek-v4-flash").preferred_structured_method == "none"


# ---------------------------------------------------------------------------
# CandidateFeatureEvidenceRenderer
# ---------------------------------------------------------------------------


_TZ = timezone.utc
_DT = datetime(2026, 7, 16, 2, 30, tzinfo=_TZ)


class TestCandidateFeatureEvidenceRenderer:
    def test_single_candidate_contains_key_fields(self) -> None:
        from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

        quote = MarketQuote(
            code="600519",
            name="贵州茅台",
            price=1800.5,
            previous_close=1790.0,
            open_price=1795.0,
            high=1810.0,
            low=1785.0,
            pct_change=0.586,
            change_5m=0.12,
            speed=0.05,
            volume_ratio=1.2,
            turnover_rate=0.3,
            amount=5_000_000_000,
            amplitude=1.4,
            market_cap=2_260_000_000_000,
            industry="白酒",
            source="eastmoney",
            source_time=_DT,
            received_time=_DT,
            data_version="fixture",
        )
        snapshot = FeatureSnapshot(
            quote=quote,
            values={"amount_median_20d": 4_800_000_000, "volatility_20d": 22.5},
            observed_at=_DT,
            missing_fields=("news_sentiment",),
            evidence=(),
        )
        output = RenderCandidateFeatureEvidence(snapshot)
        assert "600519" in output
        assert "贵州茅台" in output
        assert "1800.5" in output
        assert "amount_median_20d" in output
        assert "4800000000" in output or "48.0" in output
        assert "volatility_20d" in output
        assert "22.5" in output
        assert "missing_fields=news_sentiment" in output

    def test_null_values_rendered_as_null(self) -> None:
        from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

        quote = MarketQuote(
            code="000001",
            name="平安银行",
            price=None,
            previous_close=None,
            open_price=None,
            high=None,
            low=None,
            pct_change=None,
            change_5m=None,
            speed=None,
            volume_ratio=None,
            turnover_rate=None,
            amount=None,
            amplitude=None,
            market_cap=None,
            industry="银行",
            source="eastmoney",
            source_time=_DT,
            received_time=_DT,
            data_version="fixture",
        )
        snapshot = FeatureSnapshot(
            quote=quote,
            values={},
            observed_at=_DT,
        )
        output = RenderCandidateFeatureEvidence(snapshot)
        assert "null" in output
        assert "000001" in output

    def test_batch_rendering(self) -> None:
        from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

        q1 = MarketQuote(
            code="600519",
            name="茅台",
            price=1800.0,
            previous_close=1790.0,
            open_price=1795.0,
            high=1810.0,
            low=1785.0,
            pct_change=0.5,
            change_5m=0.1,
            speed=0.05,
            volume_ratio=1.0,
            turnover_rate=0.3,
            amount=5e9,
            amplitude=1.4,
            market_cap=2.2e12,
            industry="白酒",
            source="eastmoney",
            source_time=_DT,
            received_time=_DT,
            data_version="fixture",
        )
        q2 = MarketQuote(
            code="000858",
            name="五粮液",
            price=150.0,
            previous_close=149.0,
            open_price=149.5,
            high=151.0,
            low=148.5,
            pct_change=0.67,
            change_5m=0.15,
            speed=0.03,
            volume_ratio=0.9,
            turnover_rate=0.2,
            amount=2e9,
            amplitude=1.68,
            market_cap=5.8e11,
            industry="白酒",
            source="eastmoney",
            source_time=_DT,
            received_time=_DT,
            data_version="fixture",
        )
        s1 = FeatureSnapshot(quote=q1, values={}, observed_at=_DT)
        s2 = FeatureSnapshot(quote=q2, values={}, observed_at=_DT)
        output = RenderBatchCandidateFeatureEvidence([s1, s2])
        assert "600519" in output
        assert "000858" in output
        assert "---" in output

    def test_deterministic_output(self) -> None:
        from trader.recommendation.domain.market.models import FeatureSnapshot, MarketQuote

        quote = MarketQuote(
            code="600519",
            name="茅台",
            price=1800.0,
            previous_close=1790.0,
            open_price=1795.0,
            high=1810.0,
            low=1785.0,
            pct_change=0.5,
            change_5m=0.1,
            speed=0.05,
            volume_ratio=1.0,
            turnover_rate=0.3,
            amount=5e9,
            amplitude=1.4,
            market_cap=2.2e12,
            industry="白酒",
            source="eastmoney",
            source_time=_DT,
            received_time=_DT,
            data_version="fixture",
        )
        snapshot = FeatureSnapshot(
            quote=quote,
            values={"amount_median_20d": 4.8e9, "volatility_20d": 22.5},
            observed_at=_DT,
            missing_fields=("news_sentiment",),
        )
        o1 = RenderCandidateFeatureEvidence(snapshot)
        o2 = RenderCandidateFeatureEvidence(snapshot)
        assert o1 == o2
