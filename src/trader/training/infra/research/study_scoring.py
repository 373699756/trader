"""Validate a study candidate and load only the requested scoring backend."""

from __future__ import annotations

import numpy as np
from threadpoolctl import threadpool_limits

from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.study_schedule import INTERACTION_FACTORS
from trader.training.infra.research.study_algorithms import (
    Check,
    CoefficientCollector,
    FrozenKronosMini,
    IndustryFitCollector,
    RankFitCollector,
    Scores,
    StudyAlgorithms,
    StudyAlgorithmUnavailableError,
    StudyLogisticScores,
    StudyMatrix,
    StudyRegimeGroups,
    UsesStudyIndustryModels,
    ValidateStudySplits,
)


def FitStudyScores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix,
    *, check: Check, kronos: FrozenKronosMini | None = None,
    collect_coefficients: CoefficientCollector | None = None,
    collect_industry: IndustryFitCollector | None = None,
    collect_rank: RankFitCollector | None = None,
) -> Scores:
    """Return uncalibrated logits or rank scores in original row order. Missing coverage stays NaN."""
    check()
    if algorithm not in StudyAlgorithms(profile, strategy):
        raise StudyAlgorithmUnavailableError("study_algorithm_invalid")
    ValidateStudySplits(profile, strategy, algorithm, fitting, early, prediction, check)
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


def _scores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix, check: Check, kronos: FrozenKronosMini | None,
    collect: CoefficientCollector | None,
    collect_industry: IndustryFitCollector | None,
    collect_rank: RankFitCollector | None,
) -> Scores:
    if profile == "v1" and algorithm != "logistic_experts":
        return StudyLogisticScores(algorithm, fitting, prediction.features, prediction.dates, check, collect)
    industry_specific = UsesStudyIndustryModels(profile, strategy, algorithm)
    if profile == "v2" and strategy is Strategy.D25:
        from trader.training.infra.research.study_trees import D25TreeScores
        return D25TreeScores(algorithm, fitting, prediction, check, collect_industry)
    if algorithm == "logistic_experts":
        output = np.full(len(prediction.regimes), np.nan, dtype=np.float64)
        for key, selected in StudyRegimeGroups(fitting, prediction, check):
            focus = prediction.regimes == key
            subset = StudyMatrix(
                fitting.features[selected], fitting.labels[selected], fitting.returns_pct[selected],
                fitting.dates[selected], fitting.industries[selected], fitting.regimes[selected], fitting.factor_names,
            )
            part = StudyLogisticScores(algorithm, subset, prediction.features[focus], prediction.dates[focus], check, collect)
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
