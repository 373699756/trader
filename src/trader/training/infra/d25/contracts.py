"""Lookup of standard production D25 training contracts."""

from trader.recommendation.domain.market.feature_contracts import MatchV2D25Features
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE, BuildV2D25Profile
from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
from trader.training.infra.model_bundles.contracts import TrainedProfileContract


def StandardD25Profile(profile: ScoringProfileId, *, history_sessions: int | None = None) -> TrainedProfileContract:
    if profile == "v1":
        raise ValueError("v1 owns a separate D25 training contract")
    if profile == "v2":
        return V2_D25_PROFILE if history_sessions is None else BuildV2D25Profile(history_sessions)
    contract = {"v3": V3_D25_PROFILE, "v5": V5_D25_PROFILE}[profile]
    if history_sessions is not None and history_sessions != contract.history_sessions:
        raise ValueError("d25_profile_history_sessions_invalid")
    return contract


def D25ProfileForFeatures(profile: ScoringProfileId, names: tuple[str, ...]) -> TrainedProfileContract:
    """Resolve the exact feature contract encoded by the ordered artifact columns."""
    history = MatchV2D25Features(names).history_sessions if profile == "v2" else None
    contract = StandardD25Profile(profile, history_sessions=history)
    if names != contract.heads[0].feature_manifest.names:
        raise ValueError("d25_profile_features_invalid")
    return contract
