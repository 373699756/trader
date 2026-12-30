"""V5 D25 production feature and event model contracts."""

from trader.recommendation.domain.market.feature_contracts import (
    D25_MODEL_FEATURE_MANIFEST,
    TOMORROW_RAW_ALPHA_FEATURE_MANIFEST,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS
from trader.training.infra.model_bundles.contracts import TrainedHeadContract, TrainedProfileContract
from trader.training.infra.tra.manifest import TraFeatureManifest

_MOMENTUM_HORIZONS = (20, 40, 60)
_D25_SEQUENCE_MANIFEST = TraFeatureManifest(D25_MODEL_FEATURE_MANIFEST)

V5_D25_HEAD = TrainedHeadContract(
    Strategy.D25,
    D25_MODEL_IDS["v5"],
    _D25_SEQUENCE_MANIFEST,
    tuple(range(len(_D25_SEQUENCE_MANIFEST.feature_ids))),
    "target_d25_class",
    5,
    "15:00",
    "d25_class",
)
V5_D25_PROFILE = TrainedProfileContract(
    "v5", "v5", max(_MOMENTUM_HORIZONS) + 1, TOMORROW_RAW_ALPHA_FEATURE_MANIFEST,
    _MOMENTUM_HORIZONS, (), (V5_D25_HEAD,), "tra",
)
