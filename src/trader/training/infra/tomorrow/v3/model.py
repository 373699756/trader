"""Tomorrow V3 full-market grouped ranking."""

from collections.abc import Callable

import lightgbm as lgb
import numpy as np

from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v3.tomorrow_features import V3_SIGNAL_NAMES
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.ranking import DailyRankRows, FitDailyRanker
from trader.training.infra.tomorrow.tree import LoadTomorrowTree

ALGORITHM = "lambdarank"
V3_FEATURE_NAMES = TOMORROW_FEATURE_NAMES + V3_SIGNAL_NAMES


def FitTomorrowRanker(
    fitting: DailyRankRows, early: DailyRankRows, settings: LightGBMFittingParameters,
    check: Callable[[], None], threads: int,
) -> lgb.Booster:
    if not np.array_equal(np.unique(fitting.labels), (0, 1, 2)):
        raise ValueError("tomorrow_partition_requires_three_classes")

    def cancelled() -> bool:
        check()
        return False

    return FitDailyRanker(
        fitting, early, settings, compute_threads=threads, cancel_requested=cancelled,
        feature_names=V3_FEATURE_NAMES,
    )


def LoadTomorrowRanker(tree: str) -> lgb.Booster:
    return LoadTomorrowTree(tree, "lambdarank", V3_FEATURE_NAMES)
