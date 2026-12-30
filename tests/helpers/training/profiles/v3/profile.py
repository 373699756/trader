"""Small native D25 event trees for publication and application contracts."""

from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import lightgbm as lgb
import numpy as np

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import DiagnosticRunFixture
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModel,
    PublishD25Probability,
)
from trader.training.infra.d25.tree import D25TreeModel
from trader.training.infra.model_bundles.contracts import TrainedProfileContract

D25_TARGET = PredictionTarget(Strategy.D25, 100)


@lru_cache(maxsize=2)
def TreeModelFixture(profile: TrainedProfileContract) -> D25ProbabilityModel:
    if profile.profile_id not in {"v2", "v3"}:
        raise ValueError("tree fixture requires a LightGBM profile")
    rank = profile.profile_id == "v3"
    features = profile.head_for_strategy(Strategy.D25).feature_manifest.names
    values = np.arange(12 * len(features), dtype=np.float64).reshape(12, len(features))
    tree = lgb.train(
        {"objective": "lambdarank" if rank else "multiclass", "num_class": 1 if rank else 3,
         "num_threads": 1, "verbosity": -1,
         "min_data_in_leaf": 1, "min_data_in_bin": 1, "num_leaves": 3, "seed": 3},
        lgb.Dataset(values, label=[0, 1, 2] * 4, group=[6, 6] if rank else None),
        num_boost_round=2,
    )
    snapshot = CurrentIndustrySnapshotFixture(("600001",))
    days = tuple(date(2026, 5, 1) + timedelta(days=offset) for offset in range(-251, 100))
    binding = D25ProbabilityBinding(
        D25_TARGET, BuildTrainingInputHash("a" * 64, snapshot.content_hash), "9" * 64,
        days[-1], days[-6], "a" * 64, snapshot.content_hash, "c" * 64, snapshot,
        training_calendar=days, date_settings=20,
        v2_window=V2EvaluationWindow(5, 18, 5, 18) if profile.profile_id == "v2" else None,
    )
    binding, split = DiagnosticRunFixture(profile, binding)
    validation = split.validation_dates
    return D25ProbabilityModel(
        profile.profile_id, binding, features, split.fitting_dates + split.early_stopping_dates, split.calibration_dates,
        ProbabilityCalibration(
            "fitted", 1.0, 0.0, 1.0, 40, 20, 0.5, False,
            ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 20, 10, 0.5, False),
        ),
        (("" if rank else snapshot.members[0].reference.industry_id, D25TreeModel(tree.model_to_string())),),
        D25ProbabilityAssessment(validation, validation, 40, 40, 40, 20, 12, 6, 0.2, 0.25, 0.15, 0.18, 0.9),
        datetime(2026, 8, 10, tzinfo=ZoneInfo("Asia/Shanghai")),
    )


def _publish_profile(training_root: Path, profile: TrainedProfileContract) -> None:
    PublishD25Probability(training_root, TreeModelFixture(profile))
