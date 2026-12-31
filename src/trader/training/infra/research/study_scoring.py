"""Validate a study candidate and load only the requested scoring backend."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from threadpoolctl import threadpool_limits

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.parser import ProfileMapping
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.outcomes.prediction_target import ProfilePredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan, ResearchSettings
from trader.training.domain.evaluation.study_schedule import INTERACTION_FACTORS
from trader.training.domain.v1.learned_rank import V1TrainingSettings
from trader.training.infra.fitting_settings import LightGBMFittingParameters, ParseIndustryFittingSettings
from trader.training.infra.learned_rank_settings import ParseV1TrainingSettings
from trader.training.infra.research.study_algorithms import (
    RETURN_RANK_ALGORITHMS,
    Check,
    CoefficientCollector,
    IndustryFitCollector,
    RankFitCollector,
    Scores,
    StudyAlgorithms,
    StudyAlgorithmUnavailableError,
    StudyLogisticScores,
    StudyMatrix,
    StudyRegimeGroups,
    StudyReturnRows,
    ValidateStudySplits,
)
from trader.training.infra.resource_settings import ReadTrainingConfiguration


@dataclass(frozen=True, slots=True)
class StudyFittingSettings:
    research: ResearchSettings
    v1: V1TrainingSettings
    v2: LightGBMFittingParameters
    v3_tomorrow: LightGBMFittingParameters
    v3_d25: LightGBMFittingParameters
    v3_targets: ProfilePredictionTargets

    def rank_tree(self, strategy: Strategy) -> LightGBMFittingParameters:
        if strategy is Strategy.TOMORROW:
            return self.v3_tomorrow
        if strategy is Strategy.D25:
            return self.v3_d25
        raise ValueError("study_rank_strategy_invalid")

    def rank_edges(self, strategy: Strategy) -> tuple[float, ...]:
        if strategy is Strategy.TOMORROW:
            return self.research.tomorrow_rank_bounds.edges(self.v3_targets.tomorrow.threshold_bps)
        if strategy is Strategy.D25:
            return self.research.d25_rank_bounds.edges(self.v3_targets.d25.threshold_bps)
        raise ValueError("study_rank_strategy_invalid")


def LoadStudyFittingSettings(project_root: Path, plan: ResearchExecutionPlan) -> StudyFittingSettings:
    """Use the native model settings. The strategy-specific fit windows belong to the study plan."""
    profiles = ReadTrainingConfiguration(project_root / "config" / "training.json")["profiles"]
    if CanonicalDigest(profiles) != plan.training_profiles_hash:
        raise ValueError("study_fitting_configuration_changed")
    v1 = ParseV1TrainingSettings(ProfileMapping(profiles, "v1", "training.profiles"))
    _, v2, _ = ParseIndustryFittingSettings(
        ProfileMapping(profiles, "v2", "training.profiles"), "v2", strategy=Strategy.D25,
    )
    if not isinstance(v2, LightGBMFittingParameters) or v2.minimum_industry_training_rows is None:
        raise ValueError("study_fitting_settings_invalid")
    v3 = ProfileMapping(profiles, "v3", "training.profiles")

    def parse_ranker(strategy: Strategy) -> LightGBMFittingParameters:
        _, tree, _ = ParseIndustryFittingSettings(v3, "v3", strategy=strategy)
        if not isinstance(tree, LightGBMFittingParameters) or tree.early_stopping_rounds is None:
            raise ValueError("study_fitting_settings_invalid")
        return tree

    return StudyFittingSettings(
        plan.settings,
        v1,
        v2,
        v3_tomorrow=parse_ranker(Strategy.TOMORROW),
        v3_d25=parse_ranker(Strategy.D25),
        v3_targets=plan.prediction_targets.v3,
    )


def FitStudyScores(
    profile: ScoringProfileId, strategy: Strategy, algorithm: str,
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix,
    *, settings: StudyFittingSettings, check: Check,
    collect_coefficients: CoefficientCollector | None = None,
    collect_industry: IndustryFitCollector | None = None,
    collect_rank: RankFitCollector | None = None,
) -> Scores:
    """Return uncalibrated logits or rank scores in original row order. Missing coverage stays NaN."""
    check()
    if algorithm not in StudyAlgorithms(profile, strategy):
        raise StudyAlgorithmUnavailableError("study_algorithm_invalid")
    if algorithm in RETURN_RANK_ALGORITHMS:
        fitting = StudyReturnRows(fitting)
        early = StudyReturnRows(early)
    ValidateStudySplits(strategy, algorithm, fitting, early, prediction, check)
    if algorithm == "logistic_interactions":
        base = TOMORROW_FEATURE_NAMES if strategy is Strategy.TOMORROW else LEARNED_RANK_FEATURE_IDS
        if (
            fitting.features.shape[1] != len(base) + len(fitting.factor_names)
            or not set(INTERACTION_FACTORS).issubset(fitting.factor_names)
        ):
            raise StudyAlgorithmUnavailableError("study_interaction_columns_missing")
    try:
        with threadpool_limits(limits=1, user_api="blas"):
            scores = _scores(
                profile, strategy, algorithm, fitting, early, prediction, check, collect_coefficients,
                collect_industry, collect_rank, settings,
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
    fitting: StudyMatrix, early: StudyMatrix, prediction: StudyMatrix, check: Check,
    collect: CoefficientCollector | None,
    collect_industry: IndustryFitCollector | None,
    collect_rank: RankFitCollector | None,
    settings: StudyFittingSettings,
) -> Scores:
    if profile == "v1" and algorithm != "logistic_experts":
        return StudyLogisticScores(
            algorithm, fitting, prediction.features, prediction.dates, check, collect, settings.v1.l2_penalty,
        )
    if profile == "v2" and strategy is Strategy.D25:
        from trader.training.infra.research.study_trees import D25TreeScores
        return D25TreeScores(algorithm, fitting, prediction, check, collect_industry, tree=settings.v2)
    if algorithm == "logistic_experts":
        output = np.full(len(prediction.regimes), np.nan, dtype=np.float64)
        for key, selected in StudyRegimeGroups(fitting, prediction, check):
            focus = prediction.regimes == key
            subset = StudyMatrix(
                fitting.features[selected], fitting.labels[selected], fitting.returns_pct[selected],
                fitting.dates[selected], fitting.industries[selected], fitting.regimes[selected], fitting.factor_names,
            )
            part = StudyLogisticScores(
                algorithm, subset, prediction.features[focus], prediction.dates[focus], check, collect,
                settings.v1.l2_penalty,
            )
            if not np.isfinite(part).all():
                raise StudyAlgorithmUnavailableError("study_scores_invalid")
            output[focus] = part
            del subset
        return output
    if profile == "v3" and algorithm != "rankglu":
        from trader.training.infra.research.study_trees import RankScores
        return RankScores(
            algorithm, fitting, early, prediction.features, check, collect_rank, tree=settings.rank_tree(strategy),
            edges=settings.rank_edges(strategy) if algorithm == "lambdarank_graded" else (),
        )
    if profile == "v2" and algorithm not in {"lightgbm", "lightgbm_recent", "catboost"}:
        from trader.training.infra.research.study_trees import TomorrowTreeScores
        return TomorrowTreeScores(
            algorithm, fitting, early, prediction, check, tree=settings.v2, l2_penalty=settings.v1.l2_penalty,
        )
    if profile == "v2":
        from trader.training.infra.research.study_trees import TreeScores
        return TreeScores(algorithm, fitting, prediction.features, check, tree=settings.v2)
    try:
        from trader.training.infra.research.study_networks import RankGLUScores
    except (ImportError, OSError) as exc:
        raise StudyAlgorithmUnavailableError("study_torch_unavailable") from exc
    return RankGLUScores(fitting, prediction.features, check)
