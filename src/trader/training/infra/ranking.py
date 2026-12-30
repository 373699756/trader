"""Daily graded LambdaRank fitting shared by the two V3 event models."""

from collections.abc import Callable
from dataclasses import dataclass

import lightgbm as lgb
import numpy as np

from trader.training.infra.fitting_settings import LightGBMFittingParameters


@dataclass(frozen=True, slots=True)
class DailyRankRows:
    features: np.ndarray
    labels: np.ndarray
    groups: tuple[int, ...]


def FitDailyRanker(
    fitting: DailyRankRows, early: DailyRankRows, settings: LightGBMFittingParameters,
    *, compute_threads: int, cancel_requested: Callable[[], bool] | None,
    feature_names: tuple[str, ...] | None = None,
) -> lgb.Booster:
    def dataset(rows: DailyRankRows) -> lgb.Dataset:
        if (
            not rows.groups or sum(rows.groups) != len(rows.labels) or any(size < 1 for size in rows.groups)
            or not np.isin(rows.labels, (0, 1, 2)).all()
        ):
            raise ValueError("ranker_groups_invalid")
        return lgb.Dataset(
            rows.features, label=rows.labels,
            weight=_daily_rank_weights(len(rows.labels), rows.groups), group=np.asarray(rows.groups, dtype=np.int32),
            feature_name="auto" if feature_names is None else list(feature_names),
        )

    def cancellation_callback(_environment: lgb.callback.CallbackEnv) -> None:
        if cancel_requested is not None and cancel_requested():
            raise InterruptedError("learned_rank_training_cancelled")

    if settings.early_stopping_rounds is None:
        raise ValueError("ranker_early_stopping_required")
    return lgb.train(
        _ranker_parameters(settings, compute_threads), dataset(fitting), num_boost_round=settings.boosting_rounds,
        valid_sets=[dataset(early)],
        callbacks=[cancellation_callback, lgb.early_stopping(settings.early_stopping_rounds, verbose=False)],
    )


def _ranker_parameters(settings: LightGBMFittingParameters, compute_threads: int) -> dict[str, object]:
    return {
        "objective": "lambdarank",
        "metric": "ndcg",
        "ndcg_eval_at": [6],
        "label_gain": [0, 1, 3],
        "lambdarank_truncation_level": 10,
        "lambdarank_norm": False,
        "learning_rate": settings.learning_rate,
        "max_depth": settings.max_depth,
        "num_leaves": settings.num_leaves,
        "min_data_in_leaf": settings.minimum_leaf_rows,
        "max_bin": settings.maximum_bins,
        "histogram_pool_size": settings.histogram_pool_mib,
        "seed": settings.seed,
        "deterministic": True,
        "force_col_wise": True,
        "num_threads": compute_threads,
        "verbosity": -1,
    }


def _daily_rank_weights(samples: int, groups: tuple[int, ...]) -> np.ndarray:
    # Each day has identical total weight; the overall mean row weight is one.
    return np.repeat(np.asarray([samples / (len(groups) * size) for size in groups]), groups)
