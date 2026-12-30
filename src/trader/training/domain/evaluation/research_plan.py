"""Immutable research parameters consumed before any evaluation rows are read."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.outcomes.prediction_target import PredictionTargets
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES
from trader.recommendation.domain.selection.execution_cost import ExecutionCostScenario
from trader.training.domain.evaluation.research_registration import ResearchNotReadyError
from trader.training.domain.evaluation.selection_experiment import (
    SELECTION_ABLATION_ARMS,
    SELECTION_COST_BPS,
    PairedSelectionSpecification,
)
from trader.training.domain.evaluation.sequence_plan import SequenceReturnSettings
from trader.training.domain.evaluation.terminal_holdout import TerminalHoldoutParentState, TerminalStrategy


@dataclass(frozen=True)
class StudyBaseline:
    profile: ScoringProfileId
    tomorrow: int
    d25: int


@dataclass(frozen=True)
class RankBounds:
    """Non-target edges in percentage points. Zero and the profile's own target complete the grades."""

    loss: float
    intermediate: float
    upper: float

    def __post_init__(self) -> None:
        if not (
            isfinite(self.loss) and isfinite(self.upper)
            and self.loss < 0 < self.intermediate < self.upper
        ):
            raise ValueError("study_rank_bounds_invalid")

    def edges(self, target_bps: int) -> tuple[float, ...]:
        threshold = target_bps / 100
        if not self.intermediate < threshold < self.upper:
            raise ValueError("study_rank_target_outside_bounds")
        return self.loss, 0.0, self.intermediate, threshold, self.upper


@dataclass(frozen=True)
class ResearchSettings:
    terminal_holdout_sessions: int
    sequence_study: SequenceReturnSettings
    ridge_penalty: float
    tomorrow_rank_bounds: RankBounds
    d25_rank_bounds: RankBounds
    early_sessions: int
    calibration_sessions: int
    evaluation_sessions: int
    default_trials: tuple[tuple[ScoringProfileId, tuple[str, ...]], ...]
    tomorrow_embargo_sessions: int
    d25_embargo_sessions: int
    v2_fit_date_candidates: tuple[int, ...]
    v3_fit_date_candidates: tuple[int, ...]
    v1_fit_date_candidates: tuple[int, ...]
    tomorrow_action_threshold: float
    d25_action_threshold: float
    ablation_arms: tuple[str, ...]
    deepseek_comparison_arms: tuple[str, str]

    def __post_init__(self) -> None:
        if (
            not isfinite(self.ridge_penalty) or self.ridge_penalty <= 0
            or tuple(profile for profile, _ in self.default_trials) != DEFAULT_PROFILES
            or any(not keys or len(keys) > 3 or len(set(keys)) != len(keys) for _, keys in self.default_trials)
            or any(type(count) is not int or count < 1 for count in (
                self.early_sessions, self.calibration_sessions, self.evaluation_sessions,
            ))
        ):
            raise ValueError("invalid daily study settings")
        if (
            type(self.terminal_holdout_sessions) is not int or self.terminal_holdout_sessions < 200
            or type(self.tomorrow_embargo_sessions) is not int or self.tomorrow_embargo_sessions < 5
            or type(self.d25_embargo_sessions) is not int or self.d25_embargo_sessions < 5
            or self.ablation_arms != SELECTION_ABLATION_ARMS
            or self.deepseek_comparison_arms != ("local_only", "structured_facts_veto")
        ):
            raise ValueError("research parameters do not meet the preregistered constraints")
        for candidates in (self.v1_fit_date_candidates, self.v2_fit_date_candidates, self.v3_fit_date_candidates):
            if (
                candidates != tuple(sorted(set(candidates))) or len(candidates) > 3
                or any(type(value) is not int or value < 1 for value in candidates)
            ):
                raise ValueError("research fit dates must be sorted unique positive counts")
        if any(not 0 <= value <= 100 for value in (self.tomorrow_action_threshold, self.d25_action_threshold)):
            raise ValueError("research action thresholds invalid")

    def candidates_for(self, profile_id: ScoringProfileId) -> tuple[int, ...]:
        if profile_id == "v1":
            return self.v1_fit_date_candidates
        if profile_id == "v2":
            return self.v2_fit_date_candidates
        if profile_id == "v3":
            return self.v3_fit_date_candidates
        if profile_id == "v5":
            return ()
        raise ValueError("research_profile_invalid")


@dataclass(frozen=True)
class ResearchExecutionPlan:
    settings: ResearchSettings
    cost_scenarios: tuple[ExecutionCostScenario, ...]
    prediction_targets: PredictionTargets
    v2_history_sessions: int
    v3_history_sessions: int
    study_baselines: tuple[StudyBaseline, ...]
    training_profiles_hash: str

    def study_windows(self, profile: ScoringProfileId, strategy: Strategy) -> tuple[int, ...]:
        """Put the configured control first, keeping explicit research alternatives separate."""
        baseline = next(item for item in self.study_baselines if item.profile == profile)
        window = baseline.tomorrow if strategy is Strategy.TOMORROW else baseline.d25
        return (window, *(size for size in self.settings.candidates_for(profile) if size != window))

    def __post_init__(self) -> None:
        if tuple(item.profile for item in self.study_baselines) != SCORING_PROFILE_IDS:
            raise ValueError("study_baselines_invalid")
        expected = tuple(ExecutionCostScenario(f"cost_{bps}bp", bps / 10_000) for bps in SELECTION_COST_BPS)
        if self.cost_scenarios != expected:
            raise ValueError("research costs must preserve the preregistered scenarios")

    @property
    def configuration_hash(self) -> str:
        return CanonicalDigest(self.settings)

    @property
    def cost_reference_hash(self) -> str:
        return CanonicalDigest(self.cost_scenarios)

    @property
    def content_hash(self) -> str:
        return CanonicalDigest(self)

    def validate_selection(self, specification: PairedSelectionSpecification) -> None:
        settings, split = self.settings, specification.date_split
        embargo = settings.tomorrow_embargo_sessions if specification.strategy == "tomorrow" else settings.d25_embargo_sessions
        candidates = settings.candidates_for(specification.profile_id)
        if not candidates:
            raise ResearchNotReadyError("research_candidates_unregistered")
        if specification.registration is None:
            raise ResearchNotReadyError("research_candidate_registration_missing")
        if specification.registration.prediction_target != self.prediction_targets.for_profile(
            specification.profile_id, Strategy(specification.strategy),
        ):
            raise ValueError("selection_prediction_target_differs_from_configuration")
        registered_dates = tuple(item.value for item in specification.registration.parameters if item.name == "fit_dates")
        if (
            specification.configuration_hash != self.configuration_hash
            or specification.production_action_threshold != (
                settings.tomorrow_action_threshold if specification.strategy == "tomorrow" else settings.d25_action_threshold
            )
            or specification.cost_reference_hash != self.cost_reference_hash
            or len(split.training_dates) not in candidates
            or registered_dates != (len(split.training_dates),)
            or len(split.development_confirmation_embargo_dates) < embargo
            or len(split.confirmation_holdout_embargo_dates) < embargo
            or len(split.terminal_holdout_dates) < settings.terminal_holdout_sessions
        ):
            raise ValueError("selection evidence does not match the configured research plan")

    def validate_terminal_parent(self, strategy: TerminalStrategy, parent: TerminalHoldoutParentState) -> None:
        split = parent.date_split
        embargo = (
            self.settings.tomorrow_embargo_sessions if strategy == "tomorrow"
            else self.settings.d25_embargo_sessions
        )
        if (
            split is None or split.terminal_holdout_opened or split.production_authority
            or len(split.development_confirmation_embargo_dates) < embargo
            or len(split.confirmation_holdout_embargo_dates) < embargo
            or len(split.terminal_holdout_dates) < self.settings.terminal_holdout_sessions
        ):
            raise ValueError("terminal parent has no valid sealed research date split")
        if parent.profile_id is None or parent.profile_id not in SCORING_PROFILE_IDS or parent.registration is None:
            raise ResearchNotReadyError("terminal_profile_registration_missing")
        if not self.settings.candidates_for(parent.profile_id):
            raise ResearchNotReadyError("research_candidates_unregistered")
        registered_dates = tuple(item.value for item in parent.registration.parameters if item.name == "fit_dates")
        if len(split.training_dates) not in self.settings.candidates_for(parent.profile_id) or registered_dates != (len(split.training_dates),):
            raise ValueError("terminal_fit_dates_differ_from_registration")
        if parent.registration.profile_id != parent.profile_id or parent.registration.strategy != strategy:
            raise ValueError("terminal_profile_registration_mismatch")
        if parent.registration.prediction_target != self.prediction_targets.for_profile(parent.profile_id, Strategy(strategy)):
            raise ValueError("terminal_prediction_target_differs_from_configuration")
