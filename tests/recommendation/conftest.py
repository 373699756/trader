from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

import pytest

from tests.helpers.shared.market_features import (
    application_feature_factory as application_feature_factory,
)
from tests.helpers.shared.market_features import (
    feature_factory as feature_factory,
)
from tests.helpers.shared.market_features import (
    observed_at as observed_at,
)
from tests.helpers.shared.worker_cleanup import StopFixtureWorkers
from trader.infra.workers import BoundedExecutor

if TYPE_CHECKING:
    from trader.recommendation.application.pipeline.policy import RecommendationPolicy


@pytest.fixture
def market_worker_pool() -> Iterator[BoundedExecutor]:
    pool = BoundedExecutor(worker_count=2, queue_capacity=4, thread_name_prefix="test-market-worker")
    pool.start()
    try:
        yield pool
    finally:
        StopFixtureWorkers(pool)


@pytest.fixture
def recommendation_policy() -> RecommendationPolicy:
    from tests.helpers.recommendation.configuration import CompanyScoringPolicyFixture, HardFilterPolicyFixture
    from trader.recommendation.application.pipeline.policy import RecommendationPolicy, RecommendationSelectionSettings
    from trader.recommendation.domain.evidence.review import RiskRule
    from trader.recommendation.domain.publication.models import Strategy
    from trader.recommendation.domain.risk.fusion import DIMENSION_NAMES, FusionPolicy

    risk_rules = {
        "near_limit_crowding": RiskRule("near_limit_crowding", "medium", 5.0, 0.7, "market_crowding"),
        "price_volume_divergence": RiskRule("price_volume_divergence", "medium", 4.0, 0.7, "market_structure"),
        "high_volatility": RiskRule("high_volatility", "low", 3.0, 0.7, "market_structure"),
        "financial_deterioration": RiskRule("financial_deterioration", "high", 6.0, 0.7, "financial"),
    }
    return RecommendationPolicy(
        strategy_version="strategy-current",
        fusion=FusionPolicy(25.0),
        selection=RecommendationSelectionSettings(
            default_top_k=6,
            maximum_top_k=12,
            observation_margin=5.0,
            thresholds={"tomorrow": 72.0, "d25": 70.0},
            maximum_board_fraction=0.6,
            competition_group_limits={},
            minimum_board_reliability=0.85,
            review_candidate_limit=6,
        ),
        dimension_weights={
            strategy: {
                **{name: 0.25 for name in DIMENSION_NAMES if name != "industry_policy"},
                "industry_policy": 0.0,
            }
            for strategy in Strategy
        },
        risk_rules=risk_rules,
        board_policy_version="fixture",
        board_local_strategy_weights={},
        local_component_weights={},
        hard_filter=HardFilterPolicyFixture(),
        company_scoring=CompanyScoringPolicyFixture(),
    )
