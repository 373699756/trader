"""V2 D25 production feature and event model contracts."""

from trader.recommendation.domain.market.feature_contracts import V2_D25_MAX_HISTORY, BuildV2D25Features
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS
from trader.training.infra.model_bundles.contracts import TrainedHeadContract, TrainedProfileContract


def BuildV2D25Profile(history_sessions: int) -> TrainedProfileContract:
    features = BuildV2D25Features(history_sessions)
    head = TrainedHeadContract(
        Strategy.D25, D25_MODEL_IDS["v2"], features.model, tuple(range(len(features.model.feature_ids))),
        "target_d25_class", 5, "15:00", "d25_class",
    )
    return TrainedProfileContract(
        "v2", "v2", history_sessions, features.raw, features.horizons, features.horizons, (head,), "lightgbm",
    )


V2_D25_PROFILE = BuildV2D25Profile(V2_D25_MAX_HISTORY)

__all__ = ["BuildV2D25Profile", "V2_D25_PROFILE"]
