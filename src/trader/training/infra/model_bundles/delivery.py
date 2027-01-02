"""Deliver only the successful model receipts owned by one selected training run."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from trader.infra.share_files import ShareFile, UpdateShare
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget, PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.profile_training import TrainingRunResult
from trader.training.application.selected_training import SelectedProfileResult, SelectedTrainingOutcome
from trader.training.domain.tomorrow_probability import TomorrowProbabilityProfileResult
from trader.training.infra.d25.probability_model import CaptureD25Publication
from trader.training.infra.tomorrow.probability_model import CaptureTomorrowPublication


@dataclass(frozen=True, slots=True)
class _ModelReceipt:
    profile: ScoringProfileId
    target: PredictionTarget
    identity: str


def _receipts(
    targets: PredictionTargets,
    tomorrow: tuple[TomorrowProbabilityProfileResult, ...],
    d25: tuple[SelectedTrainingOutcome[SelectedProfileResult], ...],
) -> Iterator[_ModelReceipt]:
    for head in tomorrow:
        if head.result.ready and head.result.model_identity is not None:
            if head.target != targets.for_profile(head.profile, Strategy.TOMORROW):
                raise ValueError("tomorrow_share_target_mismatch")
            yield _ModelReceipt(head.profile, head.target, head.result.model_identity)
    for outcome in d25:
        result = outcome.result
        if outcome.cancelled or outcome.failure or result is None or result.status != "engineering_ready":
            continue
        if isinstance(result, TrainingRunResult):
            if len(result.heads) != 1 or result.heads[0].strategy is not Strategy.D25:
                raise ValueError("d25_share_head_mismatch")
            probability = result.heads[0].probability
        else:
            probability = result.probability
        if probability is None:
            raise ValueError("d25_share_receipt_missing")
        yield _ModelReceipt(outcome.profile, targets.for_profile(outcome.profile, Strategy.D25), probability.probability_hash)


def DeliverTrainingModels(
    share_root: Path, model_root: Path, project_root: Path, targets: PredictionTargets, *,
    cancelled: Callable[[], bool],
    tomorrow: tuple[TomorrowProbabilityProfileResult, ...] = (),
    d25: tuple[SelectedTrainingOutcome[SelectedProfileResult], ...] = (),
) -> tuple[str, ...]:
    """Keep source publication locks short and install verified original bytes in one batch."""
    def check() -> None:
        if cancelled():
            raise InterruptedError("selected_training_cancelled")

    files: list[ShareFile] = []
    times: list[datetime] = []
    for receipt in _receipts(targets, tomorrow, d25):
        check()
        strategy = receipt.target.strategy
        if strategy is Strategy.TOMORROW:
            model, metadata, trained_at = CaptureTomorrowPublication(
                model_root, receipt.profile, receipt.target, receipt.identity, project_root=project_root,
            )
        else:
            model, metadata, trained_at = CaptureD25Publication(model_root, receipt.profile, receipt.target, receipt.identity)
        prefix = f"models/{receipt.profile}/{strategy.value}"
        files.extend((ShareFile(f"{prefix}/metadata.json", metadata), ShareFile(f"{prefix}/model.json", model)))
        times.append(trained_at)
    if not files:
        return ()
    check()
    return UpdateShare(share_root, tuple(files), max(times), check=check)
