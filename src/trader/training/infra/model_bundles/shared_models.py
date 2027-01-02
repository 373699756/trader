"""Read model pairs through the shared manifest, without local publication locks."""

from collections.abc import Callable
from pathlib import Path

from trader.infra.settings.data_paths import DataPaths
from trader.infra.share_files import ReadSharePair
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId


def IsSharedModels(model_root: Path) -> bool:
    return model_root == DataPaths(model_root.parent.parent).shared_models


def ReadSharedModel(
    model_root: Path, profile: ScoringProfileId, strategy: Strategy, *, include_model: bool,
    cancel_requested: Callable[[], bool] | None,
) -> tuple[bytes | None, bytes] | None:
    def check() -> None:
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("model_publication_observation_cancelled")

    return ReadSharePair(model_root.parent, profile, strategy.value, include_model=include_model, check=check)
