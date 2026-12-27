"""Ephemeral CPU classifiers and whole-day ranking experiments."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import ParamSpec

import lightgbm as lgb
import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.publication.models import Strategy
from trader.training.infra.d25.v2.probability import FitD25LightGBM
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.logistic_fitting import FitBinaryLogistic
from trader.training.infra.research.study_algorithms import (
    MARKET_HALF_LIVES, RECENT_HALF_LIFE,
    Check, DailyGroups, Features, IndustryFitCollector, Scores, StudyAlgorithmUnavailableError, StudyIndustryGroups,
    RankFitCollector, StudyMatrix, TomorrowAuxiliaryTargets,
)
from trader.training.infra.sample_index import TrainingSampleMatrix

_TREE = LightGBMFittingParameters(None, 0.05, 3, 7, 20, 200, 20, 63, 64, 0)
_Predictor = Callable[[Features], Scores]
_Inputs = ParamSpec("_Inputs")


def _tree_operation(operation: Callable[_Inputs, Scores]) -> Callable[_Inputs, Scores]:
    @wraps(operation)
    def run(*args: _Inputs.args, **kwargs: _Inputs.kwargs) -> Scores:
        try:
            return operation(*args, **kwargs)
        except lgb.basic.LightGBMError as exc:
            raise StudyAlgorithmUnavailableError("study_lightgbm_failed") from exc

    return run


def _parameters() -> dict[str, object]:
    return {
        "learning_rate": _TREE.learning_rate, "max_depth": _TREE.max_depth, "num_leaves": _TREE.num_leaves,
        "min_data_in_leaf": _TREE.minimum_leaf_rows, "max_bin": _TREE.maximum_bins,
        "histogram_pool_size": _TREE.histogram_pool_mib, "num_threads": 1, "device_type": "cpu",
        "deterministic": True, "force_col_wise": True, "seed": _TREE.seed, "verbosity": -1,
    }


def _predict(model: lgb.Booster, features: Features, check: Check) -> Scores:
    scores = np.empty(len(features), dtype=np.float64)
    for start in range(0, len(features), 4096):
        check()
        rows = slice(start, start + 4096)
        scores[rows] = model.predict(features[rows], raw_score=True, num_threads=1)
    return scores


def _lightgbm(
    fitting: StudyMatrix, labels: NDArray[np.int8] | Scores, check: Check, *,
    half_life: int | None = None, regression: bool = False, industry: bool = False,
    sample_weight: NDArray[np.float32] | None = None,
) -> _Predictor:
    if not regression and (np.all(labels == 0) or np.all(labels == 1)):
        raise StudyAlgorithmUnavailableError("study_tree_single_class")
    if half_life is None and not regression and not industry and sample_weight is None:
        _, predictor = FitD25LightGBM(TrainingSampleMatrix(fitting.features, labels), _TREE, 1, check)

        def predict(features: Features) -> Scores:
            scores = np.empty(len(features), dtype=np.float64)
            for start in range(0, len(features), 4096):
                check()
                rows = slice(start, start + 4096)
                scores[rows] = predictor(features[rows])
            return scores

        return predict
    dates = fitting.dates
    x = fitting.features
    y = labels
    if industry:
        present = fitting.industries >= 0
        x = np.column_stack((x[present], fitting.industries[present].astype(np.float32)))
        y = labels[present]
        dates = dates[present]
        if not np.any(y == 0) or not np.any(y == 1):
            raise StudyAlgorithmUnavailableError("study_industry_sample_missing")
    weights = sample_weight
    if half_life is not None:
        weights = np.exp2((dates - dates[-1]) / half_life)
        weights /= weights.mean()
    model = lgb.train(
        {**_parameters(), "objective": "regression" if regression else "binary"},
        lgb.Dataset(x, label=y, weight=weights, categorical_feature=[x.shape[1] - 1] if industry else "auto"),
        num_boost_round=_TREE.boosting_rounds, callbacks=[lambda _environment: check()],
    )
    return lambda features: _predict(model, features, check)


def _catboost(
    fitting: StudyMatrix, predictions: tuple[Features, ...], check: Check, *,
    industries: NDArray[np.int32] | None = None,
) -> tuple[Scores, ...]:
    try:
        from catboost import CatBoostClassifier, CatBoostError, FeaturesData
    except (ImportError, OSError, ValueError) as exc:
        raise StudyAlgorithmUnavailableError("study_catboost_unavailable") from exc

    class StopCheck:
        def after_iteration(self, _info: object) -> bool:
            check()
            return True

    def inputs(rows: Features, codes: NDArray[np.int32] | None) -> Features | FeaturesData:
        if codes is None:
            return rows
        categories = codes.astype("S11").astype(object).reshape(-1, 1)
        return FeaturesData(num_feature_data=np.ascontiguousarray(rows), cat_feature_data=categories)

    x, y = fitting.features, fitting.labels
    fit_industries = None
    if industries is not None:
        present = fitting.industries >= 0
        x, y, fit_industries = x[present], y[present], fitting.industries[present]
        if not np.any(y == 0) or not np.any(y == 1):
            raise StudyAlgorithmUnavailableError("study_industry_sample_missing")
    model = CatBoostClassifier(
        iterations=_TREE.boosting_rounds, learning_rate=_TREE.learning_rate, depth=_TREE.max_depth,
        task_type="CPU", thread_count=1, random_seed=_TREE.seed, loss_function="Logloss",
        allow_writing_files=False, verbose=False, has_time=True,
    )
    try:
        model.fit(inputs(x, fit_industries), y, callbacks=[StopCheck()])
        results = []
        for features in predictions:
            scores = np.empty(len(features), dtype=np.float64)
            for start in range(0, len(features), 4096):
                check()
                rows = slice(start, start + 4096)
                batch = inputs(features[rows], industries[rows] if industries is not None else None)
                scores[rows] = model.predict(batch, prediction_type="RawFormulaVal", thread_count=1)
            results.append(scores)
        return tuple(results)
    except CatBoostError as exc:
        check()
        raise StudyAlgorithmUnavailableError("study_catboost_fit_failed") from exc


@_tree_operation
def TreeScores(
    algorithm: str,
    fitting: StudyMatrix,
    prediction: Features,
    check: Check,
    *,
    sample_weight: NDArray[np.float32] | None = None,
) -> Scores:
    if sample_weight is not None and (
        algorithm != "lightgbm" or sample_weight.shape != fitting.labels.shape
        or not np.isfinite(sample_weight).all() or np.any(sample_weight <= 0)
    ):
        raise StudyAlgorithmUnavailableError("study_tree_weights_invalid")
    if algorithm == "catboost":
        return _catboost(fitting, (prediction,), check)[0]
    half_life = RECENT_HALF_LIFE if algorithm == "lightgbm_recent" else None
    return _lightgbm(fitting, fitting.labels, check, half_life=half_life, sample_weight=sample_weight)(prediction)


def _probability(scores: Scores) -> Scores:
    return np.asarray(np.exp(-np.logaddexp(0, -scores)), dtype=np.float64)


def _combination_weight(primary: Scores, alternative: Scores, labels: NDArray[np.int8]) -> float:
    """Constrained least squares on predictions from an earlier, disjoint period."""
    delta = primary - alternative
    denominator = float(delta @ delta)
    if denominator == 0:
        raise StudyAlgorithmUnavailableError("study_tree_weights_unidentified")
    return float(np.clip((labels - alternative) @ delta / denominator, 0, 1))


@_tree_operation
def D25TreeScores(
    algorithm: str, fitting: StudyMatrix, prediction: StudyMatrix, check: Check,
    collect: IndustryFitCollector | None = None,
) -> Scores:
    """D25 trees do not use early stopping. Industry admission is decided on fitting rows alone."""
    if algorithm in MARKET_HALF_LIVES:
        predictor = _lightgbm(fitting, fitting.labels, check, industry=True, half_life=MARKET_HALF_LIVES[algorithm])
        output = predictor(np.column_stack((prediction.features, prediction.industries.astype(np.float32))))
    elif algorithm == "catboost_market":
        output = _catboost(fitting, (prediction.features,), check, industries=prediction.industries)[0]
    elif algorithm in {"lightgbm", "lightgbm_recent", "catboost"}:
        output = np.full(len(prediction.features), np.nan, dtype=np.float64)
        for key, selected in StudyIndustryGroups(fitting, 20_000, check, collect):
            focus = prediction.industries == key
            subset = StudyMatrix(
                fitting.features[selected], fitting.labels[selected], fitting.returns_pct[selected],
                fitting.dates[selected], fitting.industries[selected], fitting.regimes[selected], fitting.factor_names,
            )
            part = TreeScores(algorithm, subset, prediction.features[focus], check)
            if not np.isfinite(part).all():
                raise StudyAlgorithmUnavailableError("study_scores_invalid")
            output[focus] = part
            del subset
    else:
        raise StudyAlgorithmUnavailableError("study_algorithm_invalid")
    output[prediction.industries < 0] = np.nan
    return output


@_tree_operation
def TomorrowTreeScores(
    algorithm: str, fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix, check: Check,
) -> Scores:
    if algorithm == "tree_auxiliary":
        # Every input to the second level comes from a model fitted strictly before its first day.
        early_columns: list[Scores] = []
        prediction_columns: list[Scores] = []
        targets: tuple[NDArray[np.int8] | Scores, ...] = (fitting.labels, *TomorrowAuxiliaryTargets(fitting))
        for index, target in enumerate(targets):
            check()
            predictor = _lightgbm(fitting, target, check, regression=index == 4)
            early_columns.append(predictor(early.features))
            prediction_columns.append(predictor(prediction.features))
        intercept, weights = FitBinaryLogistic(
            np.column_stack(early_columns), early.labels.astype(np.float64), 10, check,
        )
        return np.asarray(np.column_stack(prediction_columns) @ weights + intercept, dtype=np.float64)
    if algorithm not in {"tree_equal", "tree_oos"}:
        raise StudyAlgorithmUnavailableError("study_algorithm_invalid")
    classifier = _lightgbm(fitting, fitting.labels, check)
    early_cat, future_cat = _catboost(fitting, (early.features, prediction.features), check)
    weight = 0.5 if algorithm == "tree_equal" else _combination_weight(
        _probability(classifier(early.features)), _probability(early_cat), early.labels,
    )
    combined = weight * _probability(classifier(prediction.features)) + (1 - weight) * _probability(future_cat)
    bounded = np.clip(combined, 1e-12, 1 - 1e-12)
    return np.asarray(np.log(bounded) - np.log1p(-bounded), dtype=np.float64)


def Relevance(strategy: Strategy, returns_pct: Features | Scores) -> NDArray[np.int8]:
    if not np.isfinite(returns_pct).all():
        raise StudyAlgorithmUnavailableError("study_grade_returns_missing")
    # Each exact band edge belongs to the higher grade. D25 uses its own four-close mean.
    edges = (-5, 0, 3, 5, 8) if strategy is Strategy.TOMORROW else (-5, 0, 0.5, 1, 3)
    return np.searchsorted(edges, returns_pct, side="right").astype(np.int8)


def _relative_grades(part: StudyMatrix, groups: tuple[int, ...], check: Check) -> NDArray[np.int8]:
    """Compare realized returns only within each supervised date, preserving tied ranks."""
    if not np.isfinite(part.returns_pct).all():
        raise StudyAlgorithmUnavailableError("study_grade_returns_missing")
    grades = np.empty_like(part.labels)
    start = 0
    for count in groups:
        check()
        rows = slice(start, start + count)
        ranks = AverageRankPercentiles(tuple(float(value) for value in part.returns_pct[rows]))
        grades[rows] = np.searchsorted((0.50, 0.80, 0.90, 0.95, 0.99), ranks, side="right")
        start += count
    return grades


def HeadPairs(labels: NDArray[np.int8], scores: Scores) -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    """Pair every leading positive with negatives and every displaced positive with leading negatives."""
    top = np.argsort(-scores, kind="stable")[:6]
    positive = np.flatnonzero(labels == 1)
    negative = np.flatnonzero(labels == 0)
    leading = top[labels[top] == 1]
    contenders = top[labels[top] == 0]
    displaced = np.setdiff1d(positive, leading, assume_unique=True)
    return (
        np.concatenate((np.repeat(leading, len(negative)), np.repeat(displaced, len(contenders)))).astype(np.int64),
        np.concatenate((np.tile(negative, len(leading)), np.tile(contenders, len(displaced)))).astype(np.int64),
    )


def _head_objective(scores: Scores, data: lgb.Dataset) -> tuple[Scores, Scores]:
    labels = np.asarray(data.get_label(), dtype=np.int8)
    gradient, hessian = np.zeros_like(scores), np.zeros_like(scores)
    start = 0
    groups = data.get_group()
    for count in groups:
        end = start + int(count)
        positive, negative = HeadPairs(labels[start:end], scores[start:end])
        if len(positive):
            positive += start
            negative += start
            error = _probability(scores[negative] - scores[positive])
            scale = len(scores) / (len(groups) * len(error))
            curvature = scale * error * (1 - error)
            np.add.at(gradient, positive, -error * scale)
            np.add.at(gradient, negative, error * scale)
            np.add.at(hessian, positive, curvature)
            np.add.at(hessian, negative, curvature)
        start = end
    return gradient, hessian


@_tree_operation
def RankScores(
    strategy: Strategy, algorithm: str, fitting: StudyMatrix, early: StudyMatrix, prediction: Features, check: Check,
    collect: RankFitCollector | None = None,
) -> Scores:
    graded = algorithm in {"lambdarank_graded", "lambdarank_percentile"}
    pairs = algorithm == "lambdarank_pairs"

    def dataset(part: StudyMatrix) -> lgb.Dataset:
        groups = DailyGroups(part.dates)
        labels = part.labels
        if algorithm == "lambdarank_percentile":
            labels = _relative_grades(part, groups, check)
        elif graded:
            labels = Relevance(strategy, part.returns_pct)
        weights = None if pairs else np.repeat(len(labels) / (len(groups) * np.asarray(groups)), groups)
        return lgb.Dataset(part.features, label=labels, group=np.asarray(groups, dtype=np.int32), weight=weights)

    level = {"lambdarank_6": 6, "lambdarank_20": 20}.get(algorithm, 10)
    objective: dict[str, object] = (
        {"objective": "rank_xendcg", "objective_seed": _TREE.seed}
        if algorithm == "rank_xendcg" else {
            "objective": _head_objective if pairs else "lambdarank",
            "lambdarank_truncation_level": level, "lambdarank_norm": False,
        }
    )
    history: dict[str, dict[str, list[float]]] = {}
    callbacks = [lambda _environment: check(), lgb.early_stopping(_TREE.early_stopping_rounds, verbose=False)]
    if collect is not None:
        callbacks.append(lgb.record_evaluation(history))
    model = lgb.train(
        {
            **_parameters(), **objective,
            "metric": "ndcg", "ndcg_eval_at": [6], "label_gain": [0, 1, 3, 7, 15, 31] if graded else [0, 1],
        },
        dataset(fitting), num_boost_round=_TREE.boosting_rounds, valid_sets=[dataset(early)],
        valid_names=["early"], callbacks=callbacks,
    )
    if collect is not None:
        curve = tuple(float(value) for value in history["early"]["ndcg@6"])
        if not 1 <= model.best_iteration <= len(curve) or not np.isfinite(curve).all():
            raise StudyAlgorithmUnavailableError("study_rank_curve_invalid")
        collect(model.best_iteration, curve)
    return _predict(model, prediction, check)
