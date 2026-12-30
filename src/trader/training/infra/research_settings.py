"""Strict pre-registered research settings kept outside production scoring."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.parser import (
    Boolean,
    Integer,
    Number,
    ProfileMapping,
    ReadJsonObject,
    RequireExactKeys,
    RequireMapping,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES
from trader.recommendation.domain.selection.execution_cost import ExecutionCostScenario
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.domain.evaluation.research_plan import (
    RankBounds,
    ResearchExecutionPlan,
    ResearchSettings,
    StudyBaseline,
)
from trader.training.domain.evaluation.selection_experiment import SELECTION_ABLATION_ARMS, SELECTION_COST_BPS
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.infra.fitting_settings import ParseIndustryFittingSettings
from trader.training.infra.learned_rank_settings import ParseV1TrainingSettings
from trader.training.infra.resource_settings import ReadTrainingConfiguration
from trader.training.infra.training_settings import LoadD25TrainingSettings, LoadV2D25HistorySessions


def _study_trials(raw: object, profile: ScoringProfileId) -> tuple[str, ...]:
    if not isinstance(raw, list) or len(raw) != len(DEFAULT_PROFILES):
        raise ValueError("daily_study.default_trials must define the available fitting profiles")
    values = ProfileMapping(raw, profile, "daily_study.default_trials")
    RequireExactKeys(values, {"trials"}, f"daily_study.default_trials.{profile}")
    trials = values.get("trials")
    if not isinstance(trials, list) or any(not isinstance(key, str) or not key for key in trials):
        raise ValueError("daily_study.default_trials must contain named trials")
    return tuple(trials)


def _sequence_study(raw: Mapping[str, object]) -> SequenceReturnSettings:
    RequireExactKeys(
        raw, {
            "fit_sessions", "steps", "hidden_size", "batch_size", "epochs", "learning_rate", "seed",
            "factors", "compare_local",
        },
        "sequence_study",
    )
    factors = raw.get("factors")
    if not isinstance(factors, list) or any(not isinstance(key, str) for key in factors):
        raise ValueError("sequence_study.factors must contain daily formula names")
    return SequenceReturnSettings(
        compare_local=Boolean(raw, "compare_local"),
        fit_sessions=Integer(raw, "fit_sessions", minimum=1),
        steps=Integer(raw, "steps", minimum=1),
        hidden_size=Integer(raw, "hidden_size", minimum=1),
        batch_size=Integer(raw, "batch_size", minimum=1),
        epochs=Integer(raw, "epochs", minimum=1),
        learning_rate=Number(raw, "learning_rate", minimum=0),
        seed=Integer(raw, "seed", minimum=0),
        factors=tuple(factors),
    )


def _rank_bounds(bounds: Mapping[str, object], strategy: str) -> RankBounds:
    raw = RequireMapping(bounds, strategy)
    RequireExactKeys(raw, {"loss", "intermediate", "upper"}, f"daily_study.rank_bounds_pct.{strategy}")
    return RankBounds(Number(raw, "loss"), Number(raw, "intermediate"), Number(raw, "upper"))


def LoadResearchSettings(config_dir: Path) -> ResearchSettings:
    document = ReadJsonObject(config_dir / "research.json")
    RequireExactKeys(
        document,
        {
            "terminal_holdout_sessions",
            "sequence_study",
            "daily_study",
            "embargo_sessions",
            "fit_date_candidates",
            "ablation_arms",
            "deepseek_comparison_arms",
        },
        "research",
    )
    study = RequireMapping(document, "daily_study")
    RequireExactKeys(
        study, {
            "early_sessions", "calibration_sessions", "evaluation_sessions", "default_trials",
            "ridge_penalty", "rank_bounds_pct",
        },
        "daily_study",
    )
    bounds = RequireMapping(study, "rank_bounds_pct")
    RequireExactKeys(bounds, {"tomorrow", "d25"}, "daily_study.rank_bounds_pct")
    embargo = RequireMapping(document, "embargo_sessions")
    RequireExactKeys(embargo, {"tomorrow", "d25"}, "research.embargo_sessions")
    candidates = document.get("fit_date_candidates")
    if not isinstance(candidates, list) or len(candidates) != len(DEFAULT_PROFILES):
        raise ValueError("research.fit_date_candidates must define the available fitting profiles")

    def windows(profile: ScoringProfileId) -> tuple[int, ...]:
        values = ProfileMapping(candidates, profile, "research.fit_date_candidates")
        label = f"research.fit_date_candidates.{profile}"
        RequireExactKeys(values, {"dates"}, label)
        return _positive_integers(values.get("dates"), label)

    arms_raw = document.get("ablation_arms")
    if not isinstance(arms_raw, list) or tuple(arms_raw) != SELECTION_ABLATION_ARMS:
        raise ValueError("research.ablation_arms must match the full-population four-arm contract")
    deepseek_raw = document.get("deepseek_comparison_arms")
    deepseek_arms = ("local_only", "structured_facts_veto")
    if not isinstance(deepseek_raw, list) or tuple(deepseek_raw) != deepseek_arms:
        raise ValueError("research.deepseek_comparison_arms must match the structured-veto comparison")
    selection = RequireMapping(ReadJsonObject(config_dir / "selection.json"), "selection")
    thresholds = RequireMapping(selection, "thresholds")
    return ResearchSettings(
        terminal_holdout_sessions=Integer(document, "terminal_holdout_sessions", minimum=200),
        sequence_study=_sequence_study(RequireMapping(document, "sequence_study")),
        ridge_penalty=Number(study, "ridge_penalty", minimum=0),
        tomorrow_rank_bounds=_rank_bounds(bounds, "tomorrow"),
        d25_rank_bounds=_rank_bounds(bounds, "d25"),
        early_sessions=Integer(study, "early_sessions", minimum=1),
        calibration_sessions=Integer(study, "calibration_sessions", minimum=1),
        evaluation_sessions=Integer(study, "evaluation_sessions", minimum=1, maximum=366),
        default_trials=tuple((profile, _study_trials(study.get("default_trials"), profile)) for profile in DEFAULT_PROFILES),
        tomorrow_embargo_sessions=Integer(embargo, "tomorrow", minimum=5),
        d25_embargo_sessions=Integer(embargo, "d25", minimum=5),
        v1_fit_date_candidates=windows("v1"),
        v2_fit_date_candidates=windows("v2"),
        v3_fit_date_candidates=windows("v3"),
        tomorrow_action_threshold=Number(thresholds, "tomorrow"),
        d25_action_threshold=Number(thresholds, "d25"),
        ablation_arms=tuple(arms_raw),
        deepseek_comparison_arms=deepseek_arms,
    )


def _positive_integers(raw: object, label: str) -> tuple[int, ...]:
    if (
        not isinstance(raw, list)
        or any(not isinstance(item, int) or isinstance(item, bool) or item < 1 for item in raw)
        or raw != sorted(set(raw))
    ):
        raise ValueError(f"{label} must contain sorted unique positive integers")
    return tuple(raw)


def LoadEvaluationCostScenarios(config_dir: Path) -> tuple[ExecutionCostScenario, ...]:
    document = ReadJsonObject(config_dir / "cost.json")
    RequireExactKeys(
        document,
        {"evaluation_round_trip_bps"},
        "cost",
    )
    raw = document.get("evaluation_round_trip_bps")
    if raw != list(SELECTION_COST_BPS):
        raise ValueError("cost.evaluation_round_trip_bps must preserve the pre-registered 20/50/100bp scenarios")
    return tuple(ExecutionCostScenario(f"cost_{bps}bp", bps / 10_000) for bps in SELECTION_COST_BPS)


def LoadResearchPlan(config_dir: Path, strategy_config_path: Path) -> ResearchExecutionPlan:
    profiles = ReadTrainingConfiguration(config_dir / "training.json")["profiles"]
    baselines = []
    for profile in SCORING_PROFILE_IDS:
        values = ProfileMapping(profiles, profile, "training.profiles")
        if profile == "v1":
            tomorrow = d25 = ParseV1TrainingSettings(values).fit_dates
        else:
            tomorrow, _, _ = ParseIndustryFittingSettings(values, profile, strategy=Strategy.TOMORROW)
            d25, _, _ = ParseIndustryFittingSettings(values, profile, strategy=Strategy.D25)
        baselines.append(StudyBaseline(profile, tomorrow, d25))
    return ResearchExecutionPlan(
        settings=LoadResearchSettings(config_dir),
        cost_scenarios=LoadEvaluationCostScenarios(config_dir),
        prediction_targets=LoadPredictionTargets(strategy_config_path),
        v2_history_sessions=LoadV2D25HistorySessions(config_dir),
        v3_history_sessions=LoadD25TrainingSettings(config_dir.parent, "v3").history_sessions,
        study_baselines=tuple(baselines),
        training_profiles_hash=CanonicalDigest(profiles),
    )


__all__ = [
    "LoadResearchSettings",
    "LoadEvaluationCostScenarios",
    "LoadResearchPlan",
]
