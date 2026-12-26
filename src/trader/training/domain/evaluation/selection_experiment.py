"""Strictly paired, production-isolated candidate and selection experiments."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Literal, Protocol, TypeVar

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.evidence.pipeline import PIPELINE_STAGE_ORDER
from trader.recommendation.domain.market.factors import RoundScore
from trader.recommendation.domain.scoring.profile_identity import (
    D25ScoreScale,
    LEARNED_RANK_SCORE_SCALE,
    MODEL_RANK_SCORE_SCALES,
    SCORING_PROFILE_IDS,
    TOMORROW_PROBABILITY_SCORE_SCALE,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.domain.evaluation.research_registration import (
    CandidateResearchRegistration,
    IsSevereLoss,
    ResearchNotReadyError,
    ValidateDailyModelRanks,
    ValidateResearchBoard,
)
from trader.training.domain.evaluation.baseline import PopulationSpearman
from trader.training.domain.evaluation.constrained_oracle import (
    ConstrainedOracle,
    ConstrainedOracleCandidate,
    ConstrainedOraclePolicy,
)
from trader.training.domain.evaluation.point_in_time_dataset import PointInTimeDateSplit

SelectionStrategy = Literal["tomorrow", "d25"]
SelectionArm = Literal["production_control", "production_chain", "rule_only", "rule_model_gate", "profile_model_utility", "pooled_model_utility"]
SelectionMode = Literal["fixed_score_top6", "model_gate_then_fixed_top6"]
PooledModelFamily = Literal["ridge", "lightgbm"]
SelectionTarget = Literal["tomorrow", "mean_t2_t5", "fixed_t5", "predefined_exit", "multi_horizon"]
SelectionEvidenceTarget = Literal["t1", "t2", "t3", "t4", "t5", "predefined_exit"]
SelectionExperimentStatus = Literal["historical_data_insufficient", "historical_experiment_completed"]

SELECTION_ABLATION_ARMS: tuple[SelectionArm, ...] = (
    "rule_only",
    "rule_model_gate",
    "profile_model_utility",
    "pooled_model_utility",
)
_PRODUCTION_ARMS: tuple[SelectionArm, ...] = ("production_control", "production_chain")
SELECTION_ARMS: tuple[SelectionArm, ...] = (*_PRODUCTION_ARMS, *SELECTION_ABLATION_ARMS)
SELECTION_MODES: tuple[SelectionMode, ...] = ("fixed_score_top6", "model_gate_then_fixed_top6")
SELECTION_RESEARCH_IDENTITY = "eleven_layer_full_population"
SELECTION_PORTFOLIO_POLICY = ConstrainedOraclePolicy(6, 4, None)
D25_SELECTION_TARGETS: tuple[SelectionTarget, ...] = (
    "mean_t2_t5",
    "fixed_t5",
    "predefined_exit",
    "multi_horizon",
)
SELECTION_COST_BPS = (20, 50, 100)
_BOARDS = {"main", "chinext", "star"}
_HASH = re.compile(r"^[0-9a-f]{64}$")
_MODEL_ID = re.compile(r"^[a-z0-9_]{1,96}$")
_REASON = re.compile(r"^[a-z0-9_]{1,96}$")
_D25_HORIZONS: tuple[Literal["t2", "t3", "t4", "t5"], ...] = ("t2", "t3", "t4", "t5")


@dataclass(frozen=True)
class TomorrowAblationPredictions:
    """Return estimates restricted to the independent T+1 ablations."""

    profile_prediction_pre_cost: float
    pooled_ridge_prediction_pre_cost: float
    pooled_lightgbm_prediction_pre_cost: float

    def __post_init__(self) -> None:
        values = (
            self.profile_prediction_pre_cost,
            self.pooled_ridge_prediction_pre_cost,
            self.pooled_lightgbm_prediction_pre_cost,
        )
        if any(not math.isfinite(value) for value in values):
            raise ValueError("Tomorrow ablation predictions must be finite")


@dataclass(frozen=True)
class SelectionTargetEvidence:
    """Matured outcome for one preregistered realizable target."""

    target: SelectionEvidenceTarget
    actual_pre_cost_excess_return: float
    exit_untradable: bool
    tomorrow_ablation: TomorrowAblationPredictions | None = None

    def __post_init__(self) -> None:
        if self.target not in {"t1", "t2", "t3", "t4", "t5", "predefined_exit"}:
            raise ValueError("selection target evidence target is invalid")
        if (self.tomorrow_ablation is not None) != (self.target == "t1"):
            raise ValueError("only Tomorrow requires T+1 ablation predictions")
        if not math.isfinite(self.actual_pre_cost_excess_return):
            raise ValueError("selection target evidence values must be finite")


@dataclass(frozen=True)
class ProductionSelectionEvidence:
    """Point-in-time inputs from one candidate or control production decision."""

    eligible: bool
    target_probability: float | None
    ranking_score: float | None
    event_rank_model_hash: str | None = None
    event_rank_raw: float | None = None

    def __post_init__(self) -> None:
        if type(self.eligible) is not bool:
            raise ValueError("production eligibility must be explicit")
        probability = self.target_probability
        ranking = self.ranking_score
        if probability is not None and (isinstance(probability, bool) or not 0.0 <= probability <= 1.0):
            raise ValueError("production target probability must be within [0,1]")
        if ranking is not None and (
            isinstance(ranking, bool) or not 0.0 <= ranking <= 100.0 or ranking != RoundScore(ranking)
        ):
            raise ValueError("production model rank must be a two-decimal percentage")


@dataclass(frozen=True)
class PairedSelectionRow:
    """One immutable point-in-time row shared unchanged by every experiment arm."""

    trade_date: date
    code: str
    board: Literal["main", "chinext", "star"]
    industry: str
    parent_row_hash: str
    rule_score: float
    estimated_round_trip_cost: float
    risk_eligible: bool
    action_eligible: bool
    capacity_sufficient: bool
    execution_capacity: float
    severe_loss: bool
    mae_atr20: float
    target_evidence: tuple[SelectionTargetEvidence, ...]
    point_in_time_parity: bool
    local_hard_veto: bool = field(kw_only=True)
    profile_production: ProductionSelectionEvidence = field(kw_only=True)
    control_production: ProductionSelectionEvidence = field(kw_only=True)

    def __post_init__(self) -> None:
        evidence = tuple(self.target_evidence)
        if (
            len(self.code) != 6
            or not self.code.isdigit()
            or self.board not in _BOARDS
            or not self.industry.strip()
            or _HASH.fullmatch(self.parent_row_hash) is None
        ):
            raise ValueError("paired selection row identity is invalid")
        if any(
            isinstance(value, bool) or not math.isfinite(value)
            for value in (self.rule_score, self.estimated_round_trip_cost, self.execution_capacity, self.mae_atr20)
        ):
            raise ValueError("paired selection row values must be finite")
        if self.estimated_round_trip_cost < 0.0 or self.execution_capacity < 0.0 or self.mae_atr20 > 0.0:
            raise ValueError("paired selection cost, capacity or MAE is invalid")
        if not 0.0 <= self.rule_score <= 100.0:
            raise ValueError("paired selection rule score must be the risk-adjusted local score")
        if any(type(flag) is not bool for flag in (
            self.local_hard_veto, self.risk_eligible, self.action_eligible, self.capacity_sufficient,
            self.point_in_time_parity, self.severe_loss,
        )):
            raise ValueError("paired selection gates must be explicit")
        targets = tuple(item.target for item in evidence)
        if len(set(targets)) != len(targets):
            raise ValueError("paired selection target evidence must be unique")
        object.__setattr__(self, "target_evidence", evidence)


@dataclass(frozen=True)
class TomorrowAblationModels:
    pooled_ridge_model_id: str
    pooled_ridge_model_hash: str
    pooled_lightgbm_model_id: str
    pooled_lightgbm_model_hash: str
    pooled_exposures: tuple[str, ...] = ("market", "board", "industry", "log_average_amount_20d")

    def __post_init__(self) -> None:
        if self.pooled_exposures != ("market", "board", "industry", "log_average_amount_20d"):
            raise ValueError("pooled selection models require market, board, industry and liquidity exposures")


@dataclass(frozen=True)
class PairedSelectionSpecification:
    """Frozen experiment grid created before any evaluation outcome is read."""

    strategy: SelectionStrategy
    dataset_hash: str
    dataset_manifest_hash: str
    candidate_recall_hash: str
    profile_model_id: str
    profile_model_hash: str
    research_dates: tuple[date, ...]
    predefined_exit_identity: str
    profile_id: ScoringProfileId
    date_split: PointInTimeDateSplit
    partition: Literal["calibration", "confirmation"]
    configuration_hash: str
    cost_reference_hash: str
    bootstrap_master_seed: int
    registration: CandidateResearchRegistration | None = field(kw_only=True)
    production_action_threshold: float = field(kw_only=True)
    tomorrow_ablation: TomorrowAblationModels | None = None
    selection_modes: tuple[SelectionMode, ...] = SELECTION_MODES
    cost_bps: tuple[int, int, int] = SELECTION_COST_BPS
    top_k: int = SELECTION_PORTFOLIO_POLICY.top_k
    maximum_board_count: int = SELECTION_PORTFOLIO_POLICY.max_per_board
    terminal_holdout_opened: bool = False
    production_authority: bool = False
    research_identity: str = field(init=False, default=SELECTION_RESEARCH_IDENTITY)
    pipeline_stages: tuple[str, ...] = field(init=False, default=PIPELINE_STAGE_ORDER)
    bootstrap_block_days: int = field(init=False)
    bootstrap_repetitions: int = field(init=False, default=10_000)
    partition_hash: str = field(init=False)
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        dates = tuple(sorted(set(self.research_dates)))
        model_ids: tuple[str, ...] = (self.profile_model_id,)
        model_hashes: tuple[str, ...] = (self.profile_model_hash,)
        pooled = self.tomorrow_ablation
        if (pooled is not None) != (self.strategy == "tomorrow"):
            raise ValueError("only Tomorrow requires pooled ablation models")
        if pooled is not None:
            model_ids += (pooled.pooled_ridge_model_id, pooled.pooled_lightgbm_model_id)
            model_hashes += (pooled.pooled_ridge_model_hash, pooled.pooled_lightgbm_model_hash)
        hashes = (
            self.dataset_hash,
            self.dataset_manifest_hash,
            self.candidate_recall_hash,
            *model_hashes,
            self.configuration_hash,
            self.cost_reference_hash,
        )
        if self.strategy not in {"tomorrow", "d25"} or any(_HASH.fullmatch(value) is None for value in hashes):
            raise ValueError("paired selection specification identity is invalid")
        if any(_MODEL_ID.fullmatch(value) is None for value in model_ids) or not dates:
            raise ValueError("paired selection model identity or date set is invalid")
        if len(set(model_ids)) != len(model_ids) or len(set(model_hashes)) != len(model_hashes):
            raise ValueError("paired selection models must have distinct identities")
        if self.profile_id not in SCORING_PROFILE_IDS or self.partition not in {"calibration", "confirmation"}:
            raise ValueError("selection research requires a profile and a development or confirmation partition")
        if self.registration is not None:
            if self.registration.profile_id != self.profile_id or self.registration.strategy != self.strategy:
                raise ValueError("selection registration profile/strategy mismatch")
            if self.registration.candidate_components[0].model_hash != self.profile_model_hash:
                raise ValueError("selection registration model mismatch")
        if not math.isfinite(self.production_action_threshold) or not 0 <= self.production_action_threshold <= 100:
            raise ValueError("selection production action threshold invalid")
        object.__setattr__(self, "production_action_threshold", float(self.production_action_threshold))
        partition_dates = (
            self.date_split.calibration_dates if self.partition == "calibration" else self.date_split.confirmation_dates
        )
        if dates != self.research_dates or dates != partition_dates or self.bootstrap_master_seed < 1:
            raise ValueError("selection research dates must exactly match the sealed partition")
        if self.date_split.terminal_holdout_opened or self.date_split.production_authority:
            raise ValueError("selection research cannot reuse an opened terminal partition")
        if self.strategy == "d25" and not self.predefined_exit_identity.strip():
            raise ValueError("D25 predefined exit identity is required")
        if self.selection_modes != SELECTION_MODES:
            raise ValueError("paired selection grid must use the preregistered modes")
        if self.cost_bps != SELECTION_COST_BPS or self.top_k != SELECTION_PORTFOLIO_POLICY.top_k:
            raise ValueError("paired selection costs and TopK are fixed")
        if self.maximum_board_count != SELECTION_PORTFOLIO_POLICY.max_per_board:
            raise ValueError("paired selection concentration constraints are fixed")
        if self.terminal_holdout_opened or self.production_authority:
            raise ValueError("paired selection research cannot open terminal data or authorize production")
        object.__setattr__(self, "research_dates", dates)
        object.__setattr__(self, "bootstrap_block_days", 5 if self.strategy == "tomorrow" else 10)
        object.__setattr__(
            self, "partition_hash", CanonicalDigest((self.date_split.content_hash, self.partition, dates))
        )
        registration_hash = self.registration.content_hash if self.registration is not None else None
        object.__setattr__(self, "content_hash", CanonicalDigest((self, registration_hash)))


@dataclass(frozen=True)
class SelectionExperimentVariant:
    arm: SelectionArm
    selection_mode: SelectionMode
    target: SelectionTarget
    pooled_model_family: PooledModelFamily | None
    profile_id: ScoringProfileId = field(kw_only=True)
    local_action_threshold: float = field(kw_only=True)

    def __post_init__(self) -> None:
        if self.arm not in SELECTION_ARMS:
            raise ValueError("selection experiment arm is invalid")
        if self.profile_id not in SCORING_PROFILE_IDS:
            raise ValueError("selection experiment profile is invalid")
        if not math.isfinite(self.local_action_threshold) or not 0 <= self.local_action_threshold <= 100:
            raise ValueError("selection action threshold invalid")
        if self.arm in _PRODUCTION_ARMS and self.selection_mode != "model_gate_then_fixed_top6":
            raise ValueError("production selection requires its original preselection model gate")
        if self.selection_mode not in SELECTION_MODES:
            raise ValueError("selection experiment mode is invalid")
        if (self.arm == "pooled_model_utility") != (self.pooled_model_family is not None):
            raise ValueError("pooled model family must be present only for the pooled arm")
        if self.pooled_model_family not in {None, "ridge", "lightgbm"}:
            raise ValueError("selection experiment pooled model family is invalid")

    @property
    def requires_removed_return_model(self) -> bool:
        return self.target != "tomorrow" and self.arm in {"profile_model_utility", "pooled_model_utility"}


def SelectionExperimentGrid(
    strategy: SelectionStrategy, profile_id: ScoringProfileId, local_action_threshold: float,
) -> tuple[SelectionExperimentVariant, ...]:
    """Keep the full preregistered family, including untestable D25 hypotheses for Holm."""
    targets: tuple[SelectionTarget, ...] = D25_SELECTION_TARGETS if strategy == "d25" else ("tomorrow",)
    variants: list[SelectionExperimentVariant] = []
    for target in targets:
        for production_arm in _PRODUCTION_ARMS:
            variants.append(SelectionExperimentVariant(
                production_arm, "model_gate_then_fixed_top6", target, None,
                profile_id=profile_id, local_action_threshold=local_action_threshold,
            ))
        for mode in SELECTION_MODES:
            for arm in SELECTION_ABLATION_ARMS:
                families: tuple[PooledModelFamily | None, ...] = (
                    ("ridge", "lightgbm") if arm == "pooled_model_utility" else (None,)
                )
                for family in families:
                    variants.append(SelectionExperimentVariant(
                        arm, mode, target, family, profile_id=profile_id, local_action_threshold=local_action_threshold,
                    ))
    return tuple(variants)


@dataclass(frozen=True)
class SelectionExperimentMetrics:
    evaluated_trade_dates: int
    population_rows: int
    selected_rows: int
    empty_portfolio_days: int
    mean_six_slot_net_excess_returns: tuple[float, float, float]
    paired_control_increments: tuple[float, float, float]
    rank_ic: float | None
    ndcg_at_6: float | None
    win_rate_20bp: float
    maximum_drawdown_20bp: float
    turnover: float
    severe_loss_rate: float | None
    mean_mae_atr20: float | None
    exit_untradable_rate: float | None
    mean_execution_capacity: float
    capacity_shortfall_rate: float | None
    selected_oracle_top6_recall: float
    horizon_mean_net_excess_returns_20bp: tuple[float, ...] = ()
    mean_selected_net_excess_returns: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        counts = (
            self.evaluated_trade_dates,
            self.population_rows,
            self.selected_rows,
            self.empty_portfolio_days,
        )
        if any(value < 0 for value in counts):
            raise ValueError("selection experiment counts cannot be negative")
        if (
            self.selected_rows > self.evaluated_trade_dates * 6
            or self.empty_portfolio_days > self.evaluated_trade_dates
        ):
            raise ValueError("selection experiment count relationships are invalid")
        if any(len(values) != 3 for values in (self.mean_six_slot_net_excess_returns, self.paired_control_increments)):
            raise ValueError("selection experiment requires 20bp, 50bp and 100bp metrics")
        values = (
            *self.mean_six_slot_net_excess_returns,
            *self.paired_control_increments,
            self.win_rate_20bp,
            self.maximum_drawdown_20bp,
            self.turnover,
            self.mean_execution_capacity,
            self.selected_oracle_top6_recall,
            *self.horizon_mean_net_excess_returns_20bp,
            *self.mean_selected_net_excess_returns,
        )
        optional = (
            self.rank_ic,
            self.ndcg_at_6,
            self.severe_loss_rate,
            self.mean_mae_atr20,
            self.exit_untradable_rate,
            self.capacity_shortfall_rate,
        )
        if any(not math.isfinite(value) for value in values) or any(
            value is not None and not math.isfinite(value) for value in optional
        ):
            raise ValueError("selection experiment metrics must be finite")
        rates = (
            self.win_rate_20bp,
            self.turnover,
            self.ndcg_at_6,
            self.severe_loss_rate,
            self.exit_untradable_rate,
            self.capacity_shortfall_rate,
            self.selected_oracle_top6_recall,
        )
        if any(value is not None and not 0.0 <= value <= 1.0 for value in rates):
            raise ValueError("selection experiment rates must be in [0, 1]")
        if self.mean_mae_atr20 is not None and self.mean_mae_atr20 > 0.0:
            raise ValueError("selection experiment MAE must be non-positive")
        if self.maximum_drawdown_20bp < 0.0 or self.mean_execution_capacity < 0.0:
            raise ValueError("selection experiment drawdown and capacity must be non-negative")


@dataclass(frozen=True)
class SelectionExperimentDay:
    trade_date: date
    fixed_codes: tuple[str, ...]
    selected_codes: tuple[str, ...]
    six_slot_net_excess_returns: tuple[float, float, float]
    selected_mean_net_excess_returns: tuple[float, ...]
    horizon_six_slot_returns: tuple[tuple[float, float, float], ...]

    def __post_init__(self) -> None:
        if (
            len(self.fixed_codes) > 6
            or len(set(self.fixed_codes)) != len(self.fixed_codes)
            or len(set(self.selected_codes)) != len(self.selected_codes)
            or not set(self.selected_codes).issubset(self.fixed_codes)
        ):
            raise ValueError("selection day must preserve fixed seats without refill")
        if len(self.six_slot_net_excess_returns) != 3 or len(self.horizon_six_slot_returns) not in {1, 4}:
            raise ValueError("selection day requires all costs and strategy horizons")
        if len(self.selected_mean_net_excess_returns) != (3 if self.selected_codes else 0):
            raise ValueError("selection day selected mean must keep its own denominator")
        if any(len(values) != 3 for values in self.horizon_six_slot_returns) or any(
            not math.isfinite(value)
            for values in (
                self.six_slot_net_excess_returns,
                self.selected_mean_net_excess_returns,
                *self.horizon_six_slot_returns,
            )
            for value in values
        ):
            raise ValueError("selection day returns must be finite")


@dataclass(frozen=True)
class SelectionExperimentResult:
    variant: SelectionExperimentVariant
    metrics: SelectionExperimentMetrics
    days: tuple[SelectionExperimentDay, ...]


@dataclass(frozen=True)
class PairedSelectionExperimentReport:
    specification_hash: str
    dataset_hash: str
    dataset_manifest_hash: str
    candidate_recall_hash: str
    strategy: SelectionStrategy
    status: SelectionExperimentStatus
    results: tuple[SelectionExperimentResult, ...]
    failure_reasons: tuple[str, ...]
    profile_id: ScoringProfileId = field(kw_only=True)
    research_identity: str = SELECTION_RESEARCH_IDENTITY
    terminal_holdout_opened: bool = False
    production_authority: bool = False
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        reasons = tuple(sorted(set(self.failure_reasons)))
        if self.strategy not in {"tomorrow", "d25"} or self.status not in {
            "historical_data_insufficient",
            "historical_experiment_completed",
        }:
            raise ValueError("paired selection report strategy or status is invalid")
        if any(
            _HASH.fullmatch(value) is None
            for value in (
                self.specification_hash,
                self.dataset_hash,
                self.dataset_manifest_hash,
                self.candidate_recall_hash,
            )
        ):
            raise ValueError("paired selection report identity is invalid")
        if any(_REASON.fullmatch(value) is None for value in reasons):
            raise ValueError("paired selection report failure reasons are invalid")
        if self.status == "historical_experiment_completed" and (reasons or not self.results):
            raise ValueError("completed paired selection report must contain results without failures")
        if self.status == "historical_data_insufficient" and (not reasons or self.results):
            raise ValueError("insufficient paired selection report must contain only failures")
        if self.terminal_holdout_opened or self.production_authority:
            raise ValueError("paired selection report cannot open terminal data or authorize production")
        if self.profile_id not in SCORING_PROFILE_IDS or any(item.variant.profile_id != self.profile_id for item in self.results):
            raise ValueError("selection report profile mismatch")
        if self.research_identity != SELECTION_RESEARCH_IDENTITY:
            raise ValueError("selection report cannot relabel historical research")
        if self.results:
            grid = SelectionExperimentGrid(self.strategy, self.profile_id, self.results[0].variant.local_action_threshold)
            if tuple(item.variant for item in self.results) != tuple(v for v in grid if not v.requires_removed_return_model):
                raise ValueError("paired selection report does not contain the complete preregistered grid")
        object.__setattr__(self, "failure_reasons", reasons)
        object.__setattr__(self, "results", tuple(self.results))
        object.__setattr__(self, "content_hash", CanonicalDigest(self))


def InsufficientPairedSelectionExperimentReport(
    specification: PairedSelectionSpecification, reasons: tuple[str, ...]
) -> PairedSelectionExperimentReport:
    return PairedSelectionExperimentReport(
        specification.content_hash,
        specification.dataset_hash,
        specification.dataset_manifest_hash,
        specification.candidate_recall_hash,
        specification.strategy,
        "historical_data_insufficient",
        (),
        reasons,
        profile_id=specification.profile_id,
    )


def EvaluatePairedSelectionExperiment(
    specification: PairedSelectionSpecification, rows: tuple[PairedSelectionRow, ...]
) -> PairedSelectionExperimentReport:
    """Evaluate each applicable arm on exactly the same rows and dates."""

    if specification.registration is None:
        raise ResearchNotReadyError("research_candidate_registration_missing")
    ordered = tuple(sorted(rows, key=lambda item: (item.trade_date, item.board, item.code)))
    _validate_rows(specification, ordered, specification.registration)
    results: list[SelectionExperimentResult] = []
    controls: dict[SelectionTarget, SelectionExperimentMetrics] = {}
    for variant in SelectionExperimentGrid(
        specification.strategy, specification.profile_id, specification.production_action_threshold,
    ):
        if variant.requires_removed_return_model:
            continue
        metrics, days = _evaluate_variant(specification, ordered, variant)
        if variant.arm == "production_control":
            controls[variant.target] = metrics
        else:
            metrics = _with_control_increment(metrics, controls[variant.target])
        results.append(SelectionExperimentResult(variant, metrics, days))
    return PairedSelectionExperimentReport(
        specification.content_hash,
        specification.dataset_hash,
        specification.dataset_manifest_hash,
        specification.candidate_recall_hash,
        specification.strategy,
        "historical_experiment_completed",
        tuple(results),
        (),
        profile_id=specification.profile_id,
    )


def _validate_rows(
    specification: PairedSelectionSpecification, rows: tuple[PairedSelectionRow, ...],
    registration: CandidateResearchRegistration,
) -> None:
    if not rows or any(not row.point_in_time_parity for row in rows):
        raise ValueError("paired selection rows require point-in-time parity")
    if tuple(sorted({row.trade_date for row in rows})) != specification.research_dates:
        raise ValueError("paired selection rows do not match the preregistered date set")
    if len({(row.trade_date, row.code) for row in rows}) != len(rows):
        raise ValueError("paired selection rows must be unique by date and code")
    candidate_scale = registration.candidate_score_scale
    control_scale = registration.control_score_scale
    for row in rows:
        ValidateResearchBoard(row.code, row.board)
        if row.capacity_sufficient and row.execution_capacity == 0:
            raise ValueError("paired selection sufficient capacity requires positive execution capacity")
        if row.severe_loss is not IsSevereLoss(specification.strategy, row.mae_atr20):
            raise ValueError("selection severe-loss label must match strategy MAE/ATR20 units")
        targets = tuple(item.target for item in row.target_evidence)
        expected = ("t1",) if specification.strategy == "tomorrow" else (*_D25_HORIZONS, "predefined_exit")
        if targets != expected:
            raise ValueError("paired selection target evidence does not match the strategy")
        candidate, control = row.profile_production, row.control_production
        ValidateProductionEvidence(
            candidate, registration.strategy, candidate_scale, registration.candidate_components[0].model_hash,
        )
        ValidateProductionEvidence(
            control, registration.strategy, control_scale, registration.control_components[0].model_hash,
        )
        if (
            registration.changed_factor == "d25_probability_algorithm"
            and candidate.target_probability is not None
            and control.target_probability is not None
            and candidate.eligible != control.eligible
        ):
            raise ValueError("D25 probability comparison must use the same eligibility")
    for scale, candidate_side in ((candidate_scale, True), (control_scale, False)):
        if scale in MODEL_RANK_SCORE_SCALES:
            predictions = (
                (row.trade_date, row.profile_production if candidate_side else row.control_production)
                for row in rows
            )
            event_rank = scale == LEARNED_RANK_SCORE_SCALE
            ValidateDailyModelRanks(
                ((day, item.event_rank_raw if event_rank else item.target_probability, item.ranking_score)
                 for day, item in predictions),
                full_population=True, event_rank=event_rank,
            )


def ValidateProductionEvidence(
    evidence: ProductionSelectionEvidence, strategy: SelectionStrategy, score_scale: str, event_model_hash: str,
) -> None:
    if score_scale == LEARNED_RANK_SCORE_SCALE:
        expected_hash = event_model_hash if evidence.ranking_score is not None else None
        if evidence.event_rank_model_hash != expected_hash:
            raise ValueError("D25 V3 ranking must come from the registered event LambdaRank")
    elif evidence.event_rank_model_hash is not None or evidence.event_rank_raw is not None:
        raise ValueError("event rank model identity is exclusive to the D25 V3 LambdaRank model")
    if strategy == "tomorrow":
        if evidence.ranking_score is not None:
            raise ValueError("Tomorrow production evidence cannot provide a separate model rank")
        return
    has_prediction = evidence.target_probability is not None
    requires_rank = score_scale in MODEL_RANK_SCORE_SCALES
    if (evidence.ranking_score is not None) != (has_prediction and requires_rank):
        raise ValueError("D25 production evidence must match the profile probability and ranking contract")


@dataclass
class _SelectionAccumulator:
    daily_returns: list[tuple[float, float, float]] = field(default_factory=list)
    selection_sets: list[frozenset[str]] = field(default_factory=list)
    rank_ics: list[float] = field(default_factory=list)
    ndcgs: list[float] = field(default_factory=list)
    severe: list[float] = field(default_factory=list)
    maes: list[float] = field(default_factory=list)
    untradable: list[float] = field(default_factory=list)
    capacities: list[float] = field(default_factory=list)
    shortfalls: list[float] = field(default_factory=list)
    selected_oracle_hits: int = 0
    oracle_total: int = 0
    selected_rows: int = 0
    empty_days: int = 0
    horizon_daily: list[tuple[float, float, float, float]] = field(default_factory=list)
    days: list[SelectionExperimentDay] = field(default_factory=list)
    selected_returns: list[tuple[float, float, float]] = field(default_factory=list)


def _evaluate_variant(
    specification: PairedSelectionSpecification,
    rows: tuple[PairedSelectionRow, ...],
    variant: SelectionExperimentVariant,
) -> tuple[SelectionExperimentMetrics, tuple[SelectionExperimentDay, ...]]:
    grouped: dict[date, list[PairedSelectionRow]] = defaultdict(list)
    for row in rows:
        grouped[row.trade_date].append(row)
    accumulator = _SelectionAccumulator()
    for trade_date in specification.research_dates:
        day = tuple(grouped[trade_date])
        predictions = _ordered_predictions(day, variant)
        fixed, selected = _select(predictions, variant, specification)
        _accumulate_day(accumulator, day, predictions, selected, fixed, variant)
    means = _mean_costs(accumulator.daily_returns)
    metrics = SelectionExperimentMetrics(
        len(grouped),
        len(rows),
        accumulator.selected_rows,
        accumulator.empty_days,
        means,
        (0.0, 0.0, 0.0),
        _mean(tuple(accumulator.rank_ics)) if accumulator.rank_ics else None,
        _mean(tuple(accumulator.ndcgs)) if accumulator.ndcgs else None,
        sum(item[0] > 0.0 for item in accumulator.daily_returns) / len(accumulator.daily_returns),
        MaximumExcessDrawdown(tuple(item[0] for item in accumulator.daily_returns)),
        _turnover(accumulator.selection_sets),
        _mean(tuple(accumulator.severe)) if accumulator.severe else None,
        _mean(tuple(accumulator.maes)) if accumulator.maes else None,
        _mean(tuple(accumulator.untradable)) if accumulator.untradable else None,
        _mean(tuple(accumulator.capacities)),
        _mean(tuple(accumulator.shortfalls)) if accumulator.shortfalls else None,
        accumulator.selected_oracle_hits / accumulator.oracle_total if accumulator.oracle_total else 1.0,
        tuple(_mean(tuple(day[index] for day in accumulator.horizon_daily)) for index in range(4))
        if accumulator.horizon_daily
        else (),
        _mean_costs(accumulator.selected_returns) if accumulator.selected_returns else (),
    )
    return metrics, tuple(accumulator.days)


def _select(
    predictions: tuple[tuple[float, PairedSelectionRow], ...],
    variant: SelectionExperimentVariant,
    specification: PairedSelectionSpecification,
) -> tuple[tuple[PairedSelectionRow, ...], tuple[PairedSelectionRow, ...]]:
    ordered = tuple(row for _, row in predictions)
    # Both modes fix a board-constrained six before optional veto/action. Only
    # the model gate moves across selection; a rejected fixed seat is never refilled.
    model_eligible = tuple(row for row in ordered if _passes_model_gate(row, variant))
    fixed = FixedBoardSeats(
        model_eligible if variant.selection_mode == "model_gate_then_fixed_top6" else ordered,
        specification.top_k,
        specification.maximum_board_count,
    )
    selected = tuple(row for row in fixed if _passes_gates(row, variant))
    return fixed, selected


class _BoardRow(Protocol):
    @property
    def board(self) -> str: ...


_Seat = TypeVar("_Seat", bound=_BoardRow)


def FixedBoardSeats(rows: tuple[_Seat, ...], top_k: int, maximum_board_count: int) -> tuple[_Seat, ...]:
    """Fix ordered seats before any action, risk or capacity rejection."""
    selected: list[_Seat] = []
    board_counts: dict[str, int] = defaultdict(int)
    for row in rows:
        if board_counts[row.board] >= maximum_board_count:
            continue
        selected.append(row)
        board_counts[row.board] += 1
        if len(selected) == top_k:
            break
    return tuple(selected)


def PassesProductionAction(
    local_score: float,
    threshold: float,
    *,
    local_hard_veto: bool,
    risk_eligible: bool,
    action_eligible: bool,
    capacity_sufficient: bool,
) -> bool:
    return (
        not local_hard_veto and RoundScore(local_score) >= threshold
        and risk_eligible and action_eligible and capacity_sufficient
    )


def _passes_gates(row: PairedSelectionRow, variant: SelectionExperimentVariant) -> bool:
    if variant.arm in _PRODUCTION_ARMS:
        return _passes_model_gate(row, variant) and PassesProductionAction(
            row.rule_score,
            variant.local_action_threshold,
            local_hard_veto=row.local_hard_veto,
            risk_eligible=row.risk_eligible,
            action_eligible=row.action_eligible,
            capacity_sufficient=row.capacity_sufficient,
        )
    return row.risk_eligible and row.action_eligible and row.capacity_sufficient and _passes_model_gate(row, variant)


def _passes_model_gate(row: PairedSelectionRow, variant: SelectionExperimentVariant) -> bool:
    if variant.arm in _PRODUCTION_ARMS or (variant.target != "tomorrow" and variant.arm == "rule_model_gate"):
        evidence = _production_evidence(row, variant)
        return evidence.eligible and evidence.target_probability is not None and (
            variant.target != "tomorrow" or not row.local_hard_veto
        )
    return variant.arm == "rule_only" or _tomorrow_ablation_utility(row, variant) > 0.0


def _production_evidence(row: PairedSelectionRow, variant: SelectionExperimentVariant) -> ProductionSelectionEvidence:
    return row.control_production if variant.arm == "production_control" else row.profile_production


def ProductionRankingValue(
    evidence: ProductionSelectionEvidence,
    score_scale: str,
    local_score: float,
) -> float | None:
    if not evidence.eligible or evidence.target_probability is None:
        return None
    if score_scale == TOMORROW_PROBABILITY_SCORE_SCALE:
        return evidence.target_probability
    if score_scale in MODEL_RANK_SCORE_SCALES:
        return evidence.ranking_score
    return RoundScore(local_score)


def _ranking_value(row: PairedSelectionRow, variant: SelectionExperimentVariant) -> float | None:
    if variant.arm in _PRODUCTION_ARMS:
        if variant.target == "tomorrow" and row.local_hard_veto:
            return None
        scale = (
            TomorrowScoreScale(variant.profile_id) if variant.target == "tomorrow" else D25ScoreScale(variant.profile_id)
        )
        return ProductionRankingValue(_production_evidence(row, variant), scale, row.rule_score)
    if variant.arm in {"rule_only", "rule_model_gate"}:
        return RoundScore(row.rule_score)
    return _tomorrow_ablation_utility(row, variant)


def _ordered_predictions(
    candidates: tuple[PairedSelectionRow, ...], variant: SelectionExperimentVariant,
) -> tuple[tuple[float, PairedSelectionRow], ...]:
    ranked = (
        (score, row) for row in candidates if (score := _ranking_value(row, variant)) is not None
    )
    return tuple(sorted(ranked, key=lambda item: (-item[0], item[1].code)))


def _tomorrow_ablation_utility(row: PairedSelectionRow, variant: SelectionExperimentVariant) -> float:
    evidence = row.target_evidence[0].tomorrow_ablation
    if evidence is None or variant.target != "tomorrow":
        raise ValueError("return model ablations require T+1 evidence")
    if variant.arm in {"rule_model_gate", "profile_model_utility"}:
        prediction = evidence.profile_prediction_pre_cost
    elif variant.pooled_model_family == "ridge":
        prediction = evidence.pooled_ridge_prediction_pre_cost
    else:
        prediction = evidence.pooled_lightgbm_prediction_pre_cost
    return prediction - row.estimated_round_trip_cost


def _target_actual(row: PairedSelectionRow, target: SelectionTarget) -> float:
    evidence = {item.target: item for item in row.target_evidence}
    if target == "tomorrow":
        return evidence["t1"].actual_pre_cost_excess_return
    if target == "fixed_t5":
        return evidence["t5"].actual_pre_cost_excess_return
    if target == "predefined_exit":
        return evidence["predefined_exit"].actual_pre_cost_excess_return
    return _mean(tuple(evidence[name].actual_pre_cost_excess_return for name in _D25_HORIZONS))


def _target_untradable(row: PairedSelectionRow, target: SelectionTarget) -> bool:
    evidence = {item.target: item for item in row.target_evidence}
    if target == "tomorrow":
        return evidence["t1"].exit_untradable
    if target == "fixed_t5":
        return evidence["t5"].exit_untradable
    if target == "predefined_exit":
        return evidence["predefined_exit"].exit_untradable
    return any(evidence[name].exit_untradable for name in _D25_HORIZONS)


def _accumulate_day(
    accumulator: _SelectionAccumulator,
    population: tuple[PairedSelectionRow, ...],
    predictions: tuple[tuple[float, PairedSelectionRow], ...],
    selected: tuple[PairedSelectionRow, ...],
    fixed: tuple[PairedSelectionRow, ...],
    variant: SelectionExperimentVariant,
) -> None:
    costs = tuple(value / 10_000.0 for value in SELECTION_COST_BPS)
    accumulator.daily_returns.append(
        tuple(math.fsum(_target_actual(row, variant.target) - cost for row in selected) / 6.0 for cost in costs)  # type: ignore[arg-type]
    )
    selected_means = (
        tuple(
            math.fsum(_target_actual(row, variant.target) - cost for row in selected) / len(selected) for cost in costs
        )
        if selected
        else ()
    )
    if selected_means:
        accumulator.selected_returns.extend(
            (
                _target_actual(row, variant.target) - costs[0],
                _target_actual(row, variant.target) - costs[1],
                _target_actual(row, variant.target) - costs[2],
            )
            for row in selected
        )
    horizons = ("t1",) if variant.target == "tomorrow" else _D25_HORIZONS
    horizon_returns = tuple(
        tuple(
            math.fsum(
                next(item for item in row.target_evidence if item.target == horizon).actual_pre_cost_excess_return
                - cost
                for row in selected
            )
            / 6.0
            for cost in costs
        )
        for horizon in horizons
    )
    accumulator.days.append(
        SelectionExperimentDay(
            population[0].trade_date,
            tuple(row.code for row in fixed),
            tuple(row.code for row in selected),
            accumulator.daily_returns[-1],
            selected_means,
            horizon_returns,  # type: ignore[arg-type]
        )
    )
    accumulator.selection_sets.append(frozenset(row.code for row in selected))
    accumulator.selected_rows += len(selected)
    accumulator.empty_days += not selected
    accumulator.shortfalls.extend(float(not row.capacity_sufficient) for row in population)
    actuals = {row.code: _target_actual(row, variant.target) for row in population}
    oracle_result = ConstrainedOracle(
        tuple(
            ConstrainedOracleCandidate(row.code, row.board, row.industry, actuals[row.code] - costs[0])
            for row in population
            if _passes_gates(row, variant)
        ),
        SELECTION_PORTFOLIO_POLICY,
    )
    if accumulator.daily_returns[-1][0] * 6 > oracle_result.net_return_sum + 1e-12:
        raise ValueError("selection oracle cannot be below the legal selected portfolio")
    oracle = oracle_result.selected_codes
    selected_codes = {row.code for row in selected}
    accumulator.oracle_total += len(oracle)
    accumulator.selected_oracle_hits += sum(code in selected_codes for code in oracle)
    pairs = tuple((rank, actuals[row.code]) for rank, row in predictions)
    rank_ic = PopulationSpearman(pairs)
    if rank_ic is not None:
        accumulator.rank_ics.append(rank_ic)
    ndcg = _ndcg_at_6(tuple(row for _, row in predictions), actuals)
    if ndcg is not None:
        accumulator.ndcgs.append(ndcg)
    if selected:
        accumulator.severe.extend(float(row.severe_loss) for row in selected)
        accumulator.maes.extend(row.mae_atr20 for row in selected)
        accumulator.untradable.extend(float(_target_untradable(row, variant.target)) for row in selected)
    accumulator.capacities.append(math.fsum(row.execution_capacity for row in selected))
    if variant.target in {"mean_t2_t5", "multi_horizon"}:
        evidence = tuple({item.target: item for item in row.target_evidence} for row in selected)
        accumulator.horizon_daily.append(
            tuple(
                math.fsum(items[target].actual_pre_cost_excess_return - costs[0] for items in evidence) / 6.0
                for target in _D25_HORIZONS
            )  # type: ignore[arg-type]
        )


def _ndcg_at_6(ranked: tuple[PairedSelectionRow, ...], actuals: Mapping[str, float]) -> float | None:
    if not ranked:
        return None
    shift = min(0.0, min(actuals[row.code] for row in ranked))
    ordered = ranked[:6]
    ideal = tuple(sorted(ranked, key=lambda row: (-actuals[row.code], row.code))[:6])

    def discounted(rows: tuple[PairedSelectionRow, ...]) -> float:
        return math.fsum((actuals[row.code] - shift) / math.log2(index + 2.0) for index, row in enumerate(rows))

    ideal_value = discounted(ideal)
    return discounted(ordered) / ideal_value if ideal_value > 0.0 else None


def _with_control_increment(
    metrics: SelectionExperimentMetrics, control: SelectionExperimentMetrics
) -> SelectionExperimentMetrics:
    increments = (
        metrics.mean_six_slot_net_excess_returns[0] - control.mean_six_slot_net_excess_returns[0],
        metrics.mean_six_slot_net_excess_returns[1] - control.mean_six_slot_net_excess_returns[1],
        metrics.mean_six_slot_net_excess_returns[2] - control.mean_six_slot_net_excess_returns[2],
    )
    return replace(metrics, paired_control_increments=increments)


def _mean_costs(values: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    return tuple(_mean(tuple(item[index] for item in values)) for index in range(3))  # type: ignore[return-value]


def MaximumExcessDrawdown(values: tuple[float, ...]) -> float:
    """Peak-to-trough loss on cumulative daily net excess, starting at zero."""
    cumulative = 0.0
    peak = 0.0
    maximum = 0.0
    for value in values:
        cumulative += value
        peak = max(peak, cumulative)
        maximum = max(maximum, peak - cumulative)
    return maximum


def _turnover(sets: list[frozenset[str]]) -> float:
    previous: frozenset[str] = frozenset()
    values: list[float] = []
    for current in sets:
        values.append(len(current - previous) / 6.0)
        previous = current
    return _mean(tuple(values))


def _mean(values: tuple[float, ...]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


__all__ = [
    "D25_SELECTION_TARGETS",
    "SELECTION_ARMS",
    "SELECTION_RESEARCH_IDENTITY",
    "SELECTION_PORTFOLIO_POLICY",
    "SELECTION_COST_BPS",
    "SELECTION_MODES",
    "EvaluatePairedSelectionExperiment",
    "FixedBoardSeats",
    "MaximumExcessDrawdown",
    "PassesProductionAction",
    "ValidateProductionEvidence",
    "InsufficientPairedSelectionExperimentReport",
    "PairedSelectionExperimentReport",
    "PairedSelectionRow",
    "PairedSelectionSpecification",
    "ProductionRankingValue",
    "ProductionSelectionEvidence",
    "PooledModelFamily",
    "SelectionArm",
    "SelectionExperimentGrid",
    "SelectionExperimentMetrics",
    "SelectionExperimentResult",
    "SelectionExperimentDay",
    "SelectionExperimentStatus",
    "SelectionExperimentVariant",
    "TomorrowAblationModels",
    "TomorrowAblationPredictions",
    "SelectionMode",
    "SelectionEvidenceTarget",
    "SelectionStrategy",
    "SelectionTarget",
    "SelectionTargetEvidence",
]
