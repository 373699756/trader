"""Read the native fitting settings shared by both strategy trainers."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from trader.infra.settings.parser import Integer, Number, ProfileMapping, RequireExactKeys, RequireMapping
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.training_dates import MAX_PRODUCTION_FIT_DATES
from trader.training.infra.resource_settings import ReadTrainingConfiguration
from trader.training.infra.tcn.configuration import ParseTcnParameters
from trader.training.infra.tcn.settings import TcnFittingParameters


@dataclass(frozen=True)
class LightGBMFittingParameters:
    minimum_industry_training_rows: int | None
    learning_rate: float
    max_depth: int
    num_leaves: int
    minimum_leaf_rows: int
    boosting_rounds: int
    early_stopping_rounds: int | None
    maximum_bins: int
    histogram_pool_mib: int
    seed: int


ModelFittingParameters = LightGBMFittingParameters | TcnFittingParameters
V2_WINDOW_FIELDS = {"calibration_gap_dates", "calibration_dates", "embargo_dates", "validation_dates"}


def ParseV2Window(profile: Mapping[str, object]) -> V2EvaluationWindow:
    return V2EvaluationWindow(
        calibration_gap_dates=Integer(profile, "calibration_gap_dates", minimum=5),
        calibration_dates=Integer(profile, "calibration_dates", minimum=1),
        embargo_dates=Integer(profile, "embargo_dates", minimum=5),
        validation_dates=Integer(profile, "validation_dates", minimum=1),
    )


def FittingParameterDocument(parameters: ModelFittingParameters) -> dict[str, object]:
    """Project fitting identity at the persisted contract boundary."""
    return {name: value for name, value in asdict(parameters).items() if value is not None}


def LoadIndustryFittingSettings(
    project_root: Path, profile_id: ScoringProfileId, *, strategy: Strategy,
) -> tuple[int, ModelFittingParameters, V2EvaluationWindow | None]:
    document = ReadTrainingConfiguration(project_root / "config" / "training.json")
    profile = ProfileMapping(document.get("profiles"), profile_id, "training.profiles")
    return ParseIndustryFittingSettings(profile, profile_id, strategy=strategy)


def ParseIndustryFittingSettings(
    profile: Mapping[str, object], profile_id: ScoringProfileId, *, strategy: Strategy,
) -> tuple[int, ModelFittingParameters, V2EvaluationWindow | None]:
    if profile_id not in {"v2", "v3", "v5"}:
        raise ValueError("fitting settings require v2, v3 or v5; V1 owns learned-rank settings")
    common_keys = {"fit_dates", "minimum_industry_training_rows"}
    window = None
    if profile_id in {"v2", "v3"}:
        key = "lightgbm" if profile_id == "v2" else "lambdarank"
        fields = {key}
        if profile_id == "v3":
            common_keys.remove("minimum_industry_training_rows")
            fields.add("tomorrow_lambdarank")
            if strategy is Strategy.TOMORROW:
                key = "tomorrow_lambdarank"
        else:
            fields.add("d25_fit_dates")
            fields.update(V2_WINDOW_FIELDS)
            window = ParseV2Window(profile)
        RequireExactKeys(profile, common_keys | fields, f"training.{profile_id}")
        model = RequireMapping(profile, key)
        RequireExactKeys(
            model,
            {
                "learning_rate",
                "max_depth",
                "num_leaves",
                "minimum_leaf_rows",
                "boosting_rounds",
                "maximum_bins",
                "histogram_pool_mib",
                "seed",
            } | ({"early_stopping_rounds"} if profile_id == "v3" else set()),
            f"training.{profile_id}.{key}",
        )
        tree = LightGBMFittingParameters(
            Integer(profile, "minimum_industry_training_rows", minimum=1) if profile_id == "v2" else None,
            Number(model, "learning_rate", minimum=0.000001),
            Integer(model, "max_depth", minimum=1),
            Integer(model, "num_leaves", minimum=2),
            Integer(model, "minimum_leaf_rows", minimum=1),
            Integer(model, "boosting_rounds", minimum=1),
            Integer(model, "early_stopping_rounds", minimum=1) if profile_id == "v3" else None,
            Integer(model, "maximum_bins", minimum=2),
            Integer(model, "histogram_pool_mib", minimum=1),
            Integer(model, "seed", minimum=0),
        )
        fitting: ModelFittingParameters = tree
    else:
        RequireExactKeys(profile, common_keys | {"tcn"}, "training.v5")
        model = RequireMapping(profile, "tcn")
        fitting = ParseTcnParameters(model, Integer(profile, "minimum_industry_training_rows", minimum=1))
    key = "d25_fit_dates" if profile_id == "v2" and strategy is Strategy.D25 else "fit_dates"
    fit_dates = Integer(profile, key, minimum=30 if profile_id == "v5" else 1, maximum=MAX_PRODUCTION_FIT_DATES)
    return fit_dates, fitting, window
