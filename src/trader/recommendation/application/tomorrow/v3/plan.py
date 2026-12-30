"""Input contract for the V3 daily grouped Tomorrow ranker."""

import math

from trader.recommendation.application.pipeline.local_score.tomorrow_probability import (
    BuildQuoteFeatures,
    TomorrowScoringPlan,
)
from trader.recommendation.domain.market.models import FeatureSnapshot
from trader.recommendation.domain.market.v3.tomorrow_features import V3_PRIOR_SESSIONS, V3_SIGNAL_KEYS


def _features(feature: FeatureSnapshot) -> tuple[float, ...] | None:
    base = BuildQuoteFeatures(feature)
    if base is None:
        return None
    # Only the four historical predictors can be missing. Persist nulls and let
    # the ranker handle them as NaN at the prediction boundary.
    signals = tuple(
        value if (value := feature.optional_value(key)) is not None else math.nan for key in V3_SIGNAL_KEYS
    )
    return (*base, *signals)


V3_TOMORROW_PLAN = TomorrowScoringPlan("v3", V3_PRIOR_SESSIONS, _features)
