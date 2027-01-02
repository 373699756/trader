"""Content identity for training and its pure feature/label dependencies."""

from collections.abc import Iterable
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from stat import S_ISREG

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId

_SHARED_INPUT = (
    "download/domain/history_control.py", "download/domain/history_revision.py",
    "download/domain/trading_price_range.py",
    "download/infra/history_control_index.py", "download/infra/history_prices.py", "download/infra/history_reference_index.py",
    "download/infra/history_snapshot_inspection.py", "download/infra/history_snapshot_reader.py",
    "recommendation/domain/market/models.py", "recommendation/domain/outcomes/prediction_target.py",
    "recommendation/domain/outcomes/target_outcome.py", "recommendation/domain/outcomes/tomorrow_target.py", "training/infra/logistic_fitting.py",
    "training/domain/probability_calibration.py", "training/domain/model_quality.py",
    "training/infra/probability_calibration.py",
    "training/infra/model_bundles/delivery.py", "training/infra/model_bundles/shared_models.py",
)
_TOMORROW = (
    "training/infra/tomorrow/probability_model.py", "training/infra/tomorrow/settings.py", "training/infra/tomorrow/training.py",
    "recommendation/domain/market/tomorrow_probability.py", "training/domain/tomorrow_probability.py",
    "training/infra/tomorrow/dates.py",
)
_DAILY_INPUT = (
    "download/domain/published_history.py", "download/infra/price_columns.py",
    "training/domain/daily_training_input.py",
)
_D25 = (
    *_DAILY_INPUT,
    "download/domain/current_industry.py", "training/domain/training_input_identity.py",
    "recommendation/domain/market/history_alignment.py", "training/infra/history/aligned_training_rows.py",
    "training/infra/history/history_training_input.py", "training/infra/d25/probability_model.py",
    "training/infra/d25/model_fields.py",
    "training/domain/d25_assessment.py", "training/infra/training_industry_metadata.py",
    "training/infra/d25/calibration.py", "training/infra/d25/labels.py", "training/infra/d25/model_document.py",
    "training/infra/model_bundles/__init__.py", "training/infra/model_bundles/contracts.py",
    "training/infra/model_bundles/profile_publication.py",
)
_D25_STANDARD = (
    "training/domain/profile_training.py", "training/application/profile_training.py",
    "recommendation/domain/market/feature_contracts.py", "recommendation/domain/scoring/residualization.py",
    "training/domain/production_diagnostic_dates.py", "training/infra/d25/contracts.py",
    "training/infra/d25/training.py", "training/infra/engine.py",
    "training/infra/sample_builder.py", "training/infra/sample_cache.py", "training/infra/sample_index.py",
    "training/infra/sample_schema.py", "training/infra/sample_sequences.py", "training/infra/training_contract.py",
    "training/infra/training_settings.py",
)
_V1_SETTINGS = ("training/domain/v1/learned_rank.py", "training/infra/learned_rank_settings.py")
_TRA = (
    "training/domain/tra_checkpoints.py",
    "training/infra/price_volume.py", "recommendation/domain/market/v5/features.py",
    "training/infra/tra/multiclass_fitting.py", "training/infra/tra/configuration.py", "training/infra/tra/manifest.py",
    "training/infra/tra/network.py", "training/infra/tra/settings.py", "training/infra/tra/tensors.py",
    "training/infra/tra/transforms.py",
)


def _digest(root: Path, files: Iterable[Path]) -> str:
    digest = sha256()
    for path in sorted(set(files)):
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _lane_sources(root: Path, strategy: Strategy, profile: ScoringProfileId) -> tuple[Path, ...]:
    # Directory globs silently omit a source removed after its module was imported.
    if strategy not in {Strategy.TOMORROW, Strategy.D25}:
        raise ValueError("strategy_has_no_training_implementation")
    if profile not in SCORING_PROFILE_IDS:
        raise ValueError("profile_has_no_training_implementation")
    dependencies = list(_SHARED_INPUT)
    if strategy is Strategy.TOMORROW:
        dependencies.extend(_TOMORROW)
        dependencies.append(f"training/infra/tomorrow/{profile}/model.py")
        if profile in {"v2", "v3"}:
            dependencies.append("training/infra/tomorrow/tree.py")
        if profile == "v3":
            dependencies.extend((
                "recommendation/domain/market/v3/tomorrow_features.py", "training/infra/tomorrow/v3/samples.py",
            ))
        if profile == "v5":
            dependencies.append("training/infra/tomorrow/v5/samples.py")
    else:
        dependencies.extend(_D25)
        dependencies.append(f"training/infra/d25/{profile}/probability.py")
        if profile == "v1":
            dependencies.extend((
                "recommendation/domain/market/v1/features.py", "training/application/learned_rank_training.py",
                "training/domain/v1/training_plan.py", "training/infra/sample_schema.py",
                "training/infra/d25/v1/model.py", "training/infra/d25/v1/samples.py", "training/infra/d25/v1/training.py",
            ))
        else:
            dependencies.extend(_D25_STANDARD)
            dependencies.append(f"training/infra/d25/{profile}/contracts.py")
            if profile == "v3":
                dependencies.append("training/infra/d25/v3/fitting.py")
    if profile == "v1":
        dependencies.extend(_V1_SETTINGS)
    else:
        dependencies.append("training/infra/fitting_settings.py")
    if strategy is Strategy.D25 and profile in {"v2", "v3"}:
        dependencies.append("training/infra/d25/tree.py")
    if profile == "v3":
        dependencies.append("training/infra/ranking.py")
    if profile == "v5":
        dependencies.extend(_TRA)
        if strategy is Strategy.D25:
            dependencies.append("training/domain/evaluation/study_selection.py")
        if strategy is Strategy.TOMORROW:
            dependencies.extend((
                "recommendation/domain/market/history_alignment.py", "training/infra/history/aligned_training_rows.py",
            ))
    return tuple(root / name for name in dependencies)


@lru_cache(maxsize=8)
def LaneTrainingImplementationIdentity(strategy: Strategy, profile: ScoringProfileId) -> str:
    """Hash the strategy/profile owner and the sources that affect its input or fitted model."""
    root = Path(__file__).resolve().parents[2]
    return _digest(root, _lane_sources(root, strategy, profile))


def PrepareLaneTrainingImplementation(strategy: Strategy, profile: ScoringProfileId) -> None:
    """Check required sources even on a later run in a process with a warm identity cache."""
    root = Path(__file__).resolve().parents[2]
    for path in _lane_sources(root, strategy, profile):
        if not S_ISREG(path.stat().st_mode):
            raise OSError("training_implementation_source_not_regular")
        # A regular file can lose read access after the process cached its digest.
        with path.open("rb") as source:
            source.read(1)
    LaneTrainingImplementationIdentity(strategy, profile)


@lru_cache(maxsize=1)
def TrainingImplementationIdentity() -> str:
    """Whole-tree provenance for explicitly invoked offline research."""
    root = Path(__file__).resolve().parents[2]
    files = [
        path for directory in ("training", "download/domain", "recommendation/domain")
        for path in (root / directory).rglob("*.py")
    ]
    return _digest(root, (*files, *(root / name for name in (*_SHARED_INPUT, *_DAILY_INPUT))))


__all__ = ["LaneTrainingImplementationIdentity", "PrepareLaneTrainingImplementation", "TrainingImplementationIdentity"]
