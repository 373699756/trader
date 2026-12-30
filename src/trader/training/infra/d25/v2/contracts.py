"""V2 D25 production feature and event model contracts."""

from trader.recommendation.domain.market.feature_contracts import (
    V2_D25_MODEL_FEATURE_MANIFEST,
    V2_RAW_ALPHA_FEATURE_MANIFEST,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS
from trader.training.infra.model_bundles.contracts import TrainedHeadContract, TrainedProfileContract

_MOMENTUM_HORIZONS = (20, 40, 60, 120, 250)

V2_D25_HEAD = TrainedHeadContract(
    Strategy.D25,
    D25_MODEL_IDS["v2"],
    V2_D25_MODEL_FEATURE_MANIFEST,
    tuple(range(len(V2_D25_MODEL_FEATURE_MANIFEST.feature_ids))),
    "target_d25_class",
    5,
    "15:00",
    "d25_class",
)
V2_D25_PROFILE = TrainedProfileContract(
    "v2", "v2", max(_MOMENTUM_HORIZONS) + 1, V2_RAW_ALPHA_FEATURE_MANIFEST,
    _MOMENTUM_HORIZONS, (120, 250), (V2_D25_HEAD,), "lightgbm",
)
