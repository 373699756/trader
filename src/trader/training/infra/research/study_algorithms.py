"""CPU-only research scores from disjoint fitting, early and blind prediction periods."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypeAlias

import numpy as np
from numpy.typing import NDArray
from threadpoolctl import threadpool_limits

from trader.recommendation.domain.market.factors import AverageRankPercentiles
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.research_commands import KronosEvidence
from trader.training.domain.evaluation.study_coefficients import StudyCoefficients
from trader.training.domain.evaluation.study_schedule import (
    INTERACTION_FACTORS, INTERACTION_PAIRS, LOGISTIC_BATCH_ROWS, TCN_BATCH_ROWS,
)
from trader.training.infra.logistic_fitting import FitBinaryLogistic

Features: TypeAlias = NDArray[np.float32]
Scores: TypeAlias = NDArray[np.float64]
Check: TypeAlias = Callable[[], None]
IndustryFitCollector: TypeAlias = Callable[[int, NDArray[np.intp], str | None], None]
RankFitCollector: TypeAlias = Callable[[int, tuple[float, ...]], None]
_Collector: TypeAlias = Callable[[StudyCoefficients], None]
DAILY_LOGISTIC_ALGORITHMS = ("logistic_daily_zscore", "logistic_daily_percentile")
RECENT_HALF_LIFE = 250
MARKET_HALF_LIVES: MappingProxyType[str, int | None] = MappingProxyType({
    "lightgbm_market": None,
    "lightgbm_recent_125_market": 125,
    "lightgbm_recent_market": RECENT_HALF_LIFE,
    "lightgbm_recent_500_market": 500,
})
MARKET_RECENCY_ALGORITHMS = tuple(MARKET_HALF_LIVES)
# Keep earlier trials in registration order even though the sensitivity sweep orders by half-life.
_ADDITIONAL_MARKET_TRIALS = tuple(
    name for name, days in MARKET_HALF_LIVES.items() if days is not None and days != RECENT_HALF_LIFE
)
SEQUENCE_WIDTH = SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)


class StudyAlgorithmUnavailableError(ValueError):
    """The requested candidate lacks evidence or a working offline runtime."""


@dataclass(frozen=True, slots=True)
class StudySequenceWindows:
    """Each row points into a stock's contiguous float32 steps. Only an optimizer batch is gathered."""

    steps: Features
    offsets: NDArray[np.int64]

    def __post_init__(self) -> None:
        if (
            self.steps.ndim != 2 or self.steps.shape[1] != len(SEQUENCE_CHANNELS)
            or self.steps.dtype != np.float32 or not self.steps.flags.c_contiguous
            or self.offsets.ndim != 1 or self.offsets.dtype != np.int64
            or np.any(self.offsets < 0) or np.any(self.offsets > len(self.steps) - SEQUENCE_STEPS)
        ):
            raise StudyAlgorithmUnavailableError("study_sequence_layout_invalid")

    def batch(self, prefix: Features, positions: slice | NDArray[np.intp]) -> Features:
        selected = self.offsets[positions]
        if len(selected) > TCN_BATCH_ROWS:
            raise StudyAlgorithmUnavailableError("study_sequence_batch_too_large")
        windows = np.lib.stride_tricks.sliding_window_view(self.steps.ravel(), SEQUENCE_WIDTH)
        return np.column_stack((prefix[positions], windows[::len(SEQUENCE_CHANNELS)][selected]))


@dataclass(frozen=True, slots=True)
class StudyMatrix:
    """V5 rows put their auxiliary fields before the time-major history, optionally indexed separately."""

    features: Features
    labels: NDArray[np.int8]
    returns_pct: NDArray[np.float32] | NDArray[np.float64]
    dates: NDArray[np.int32]
    industries: NDArray[np.int32]
    regimes: NDArray[np.int8]
    factor_names: tuple[str, ...] = ()
    sequences: StudySequenceWindows | None = None

    def __post_init__(self) -> None:
        if self.features.ndim != 2 or self.features.shape[1] == 0 or self.features.dtype != np.float32:
            raise StudyAlgorithmUnavailableError("study_features_invalid")
        if len(self.factor_names) > self.features.shape[1] or len(set(self.factor_names)) != len(self.factor_names):
            raise StudyAlgorithmUnavailableError("study_factor_names_invalid")
        shape = (len(self.features),)
        if self.sequences is not None and self.sequences.offsets.shape != shape:
            raise StudyAlgorithmUnavailableError("study_sequence_layout_invalid")
        # Inspect only metadata here. The prediction outcomes are never model inputs.
        if self.returns_pct.shape != shape or self.returns_pct.dtype not in (np.float32, np.float64):
            raise StudyAlgorithmUnavailableError("study_column_invalid")
        for column, dtype in (
            (self.labels, np.int8), (self.dates, np.int32),
            (self.industries, np.int32), (self.regimes, np.int8),
        ):
            if column.shape != shape or column.dtype != dtype:
                raise StudyAlgorithmUnavailableError("study_column_invalid")
        if (
            np.any(self.dates[1:] < self.dates[:-1]) or np.any(self.industries < -1)
            or np.any((self.regimes < -1) | (self.regimes > 1))
        ):
            raise StudyAlgorithmUnavailableError("study_coordinates_invalid")


@dataclass(frozen=True, slots=True)
class FrozenKronosMini:
    """Locally loaded, frozen CPU encoder and the independently pinned identity of its weights and tokenizer."""

    encoder: Callable[[Features], Features]
    encoder_sha256: str
    evidence: KronosEvidence
    last_pretraining_day: int | None

    def verify(self, first_fit_day: int) -> None:
        if not isinstance(self.evidence, KronosEvidence):
            raise StudyAlgorithmUnavailableError("kronos_resources_unverified")
        if self.encoder_sha256 != self.evidence.encoder_sha256:
            raise StudyAlgorithmUnavailableError("kronos_artifact_untrusted")
        if type(self.last_pretraining_day) is not int or self.last_pretraining_day >= first_fit_day:
            raise StudyAlgorithmUnavailableError("kronos_cutoff_unverified")


def StudyAlgorithms(profile: ScoringProfileId, strategy: Strategy) -> tuple[str, ...]:
    if strategy is not Strategy.TOMORROW and strategy is not Strategy.D25:
        raise StudyAlgorithmUnavailableError("study_strategy_invalid")
    tomorrow = strategy is Strategy.TOMORROW
    if profile == "v1":
        return ("logistic", "logistic_interactions", "elastic_net", "logistic_experts", *DAILY_LOGISTIC_ALGORITHMS)
    if profile == "v2":
        return ("lightgbm", "lightgbm_recent", "catboost") + (
            ("tree_equal", "tree_oos", "tree_auxiliary") if tomorrow
            else ("lightgbm_market", "catboost_market", "lightgbm_recent_market", *_ADDITIONAL_MARKET_TRIALS)
        )
    if profile == "v3":
        return ("lambdarank", "lambdarank_6", "lambdarank_20", "lambdarank_graded", "rankglu") + (
            ("lambdarank_pairs", "lambdarank_percentile", "rank_xendcg") if tomorrow else ()
        )
    if profile == "v5":
        return ("tcn", "tcn_multiscale", "tcn_attention", "tcn_regime", "kronos_mini") + (
            ("tcn_auxiliary",) if tomorrow else ("tcn_no_sequence",)
        )
    raise StudyAlgorithmUnavailableError("study_profile_invalid")


def FitStudyScores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix,
    *, check: Check, kronos: FrozenKronosMini | None = None,
    collect_coefficients: _Collector | None = None,
    collect_industry: IndustryFitCollector | None = None,
    collect_rank: RankFitCollector | None = None,
) -> Scores:
    """Return uncalibrated logits or rank scores in original row order. Missing coverage stays NaN."""
    check()
    if algorithm not in StudyAlgorithms(profile, strategy):
        raise StudyAlgorithmUnavailableError("study_algorithm_invalid")
    _validate_splits(profile, strategy, algorithm, fitting, early, prediction, check)
    if algorithm == "logistic_interactions":
        base = TOMORROW_FEATURE_NAMES if strategy is Strategy.TOMORROW else LEARNED_RANK_FEATURE_IDS
        if (
            fitting.features.shape[1] != len(base) + len(fitting.factor_names)
            or not set(INTERACTION_FACTORS).issubset(fitting.factor_names)
        ):
            raise StudyAlgorithmUnavailableError("study_interaction_columns_missing")
    if algorithm == "kronos_mini":
        if kronos is None:
            raise StudyAlgorithmUnavailableError("kronos_artifact_missing")
        kronos.verify(int(fitting.dates[0]))
    try:
        with threadpool_limits(limits=1, user_api="blas"):
            scores = _scores(
                profile, strategy, algorithm, fitting, early, prediction, check, kronos, collect_coefficients,
                collect_industry, collect_rank,
            )
    except (StudyAlgorithmUnavailableError, InterruptedError, TimeoutError):
        raise
    except (ImportError, OSError) as exc:
        raise StudyAlgorithmUnavailableError("study_runtime_unavailable") from exc
    except (ValueError, RuntimeError, FloatingPointError, np.linalg.LinAlgError) as exc:
        raise StudyAlgorithmUnavailableError("study_fit_failed") from exc
    check()
    if scores.shape != (len(prediction.features),) or np.isinf(scores).any():
        raise StudyAlgorithmUnavailableError("study_scores_invalid")
    if strategy is Strategy.D25:
        scores[prediction.industries < 0] = np.nan
    return scores


def _validate_splits(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix, check: Check,
) -> None:
    shape = fitting.features.shape[1:]
    indexed = fitting.sequences is not None
    if (indexed and profile != "v5") or (profile == "v5" and not indexed and shape[0] < SEQUENCE_WIDTH):
        raise StudyAlgorithmUnavailableError("study_feature_shape_invalid")
    for part in (fitting, early, prediction):
        if part.features.shape[1:] != shape or not len(part.features) or (part.sequences is not None) != indexed:
            raise StudyAlgorithmUnavailableError("study_partition_invalid")
        if part.factor_names != fitting.factor_names:
            raise StudyAlgorithmUnavailableError("study_partition_factor_mismatch")
        batch = TCN_BATCH_ROWS if indexed else 4096
        for start in range(0, len(part.features), batch):
            check()
            rows = slice(start, start + batch)
            values = part.features[rows] if part.sequences is None else part.sequences.batch(part.features, rows)
            if not np.isfinite(values).all():
                raise StudyAlgorithmUnavailableError("study_features_nonfinite")
    horizon = 5 if strategy is Strategy.D25 else 1
    if (
        int(fitting.dates[-1]) + horizon >= early.dates[0]
        or int(early.dates[-1]) + horizon >= prediction.dates[0]
    ):
        raise StudyAlgorithmUnavailableError("study_date_overlap")
    for part in (fitting, early):
        # Only the daily transforms need unlabelled fitting rows as same-day context.
        minimum = -1 if part is fitting and algorithm in DAILY_LOGISTIC_ALGORITHMS else 0
        if np.any((part.labels < minimum) | (part.labels > 1)):
            raise StudyAlgorithmUnavailableError("study_unsettled_labels")
    if not _both_labels(fitting.labels):
        raise StudyAlgorithmUnavailableError("study_single_class")


def _both_labels(labels: NDArray[np.int8]) -> bool:
    return bool(np.any(labels == 1) and np.any(labels == 0))


def UsesStudyIndustryModels(profile: ScoringProfileId, strategy: Strategy, algorithm: str) -> bool:
    return strategy is Strategy.D25 and (profile == "v5" or profile == "v2" and not algorithm.endswith("_market"))


def StudyIndustryGroups(
    fitting: StudyMatrix, minimum_rows: int, check: Check, collect: IndustryFitCollector | None,
) -> Iterator[tuple[int, NDArray[np.intp]]]:
    """Decide eligibility on fitting rows alone and account for a model only after it returns."""
    for key in np.unique(fitting.industries):
        check()
        if key < 0:
            continue
        positions = np.flatnonzero(fitting.industries == key)
        reason = None
        if len(positions) < minimum_rows:
            reason = "study_industry_training_rows_insufficient"
        elif not _both_labels(fitting.labels[positions]):
            reason = "study_industry_single_class"
        else:
            yield int(key), positions
        if collect is not None:
            collect(int(key), positions, reason)


def _regime_groups(
    fitting: StudyMatrix, prediction: StudyMatrix, check: Check,
) -> Iterator[tuple[int, NDArray[np.intp]]]:
    for key in np.unique(prediction.regimes):
        check()
        positions = np.flatnonzero(fitting.regimes == key)
        if _both_labels(fitting.labels[positions]):
            yield int(key), positions


def _scores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix, check: Check, kronos: FrozenKronosMini | None,
    collect: _Collector | None,
    collect_industry: IndustryFitCollector | None,
    collect_rank: RankFitCollector | None,
) -> Scores:
    if profile == "v1" and algorithm != "logistic_experts":
        return _logistic(algorithm, fitting, prediction.features, prediction.dates, check, collect)
    industry_specific = UsesStudyIndustryModels(profile, strategy, algorithm)
    if profile == "v2" and strategy is Strategy.D25:
        from trader.training.infra.research.study_trees import D25TreeScores
        return D25TreeScores(algorithm, fitting, prediction, check, collect_industry)
    if algorithm == "logistic_experts":
        output = np.full(len(prediction.regimes), np.nan, dtype=np.float64)
        for key, selected in _regime_groups(fitting, prediction, check):
            focus = prediction.regimes == key
            subset = StudyMatrix(
                fitting.features[selected], fitting.labels[selected], fitting.returns_pct[selected],
                fitting.dates[selected], fitting.industries[selected], fitting.regimes[selected], fitting.factor_names,
            )
            part = _logistic(algorithm, subset, prediction.features[focus], prediction.dates[focus], check, collect)
            if not np.isfinite(part).all():
                raise StudyAlgorithmUnavailableError("study_scores_invalid")
            output[focus] = part
            del subset
        return output
    if profile == "v3" and algorithm != "rankglu":
        from trader.training.infra.research.study_trees import RankScores
        return RankScores(strategy, algorithm, fitting, early, prediction.features, check, collect_rank)
    if profile == "v2" and algorithm not in {"lightgbm", "lightgbm_recent", "catboost"}:
        from trader.training.infra.research.study_trees import TomorrowTreeScores
        return TomorrowTreeScores(algorithm, fitting, early, prediction, check)
    if profile == "v2":
        from trader.training.infra.research.study_trees import TreeScores
        return TreeScores(algorithm, fitting, prediction.features, check)
    try:
        from trader.training.infra.research.study_networks import NetworkScores
    except (ImportError, OSError) as exc:
        raise StudyAlgorithmUnavailableError("study_torch_unavailable") from exc
    industries = prediction.industries if industry_specific else None
    return NetworkScores(
        algorithm,
        fitting,
        prediction.features,
        prediction.regimes,
        prediction.dates,
        check,
        kronos,
        industries,
        collect_industry,
        prediction.sequences,
    )


def _day_slices(dates: NDArray[np.int32]) -> Iterator[slice]:
    start = 0
    for count in DailyGroups(dates):
        yield slice(start, start + count)
        start += count


def _cross_section(x: Scores, algorithm: str) -> None:
    if algorithm == "logistic_daily_percentile":
        for column in range(x.shape[1]):
            x[:, column] = AverageRankPercentiles(tuple(float(value) for value in x[:, column]))
    else:
        spread = x.std(axis=0)
        x -= x.mean(axis=0)
        x /= np.where(spread > 1e-9, spread, 1.0)


def _settled_design(design: Scores, labels: NDArray[np.int8], check: Check) -> tuple[Scores, Scores]:
    """Compact the private design in place, keeping at most one extra batch of feature rows."""
    settled = labels >= 0
    if settled.all():
        return design, labels.astype(np.float64)
    cursor = 0
    for start in range(0, len(labels), LOGISTIC_BATCH_ROWS):
        check()
        rows = slice(start, start + LOGISTIC_BATCH_ROWS)
        count = int(np.count_nonzero(settled[rows]))
        design[cursor:cursor + count] = design[rows][settled[rows]]
        cursor += count
    return design[:cursor], labels[settled].astype(np.float64)


def _logistic(
    algorithm: str, fitting: StudyMatrix, prediction: Features,
    prediction_dates: NDArray[np.int32], check: Check, collect: _Collector | None,
) -> Scores:
    width = fitting.features.shape[1]
    offset = width - len(fitting.factor_names)
    columns = tuple(
        (offset + fitting.factor_names.index(left), offset + fitting.factor_names.index(right))
        for left, right in INTERACTION_PAIRS
    ) if algorithm == "logistic_interactions" else ()

    def design(rows: Features) -> Scores:
        x = np.empty((len(rows), width + len(columns)), dtype=np.float64)
        x[:, :width] = rows
        for index, (left, right) in enumerate(columns, width):
            np.multiply(x[:, left], x[:, right], out=x[:, index])
        return x

    daily = algorithm in DAILY_LOGISTIC_ALGORITHMS
    x = design(fitting.features)
    if daily:
        for rows in _day_slices(fitting.dates):
            check()
            if not np.any(fitting.labels[rows] >= 0):
                raise StudyAlgorithmUnavailableError("study_required_date_without_model_rows")
            _cross_section(x[rows], algorithm)
    means, scales = x.mean(axis=0), x.std(axis=0)
    scales[scales < 1e-9] = 1
    x -= means
    x /= scales
    # Future label availability must not affect either the daily transform or the fitting-period scale.
    if daily:
        x, y = _settled_design(x, fitting.labels, check)
    else:
        y = fitting.labels.astype(np.float64)
    if algorithm == "elastic_net":
        intercept, weights = _elastic_net(x, y, check)
    else:
        intercept, weights = FitBinaryLogistic(x, y, 10.0, check)
    if collect is not None:
        regime = int(fitting.regimes[0]) if algorithm == "logistic_experts" else None
        collect(StudyCoefficients(regime, tuple(float(weight) for weight in weights)))
    output = np.empty(len(prediction), dtype=np.float64)
    batches = _day_slices(prediction_dates) if daily else (
        slice(start, start + LOGISTIC_BATCH_ROWS) for start in range(0, len(output), LOGISTIC_BATCH_ROWS)
    )
    for rows in batches:
        check()
        values = design(prediction[rows])
        if daily:
            _cross_section(values, algorithm)
        output[rows] = (values - means) / scales @ weights + intercept
    return output


def _elastic_net(x: Scores, y: Scores, check: Check) -> tuple[float, Scores]:
    """Proximal gradient on logistic loss with equal L1 and L2 penalties and an unpenalized intercept."""
    intercept = float(np.log(y.mean() / (1 - y.mean())))
    weights = np.zeros(x.shape[1], dtype=np.float64)
    step = 1 / (0.25 * (len(y) + float(np.linalg.eigvalsh(x.T @ x)[-1])) + 5.0)
    for _ in range(100):
        check()
        residual = np.exp(-np.logaddexp(0, -(x @ weights + intercept))) - y
        shift = step * float(residual.sum())
        proposal = weights - step * (x.T @ residual + 5 * weights)
        updated = np.sign(proposal) * np.maximum(np.abs(proposal) - step * 5, 0)
        intercept -= shift
        delta = float(np.max(np.abs(updated - weights)))
        weights = updated
        if max(abs(shift), delta) < 1e-7:
            break
    return intercept, weights


def DailyGroups(dates: NDArray[np.int32]) -> tuple[int, ...]:
    return tuple(int(value) for value in np.unique(dates, return_counts=True)[1])


def TomorrowAuxiliaryTargets(fitting: StudyMatrix) -> tuple[NDArray[np.int8], NDArray[np.int8], NDArray[np.int8], Scores]:
    """The excess target uses the same-day eligible fitting universe mean as a market proxy."""
    gains = fitting.returns_pct
    if not np.isfinite(gains).all():
        raise StudyAlgorithmUnavailableError("study_auxiliary_returns_missing")
    groups = DailyGroups(fitting.dates)
    starts = np.cumsum((0, *groups[:-1]))
    means = np.add.reduceat(gains.astype(np.float64), starts) / groups
    return (
        (gains >= 3).astype(np.int8), (gains >= 8).astype(np.int8), (gains <= -5).astype(np.int8),
        gains.astype(np.float64) - np.repeat(means, groups),
    )
