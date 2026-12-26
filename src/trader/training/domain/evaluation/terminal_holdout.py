"""Pure, one-shot terminal holdout evaluation for Tomorrow and D25."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import cached_property
from itertools import groupby
from typing import Literal

from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.recommendation.domain.market.factors import RoundScore
from trader.training.domain.evaluation.baseline import PopulationSpearman
from trader.training.domain.evaluation.constrained_oracle import ConstrainedOraclePolicy
from trader.training.domain.evaluation.point_in_time_dataset import PointInTimeDateSplit
from trader.recommendation.domain.scoring.profile_identity import (
    D25ScoreScale,
    LEARNED_RANK_SCORE_SCALE,
    MODEL_PREDICTION_RANK_SCORE_SCALE,
    MODEL_RANK_SCORE_SCALES,
    SCORING_PROFILE_IDS,
    TOMORROW_PROBABILITY_SCORE_SCALE,
    WEIGHTED_EVIDENCE_SCORE_SCALE,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.domain.evaluation.research_registration import (
    CandidateResearchRegistration,
    IsSevereLoss,
    ValidateDailyModelRanks,
    ValidateResearchBoard,
)
from trader.training.domain.evaluation.paired_statistics import (
    PairedMovingBlockStatistics,
    PreregisteredBootstrapPlan,
)
from trader.training.domain.evaluation.selection_experiment import (
    SELECTION_COST_BPS,
    SELECTION_PORTFOLIO_POLICY,
    SELECTION_RESEARCH_IDENTITY,
    FixedBoardSeats,
    PassesProductionAction,
    ProductionRankingValue,
    ProductionSelectionEvidence,
    ValidateProductionEvidence,
)

TerminalStrategy = Literal["tomorrow", "d25"]
TerminalStatus = Literal["historical_data_insufficient", "historical_rejected", "historical_validated"]
_CostLowerBounds = tuple[float | None, float | None, float | None]
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_BOARDS = {"main", "chinext", "star"}
_REQUIRED_STATE_LABELS = (
    "board:main",
    "board:chinext",
    "board:star",
    "market:up",
    "market:down",
    "market:sideways",
    "volatility:low",
    "volatility:high",
    "liquidity:low",
    "liquidity:high",
)
_MIN_DATES = 200
_INDEPENDENT_REVIEW_POLICY = ConstrainedOraclePolicy(6, 3, 2)


@dataclass(frozen=True)
class TerminalDecision:
    """Eligibility before selection and the shared execution gates on fixed seats."""

    candidate_eligible: bool
    benchmark_eligible: bool
    control: ProductionSelectionEvidence
    local_hard_veto: bool
    risk_eligible: bool
    action_eligible: bool
    capacity_sufficient: bool

    def __post_init__(self) -> None:
        flags = (
            self.candidate_eligible, self.benchmark_eligible, self.local_hard_veto, self.risk_eligible,
            self.action_eligible, self.capacity_sufficient,
        )
        if any(type(flag) is not bool for flag in flags):
            raise ValueError("terminal action gates must be explicit")


@dataclass(frozen=True)
class TerminalHoldoutRow:
    """A security on one signal date, settled once for both portfolios."""

    trade_date: date
    code: str
    board: str
    industry: str
    market_state: str
    volatility_state: str
    liquidity_state: str
    entry_price: float
    exit_prices: tuple[float, ...]
    benchmark_returns: tuple[float, ...]
    selected: bool
    baseline_selected: bool
    severe_loss: bool
    baseline_severe_loss: bool
    mae_atr20: float
    baseline_mae_atr20: float
    exit_untradable: bool
    baseline_exit_untradable: bool
    capacity: float
    baseline_capacity: float
    point_in_time_parity: bool
    ranking_score: float = field(kw_only=True)
    local_score: float = field(kw_only=True)
    target_probability: float = field(kw_only=True)
    event_rank_model_hash: str | None = field(default=None, kw_only=True)
    event_rank_raw: float | None = field(default=None, kw_only=True)
    decision: TerminalDecision | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isdigit():
            raise ValueError("terminal holdout code must contain six digits")
        if self.board not in _BOARDS or not self.industry.strip() or len(self.industry) > 256:
            raise ValueError("terminal holdout identity is invalid")
        if not self.market_state or not self.volatility_state or not self.liquidity_state:
            raise ValueError("terminal holdout state labels are required")
        if len(self.exit_prices) not in (1, 4) or len(self.benchmark_returns) != len(self.exit_prices):
            raise ValueError("terminal settlement requires paired prices and benchmarks for each horizon")
        prices = (self.entry_price, *self.exit_prices)
        if any(isinstance(price, bool) or not math.isfinite(price) or price <= 0 for price in prices):
            raise ValueError("terminal settlement requires positive comparable prices")
        if any(isinstance(value, bool) or value < -1.0 for value in self.benchmark_returns):
            raise ValueError("terminal benchmark return is invalid")
        if type(self.selected) is not bool or type(self.baseline_selected) is not bool:
            raise ValueError("terminal selection must be explicit")
        values: tuple[float, ...] = (
            *self.benchmark_returns,
            self.mae_atr20,
            self.baseline_mae_atr20,
            self.capacity,
            self.baseline_capacity,
        )
        if any(not math.isfinite(value) for value in values):
            raise ValueError("terminal holdout numeric values must be finite")
        if not math.isfinite(self.local_score) or not 0.0 <= self.local_score <= 100.0 or self.local_score != RoundScore(self.local_score):
            raise ValueError("terminal holdout local score must be rounded to two decimals within [0,100]")
        if not math.isfinite(self.ranking_score) or not 0.0 <= self.ranking_score <= 100.0:
            raise ValueError("terminal holdout ranking score must be within [0,100]")
        if isinstance(self.target_probability, bool) or not math.isfinite(self.target_probability) or not 0.0 <= self.target_probability <= 1.0:
            raise ValueError("terminal holdout probability must be within [0,1]")
        if self.mae_atr20 > 0.0 or self.baseline_mae_atr20 > 0.0:
            raise ValueError("terminal holdout MAE values must be non-positive")
        if self.capacity < 0.0 or self.baseline_capacity < 0.0:
            raise ValueError("terminal holdout capacity values must be non-negative")

    @cached_property
    def price_returns(self) -> tuple[Decimal, ...]:
        # One price path for the candidate, control and equal-weight benchmark.
        entry = Decimal(str(self.entry_price))
        return tuple((Decimal(str(price)) - entry) / entry for price in self.exit_prices)

    @cached_property
    def _excess_returns(self) -> tuple[Decimal, ...]:
        return tuple(
            price_return - Decimal(str(benchmark))
            for price_return, benchmark in zip(self.price_returns, self.benchmark_returns, strict=True)
        )

    @cached_property
    def net_excess_returns(self) -> tuple[float, float, float]:
        mean = sum(self._excess_returns, Decimal(0)) / len(self._excess_returns)
        primary, robust, stress = (float(mean - Decimal(bps) / 10_000) for bps in SELECTION_COST_BPS)
        if not all(math.isfinite(value) for value in (primary, robust, stress)):
            raise ValueError("terminal price return is not finite")
        return primary, robust, stress

    @cached_property
    def horizon_net_excess_returns(self) -> tuple[float, ...]:
        if len(self.exit_prices) == 1:
            return ()
        cost = Decimal(SELECTION_COST_BPS[0]) / 10_000
        return tuple(float(value - cost) for value in self._excess_returns)


def ValidateTerminalRow(strategy: TerminalStrategy, profile_id: ScoringProfileId, row: TerminalHoldoutRow) -> None:
    ValidateResearchBoard(row.code, row.board)
    if row.decision is not None and row.decision.capacity_sufficient and row.capacity == 0:
        raise ValueError("terminal candidate selection requires positive capacity when marked sufficient")
    if row.severe_loss is not IsSevereLoss(strategy, row.mae_atr20):
        raise ValueError("terminal candidate severe-loss label conflicts with strategy MAE/ATR20")
    if row.baseline_severe_loss is not IsSevereLoss(strategy, row.baseline_mae_atr20):
        raise ValueError("terminal baseline severe-loss label conflicts with strategy MAE/ATR20")
    scale = TomorrowScoreScale(profile_id) if strategy == "tomorrow" else D25ScoreScale(profile_id)
    if len(row.exit_prices) != (1 if strategy == "tomorrow" else 4):
        raise ValueError("terminal settlement requires T+1 for Tomorrow or T+2 through T+5 for D25")
    if scale == LEARNED_RANK_SCORE_SCALE:
        if row.event_rank_model_hash is None or _SHA256.fullmatch(row.event_rank_model_hash) is None:
            raise ValueError("terminal D25 V3 event ranking identity missing")
    elif row.event_rank_model_hash is not None or row.event_rank_raw is not None:
        raise ValueError("terminal event rank identity is exclusive to D25 V3")
    if scale == TOMORROW_PROBABILITY_SCORE_SCALE:
        if row.ranking_score != 100.0 * row.target_probability:
            raise ValueError("terminal Tomorrow ranking differs from the unrounded target probability")
    elif scale == WEIGHTED_EVIDENCE_SCORE_SCALE:
        if row.ranking_score != row.local_score:
            raise ValueError("terminal local-score profile ranking mismatch")
    elif row.ranking_score != RoundScore(row.ranking_score):
        raise ValueError("terminal D25 model percentile must be rounded to two decimals")


@dataclass(frozen=True)
class TerminalHoldoutMetrics:
    evaluated_trade_dates: int
    evaluated_rows: int
    selected_rows: int
    baseline_selected_rows: int
    mean_net_excess_returns: tuple[float, float, float]
    baseline_mean_net_excess_returns: tuple[float, float, float]
    paired_net_increments: tuple[float, float, float]
    net_excess_lower_bounds: _CostLowerBounds
    bootstrap_lower_bounds: _CostLowerBounds
    severe_loss_rate: float | None
    baseline_severe_loss_rate: float | None
    turnover: float
    baseline_turnover: float
    rank_ic: float | None
    baseline_rank_ic: float | None
    ndcg_at_6: float | None
    baseline_ndcg_at_6: float | None
    top_bottom_quintile_spread: float | None
    baseline_top_bottom_quintile_spread: float | None
    win_rate: float
    baseline_win_rate: float
    maximum_drawdowns: tuple[float, float, float]
    baseline_maximum_drawdowns: tuple[float, float, float]
    mean_mae_atr20: float | None
    baseline_mean_mae_atr20: float | None
    exit_untradable_rate: float | None
    baseline_exit_untradable_rate: float | None
    maximum_stock_positive_fraction: float
    top_five_positive_fraction: float
    maximum_board_fraction: float
    maximum_industry_count: int
    capacity: float
    baseline_capacity: float
    horizon_mean_net_excess_returns: tuple[float, ...] = ()
    baseline_horizon_mean_net_excess_returns: tuple[float, ...] = ()
    state_sample_counts: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        if min(self.evaluated_trade_dates, self.evaluated_rows, self.selected_rows, self.baseline_selected_rows) < 0:
            raise ValueError("terminal holdout counts cannot be negative")
        for values in (
            self.mean_net_excess_returns,
            self.baseline_mean_net_excess_returns,
            self.paired_net_increments,
            self.net_excess_lower_bounds,
            self.bootstrap_lower_bounds,
            self.maximum_drawdowns,
            self.baseline_maximum_drawdowns,
        ):
            if len(values) != 3:
                raise ValueError("terminal holdout cost metrics require three rates")
        all_values: tuple[float, ...] = (
            *self.mean_net_excess_returns,
            *self.baseline_mean_net_excess_returns,
            *self.paired_net_increments,
            self.turnover,
            self.baseline_turnover,
            self.win_rate,
            self.baseline_win_rate,
            *self.maximum_drawdowns,
            *self.baseline_maximum_drawdowns,
            self.capacity,
            self.baseline_capacity,
        )
        all_values += tuple(
            value for value in (*self.net_excess_lower_bounds, *self.bootstrap_lower_bounds) if value is not None
        )
        all_values += tuple(
            value
            for value in (
                self.severe_loss_rate,
                self.baseline_severe_loss_rate,
                self.rank_ic,
                self.baseline_rank_ic,
                self.ndcg_at_6,
                self.baseline_ndcg_at_6,
                self.top_bottom_quintile_spread,
                self.baseline_top_bottom_quintile_spread,
                self.mean_mae_atr20,
                self.baseline_mean_mae_atr20,
                self.exit_untradable_rate,
                self.baseline_exit_untradable_rate,
            )
            if value is not None
        )
        if any(not math.isfinite(value) for value in all_values):
            raise ValueError("terminal holdout metrics must be finite")
        if any(value is not None and not -1.0 <= value <= 1.0 for value in (self.rank_ic, self.baseline_rank_ic)):
            raise ValueError("terminal holdout rank correlation must be in [-1, 1]")
        rates = (
            self.severe_loss_rate,
            self.baseline_severe_loss_rate,
            self.ndcg_at_6,
            self.baseline_ndcg_at_6,
            self.win_rate,
            self.baseline_win_rate,
            self.exit_untradable_rate,
            self.baseline_exit_untradable_rate,
            self.maximum_stock_positive_fraction,
            self.top_five_positive_fraction,
            self.maximum_board_fraction,
        )
        if any(value is not None and not 0.0 <= value <= 1.0 for value in rates):
            raise ValueError("terminal holdout rates must be in [0, 1]")
        if self.maximum_industry_count < 0:
            raise ValueError("terminal holdout industry count cannot be negative")
        if min(*self.maximum_drawdowns, *self.baseline_maximum_drawdowns, self.capacity, self.baseline_capacity) < 0.0:
            raise ValueError("terminal holdout drawdown and capacity must be non-negative")
        if any(value is not None and value > 0.0 for value in (self.mean_mae_atr20, self.baseline_mean_mae_atr20)):
            raise ValueError("terminal holdout mean MAE must be non-positive")


@dataclass(frozen=True)
class TerminalHoldoutReport:
    strategy: TerminalStrategy
    research_identity: str
    parent_hash: str
    candidate_hash: str
    anchor: str
    terminal_holdout_opened: bool
    status: TerminalStatus
    metrics: TerminalHoldoutMetrics
    failure_reasons: tuple[str, ...]
    terminal_trade_dates: tuple[date, ...]
    profile_id: ScoringProfileId | None = None
    evidence_hash: str | None = None
    production_authority: bool = False
    content_hash: str = field(init=False)

    def __post_init__(self) -> None:
        if self.strategy not in {"tomorrow", "d25"} or not self.research_identity:
            raise ValueError("terminal holdout strategy identity is invalid")
        if _SHA256.fullmatch(self.parent_hash) is None or _SHA256.fullmatch(self.candidate_hash) is None:
            raise ValueError("terminal holdout hashes must be SHA-256")
        if self.status not in {"historical_data_insufficient", "historical_rejected", "historical_validated"}:
            raise ValueError("terminal holdout status is invalid")
        if self.production_authority:
            raise ValueError("terminal holdout cannot authorize production")
        if self.profile_id is not None and self.profile_id not in SCORING_PROFILE_IDS:
            raise ValueError("terminal holdout profile identity is invalid")
        if (self.terminal_holdout_opened or self.status == "historical_validated") and self.profile_id is None:
            raise ValueError("terminal holdout opened report requires a profile")
        if self.evidence_hash is not None and _SHA256.fullmatch(self.evidence_hash) is None:
            raise ValueError("terminal holdout evidence identity is invalid")
        reasons = tuple(sorted(set(self.failure_reasons)))
        if self.status == "historical_validated" and reasons:
            raise ValueError("validated terminal holdout cannot contain failure reasons")
        if self.status == "historical_validated" and _lower_bound_failures(self.metrics):
            raise ValueError("validated terminal holdout requires positive net and paired lower bounds")
        _validate_report_settlement(self.strategy, self.metrics, self.terminal_trade_dates)
        _validate_report_rankings(self.research_identity, self.profile_id, self.metrics)
        if self.status == "historical_validated":
            failures = _gate_failures(self.metrics, self.strategy, _portfolio_policy(self.strategy, self.research_identity))
            if failures:
                raise ValueError(f"validated terminal holdout fails admission: {failures[0]}")
        if self.status != "historical_validated" and not reasons:
            raise ValueError("non-validated terminal holdout requires a failure reason")
        if self.terminal_holdout_opened != bool(self.terminal_trade_dates):
            raise ValueError("terminal holdout opened state must match dates")
        object.__setattr__(self, "failure_reasons", reasons)
        object.__setattr__(self, "terminal_trade_dates", tuple(self.terminal_trade_dates))
        object.__setattr__(self, "content_hash", _canonical_hash(self))


def _validate_report_rankings(
    identity: str, profile: ScoringProfileId | None, metrics: TerminalHoldoutMetrics,
) -> None:
    for candidate, baseline in (
        (metrics.rank_ic, metrics.baseline_rank_ic),
        (metrics.ndcg_at_6, metrics.baseline_ndcg_at_6),
        (metrics.top_bottom_quintile_spread, metrics.baseline_top_bottom_quintile_spread),
    ):
        if baseline is None:
            continue
        if identity != SELECTION_RESEARCH_IDENTITY:
            raise ValueError("independent terminal review has no registered control rankings")
        if profile == "v1" and candidate != baseline:
            raise ValueError("terminal V1 rankings must use the same local score on both sides")


def _validate_report_settlement(
    strategy: TerminalStrategy, metrics: TerminalHoldoutMetrics, dates: tuple[date, ...],
) -> None:
    if metrics.evaluated_trade_dates != len(dates) or tuple(sorted(set(dates))) != dates:
        raise ValueError("terminal report date count conflicts with the evaluation")
    slots = 6 * len(dates)
    for selected, means, horizons in (
        (metrics.selected_rows, metrics.mean_net_excess_returns, metrics.horizon_mean_net_excess_returns),
        (metrics.baseline_selected_rows, metrics.baseline_mean_net_excess_returns, metrics.baseline_horizon_mean_net_excess_returns),
    ):
        if selected > min(slots, metrics.evaluated_rows) or (not selected and any(means)):
            raise ValueError("terminal report returns conflict with actual selection")
        weight = selected / slots if slots else 0.0
        for bps, mean in zip(SELECTION_COST_BPS[1:], means[1:], strict=True):
            expected = means[0] - (bps - SELECTION_COST_BPS[0]) / 10_000 * weight
            if not math.isclose(mean, expected, rel_tol=0.0, abs_tol=1e-12):
                raise ValueError("terminal report inconsistent cost scenarios")
        if strategy == "d25" and dates:
            if len(horizons) != 4 or not math.isclose(_mean(horizons), means[0], rel_tol=0.0, abs_tol=1e-12):
                raise ValueError("terminal report inconsistent D25 horizons")
        elif horizons:
            raise ValueError("terminal report unexpected horizons")
    for actual, baseline, paired in zip(
        metrics.mean_net_excess_returns, metrics.baseline_mean_net_excess_returns, metrics.paired_net_increments, strict=True,
    ):
        if not math.isclose(actual - baseline, paired, rel_tol=0.0, abs_tol=1e-12):
            raise ValueError("terminal report inconsistent paired increment")


def _portfolio_policy(strategy: TerminalStrategy, identity: str) -> ConstrainedOraclePolicy:
    if identity == SELECTION_RESEARCH_IDENTITY:
        return SELECTION_PORTFOLIO_POLICY
    if identity == f"score_{strategy}_historical_candidate":
        return _INDEPENDENT_REVIEW_POLICY
    raise ValueError("unrecognized terminal holdout research identity")


@dataclass(frozen=True)
class TerminalHoldoutEvaluation:
    strategy: TerminalStrategy
    research_identity: str
    parent_hash: str
    candidate_hash: str
    rows: tuple[TerminalHoldoutRow, ...]
    parent_status: str = "historical_candidate_ready"
    parent_failure_reasons: tuple[str, ...] = ()
    anchor: str | None = None
    bootstrap_block_days: int | None = None
    terminal_holdout_already_opened: bool = False
    registration: CandidateResearchRegistration | None = field(default=None, kw_only=True)
    action_threshold: float | None = field(default=None, kw_only=True)
    profile_id: ScoringProfileId | None = None
    event_rank_model_hash: str | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class TerminalHoldoutParentState:
    candidate_status: str = "historical_candidate_ready"
    parent_hash: str = "0" * 64
    candidate_hash: str = "1" * 64
    failure_reasons: tuple[str, ...] = ()
    already_opened: bool = False
    date_split: PointInTimeDateSplit | None = None
    profile_id: ScoringProfileId | None = None
    registration: CandidateResearchRegistration | None = None
    board_membership_hash: str | None = None

    @property
    def ready(self) -> bool:
        return self.candidate_status == "historical_candidate_ready"

    def research_identity(self, strategy: TerminalStrategy) -> str:
        if self.registration is None:
            return f"score_{strategy}_historical_candidate"
        if self.registration.strategy != strategy or self.registration.profile_id != self.profile_id:
            raise ValueError("terminal_profile_registration_mismatch")
        return SELECTION_RESEARCH_IDENTITY


def EvaluateTerminalHoldout(evaluation: TerminalHoldoutEvaluation) -> TerminalHoldoutReport:
    """Run exactly one deterministic terminal evaluation over an already sealed candidate."""

    if evaluation.terminal_holdout_already_opened:
        return _closed_report(
            evaluation,
            "historical_rejected",
            ("terminal_holdout_already_opened",),
        )
    if evaluation.parent_status != "historical_candidate_ready":
        parent_result: TerminalStatus = (
            "historical_data_insufficient"
            if evaluation.parent_status in {"historical_data_insufficient", "historical_daily_close_proxy_validated"}
            else "historical_rejected"
        )
        return _closed_report(
            evaluation,
            parent_result,
            evaluation.parent_failure_reasons or (evaluation.parent_status,),
        )
    if evaluation.profile_id not in SCORING_PROFILE_IDS:
        raise ValueError("terminal holdout ready evaluation requires a profile")
    ordered = tuple(sorted(evaluation.rows, key=lambda item: (item.trade_date, item.code)))
    if len({(item.trade_date, item.code) for item in ordered}) != len(ordered):
        raise ValueError("terminal holdout rows must be unique by date and code")
    if any(not item.point_in_time_parity for item in ordered):
        raise ValueError("terminal holdout point-in-time parity is incomplete")
    for row in ordered:
        ValidateTerminalRow(evaluation.strategy, evaluation.profile_id, row)
        if row.event_rank_model_hash != evaluation.event_rank_model_hash:
            raise ValueError("terminal D25 V3 ranking differs from registered event LambdaRank")
    full_population = evaluation.research_identity == SELECTION_RESEARCH_IDENTITY
    scale = D25ScoreScale(evaluation.profile_id) if evaluation.strategy == "d25" else None
    if scale == MODEL_PREDICTION_RANK_SCORE_SCALE or (full_population and scale == LEARNED_RANK_SCORE_SCALE):
        event_rank = scale == LEARNED_RANK_SCORE_SCALE
        ValidateDailyModelRanks(
            ((row.trade_date, row.event_rank_raw if event_rank else row.target_probability, row.ranking_score)
             for row in ordered),
            full_population=full_population, event_rank=event_rank,
        )
    if full_population:
        _validate_production_decisions(ordered, evaluation)
    elif evaluation.registration is not None:
        raise ValueError("registered terminal evaluation must use the production research identity")
    dates = tuple(sorted({item.trade_date for item in ordered}))
    if len(dates) < _MIN_DATES:
        return _closed_report(
            evaluation,
            "historical_data_insufficient",
            ("terminal_trade_dates_below_200",),
        )
    policy = _portfolio_policy(evaluation.strategy, evaluation.research_identity)
    metrics = _metrics(
        ordered,
        strategy=evaluation.strategy,
        policy=policy,
        control_scale=evaluation.registration.control_score_scale if evaluation.registration is not None else None,
        bootstrap_block_days=evaluation.bootstrap_block_days or (10 if evaluation.strategy == "d25" else 5),
    )
    failures = _gate_failures(metrics, evaluation.strategy, policy)
    if "state_sample_below_40" in failures or failures == ("ndcg_at_6_comparison_missing",):
        result_status: TerminalStatus = "historical_data_insufficient"
    else:
        result_status = "historical_validated" if not failures else "historical_rejected"
    return TerminalHoldoutReport(
        evaluation.strategy,
        evaluation.research_identity,
        evaluation.parent_hash,
        evaluation.candidate_hash,
        evaluation.anchor or _anchor(evaluation.strategy),
        True,
        result_status,
        metrics,
        failures,
        dates,
        profile_id=evaluation.profile_id,
    )


def _closed_report(
    evaluation: TerminalHoldoutEvaluation,
    status: TerminalStatus,
    reasons: tuple[str, ...],
) -> TerminalHoldoutReport:
    return TerminalHoldoutReport(
        evaluation.strategy,
        evaluation.research_identity,
        evaluation.parent_hash,
        evaluation.candidate_hash,
        evaluation.anchor or _anchor(evaluation.strategy),
        False,
        status,
        _empty_metrics(),
        reasons,
        (),
        profile_id=evaluation.profile_id,
    )


@dataclass
class _RankAccumulator:
    rank_ics: list[float] = field(default_factory=list)
    spreads: list[float] = field(default_factory=list)
    ndcgs: list[float] = field(default_factory=list)


@dataclass
class _TerminalMetricAccumulator:
    candidate_daily: list[tuple[float, float, float]] = field(default_factory=list)
    baseline_daily: list[tuple[float, float, float]] = field(default_factory=list)
    candidate_sets: list[frozenset[str]] = field(default_factory=list)
    baseline_sets: list[frozenset[str]] = field(default_factory=list)
    candidate_ranks: _RankAccumulator = field(default_factory=_RankAccumulator)
    baseline_ranks: _RankAccumulator = field(default_factory=_RankAccumulator)
    positive_by_code: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    severe_values: list[float] = field(default_factory=list)
    baseline_severe_values: list[float] = field(default_factory=list)
    mae_values: list[float] = field(default_factory=list)
    baseline_mae_values: list[float] = field(default_factory=list)
    exit_untradable_values: list[float] = field(default_factory=list)
    baseline_exit_untradable_values: list[float] = field(default_factory=list)
    capacities: list[float] = field(default_factory=list)
    baseline_capacities: list[float] = field(default_factory=list)
    state_counts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    horizon: list[tuple[float, ...]] = field(default_factory=list)
    baseline_horizon: list[tuple[float, ...]] = field(default_factory=list)


def _validate_production_decisions(
    rows: tuple[TerminalHoldoutRow, ...], evaluation: TerminalHoldoutEvaluation,
) -> None:
    registration = evaluation.registration
    threshold = evaluation.action_threshold
    if (
        registration is None or registration.strategy != evaluation.strategy
        or registration.profile_id != evaluation.profile_id
        or threshold is None or isinstance(threshold, bool) or not 0 <= threshold <= 100
    ):
        raise ValueError("terminal production decisions require registration and the configured action threshold")
    if registration.candidate_score_scale == LEARNED_RANK_SCORE_SCALE and (
        evaluation.event_rank_model_hash != registration.candidate_components[0].model_hash
    ):
        raise ValueError("terminal candidate event model differs from registration")
    for _, daily in groupby(rows, key=lambda row: row.trade_date):
        day = tuple(daily)
        candidates: list[tuple[float, TerminalHoldoutRow]] = []
        controls: list[tuple[float, TerminalHoldoutRow]] = []
        for row in day:
            decision = row.decision
            if decision is None:
                raise ValueError("terminal production decision evidence missing")
            if (row.selected or row.baseline_selected) and not decision.benchmark_eligible:
                raise ValueError("terminal selection outside the tradable benchmark population")
            if (
                row.capacity != row.baseline_capacity or row.mae_atr20 != row.baseline_mae_atr20
                or row.exit_untradable != row.baseline_exit_untradable
            ):
                raise ValueError("terminal production risk or capacity differs for the same security")
            control = decision.control
            ValidateProductionEvidence(
                control, registration.strategy, registration.control_score_scale,
                registration.control_components[0].model_hash,
            )
            if (
                registration.changed_factor == "d25_probability_algorithm"
                and control.target_probability is not None and control.eligible != decision.candidate_eligible
            ):
                raise ValueError("D25 probability comparison must use the same eligibility")
            if evaluation.strategy == "tomorrow" and decision.local_hard_veto:
                continue
            candidate = ProductionSelectionEvidence(
                decision.candidate_eligible, row.target_probability,
                row.ranking_score if registration.candidate_score_scale in MODEL_RANK_SCORE_SCALES else None,
                row.event_rank_model_hash, row.event_rank_raw,
            )
            candidate_score = ProductionRankingValue(candidate, registration.candidate_score_scale, row.local_score)
            control_score = ProductionRankingValue(control, registration.control_score_scale, row.local_score)
            if candidate_score is not None:
                candidates.append((candidate_score, row))
            if control_score is not None:
                controls.append((control_score, row))
        members = tuple(row for row in day if row.decision is not None and row.decision.benchmark_eligible)
        if not members:
            raise ValueError("terminal tradable benchmark population missing")
        for index, declared in enumerate(day[0].benchmark_returns):
            mean = sum((row.price_returns[index] for row in members), Decimal(0)) / len(members)
            if not math.isclose(float(mean), declared, rel_tol=0.0, abs_tol=1e-12):
                raise ValueError("terminal benchmark conflicts with equal-weight population")
        if registration.control_score_scale in MODEL_RANK_SCORE_SCALES:
            event_rank = registration.control_score_scale == LEARNED_RANK_SCORE_SCALE
            predictions = ((row.trade_date, row.decision.control) for row in day if row.decision is not None)
            ValidateDailyModelRanks(
                ((trade_date, item.event_rank_raw if event_rank else item.target_probability, item.ranking_score)
                 for trade_date, item in predictions),
                full_population=True, event_rank=event_rank,
            )
        for side, ranked in (("candidate", candidates), ("baseline", controls)):
            reported = tuple(row for row in day if (row.selected if side == "candidate" else row.baseline_selected))
            _validate_daily_seats(reported, SELECTION_PORTFOLIO_POLICY, side)
            ordered = tuple(row for _, row in sorted(ranked, key=lambda item: (-item[0], item[1].code)))
            fixed = FixedBoardSeats(ordered, SELECTION_PORTFOLIO_POLICY.top_k, SELECTION_PORTFOLIO_POLICY.max_per_board)
            executed = {
                row.code for row in fixed
                if row.decision is not None and PassesProductionAction(
                    row.local_score,
                    threshold,
                    local_hard_veto=row.decision.local_hard_veto,
                    risk_eligible=row.decision.risk_eligible,
                    action_eligible=row.decision.action_eligible,
                    capacity_sufficient=row.decision.capacity_sufficient and row.capacity > 0.0,
                )
            }
            if executed != {row.code for row in reported}:
                raise ValueError(f"terminal {side} selection conflicts with fixed seats or execution gates")


def _validate_daily_seats(
    seats: tuple[TerminalHoldoutRow, ...], policy: ConstrainedOraclePolicy, side: str,
) -> None:
    if len(seats) > policy.top_k:
        raise ValueError(f"terminal {side} selection must use at most six fixed slots")
    if max(Counter(row.board for row in seats).values(), default=0) > policy.max_per_board:
        raise ValueError(f"terminal {side} board limit exceeded on {seats[0].trade_date}")
    if policy.max_per_industry is not None:
        industries = Counter(row.industry.strip() for row in seats)
        if max(industries.values(), default=0) > policy.max_per_industry:
            raise ValueError(f"terminal {side} industry limit exceeded on {seats[0].trade_date}")


def _accumulate_terminal_day(
    accumulator: _TerminalMetricAccumulator,
    day_rows: tuple[TerminalHoldoutRow, ...],
    policy: ConstrainedOraclePolicy,
    control_scale: str | None,
) -> None:
    if any(row.benchmark_returns != day_rows[0].benchmark_returns for row in day_rows):
        raise ValueError("terminal daily benchmark must be identical across the population")
    selected = tuple(row for row in day_rows if row.selected)
    baseline = tuple(row for row in day_rows if row.baseline_selected)
    if policy == _INDEPENDENT_REVIEW_POLICY:
        _validate_daily_seats(selected, policy, "candidate")
        _validate_daily_seats(baseline, policy, "baseline")
    accumulator.candidate_sets.append(frozenset(row.code for row in selected))
    accumulator.baseline_sets.append(frozenset(row.code for row in baseline))
    accumulator.candidate_daily.append(_six_slot_returns(tuple(row.net_excess_returns for row in selected)))
    accumulator.baseline_daily.append(_six_slot_returns(tuple(row.net_excess_returns for row in baseline)))
    _accumulate_terminal_risk(accumulator, selected, baseline)
    use_probability = control_scale == TOMORROW_PROBABILITY_SCORE_SCALE
    predictions = tuple((row.target_probability if use_probability else row.ranking_score, row) for row in day_rows)
    _accumulate_terminal_rank(accumulator.candidate_ranks, predictions, use_probability=use_probability)
    if control_scale is not None:
        _accumulate_terminal_rank(
            accumulator.baseline_ranks, _control_rankings(day_rows, control_scale), use_probability=use_probability,
        )
    _accumulate_terminal_states(accumulator, day_rows)
    _accumulate_terminal_horizon(accumulator, day_rows, selected, baseline)


def _accumulate_terminal_risk(
    accumulator: _TerminalMetricAccumulator,
    selected: tuple[TerminalHoldoutRow, ...],
    baseline: tuple[TerminalHoldoutRow, ...],
) -> None:
    if selected:
        accumulator.severe_values.extend(float(row.severe_loss) for row in selected)
        accumulator.mae_values.extend(row.mae_atr20 for row in selected)
        accumulator.exit_untradable_values.extend(float(row.exit_untradable) for row in selected)
        for row in selected:
            accumulator.positive_by_code[row.code] += max(0.0, row.net_excess_returns[0])
    if baseline:
        accumulator.baseline_severe_values.extend(float(row.baseline_severe_loss) for row in baseline)
        accumulator.baseline_mae_values.extend(row.baseline_mae_atr20 for row in baseline)
        accumulator.baseline_exit_untradable_values.extend(float(row.baseline_exit_untradable) for row in baseline)
    accumulator.capacities.append(math.fsum(row.capacity for row in selected))
    accumulator.baseline_capacities.append(math.fsum(row.baseline_capacity for row in baseline))


def _control_rankings(
    day_rows: tuple[TerminalHoldoutRow, ...], control_scale: str,
) -> tuple[tuple[float, TerminalHoldoutRow], ...]:
    # Measure the entire same-day population before eligibility, seat and action filters on both sides.
    predictions = []
    for row in day_rows:
        if row.decision is None or row.decision.control.target_probability is None:
            return ()
        if control_scale == TOMORROW_PROBABILITY_SCORE_SCALE:
            score = row.decision.control.target_probability
        elif control_scale == WEIGHTED_EVIDENCE_SCORE_SCALE:
            score = row.local_score
        else:
            if row.decision.control.ranking_score is None:
                return ()
            score = row.decision.control.ranking_score
        predictions.append((score, row))
    return tuple(predictions)


def _accumulate_terminal_rank(
    accumulator: _RankAccumulator,
    predictions: tuple[tuple[float, TerminalHoldoutRow], ...],
    *,
    use_probability: bool,
) -> None:
    if not predictions:
        return
    ordered = tuple(row for _, row in sorted(predictions, key=lambda item: (-item[0], item[1].code)))
    ndcg = _ndcg_at_6(ordered)
    if ndcg is not None:
        accumulator.ndcgs.append(ndcg)
    # Only the registered Tomorrow top six use the raw probability to break percentage collisions.
    if use_probability:
        predictions = tuple((100.0 * score, row) for score, row in predictions)
        ordered = tuple(row for _, row in sorted(predictions, key=lambda item: (-item[0], item[1].code)))
    value = PopulationSpearman(tuple((score, row.net_excess_returns[0]) for score, row in predictions))
    if value is None:
        return
    accumulator.rank_ics.append(value)
    split = max(1, len(ordered) // 5)
    accumulator.spreads.append(
        _mean(tuple(row.net_excess_returns[0] for row in ordered[:split]))
        - _mean(tuple(row.net_excess_returns[0] for row in ordered[-split:]))
    )


def _accumulate_terminal_states(
    accumulator: _TerminalMetricAccumulator,
    day_rows: tuple[TerminalHoldoutRow, ...],
) -> None:
    for board in {row.board for row in day_rows}:
        accumulator.state_counts[f"board:{board}"] += 1
    states = {(row.market_state, row.volatility_state, row.liquidity_state) for row in day_rows}
    if len(states) != 1:
        raise ValueError("terminal_daily_state_mixed")
    market, volatility, liquidity = next(iter(states))
    if market not in {"up", "down", "sideways"} or volatility not in {"low", "high"} or liquidity not in {"low", "high"}:
        raise ValueError("terminal_daily_state_invalid")
    accumulator.state_counts[f"market:{market}"] += 1
    accumulator.state_counts[f"volatility:{volatility}"] += 1
    accumulator.state_counts[f"liquidity:{liquidity}"] += 1


def _accumulate_terminal_horizon(
    accumulator: _TerminalMetricAccumulator,
    day_rows: tuple[TerminalHoldoutRow, ...],
    selected: tuple[TerminalHoldoutRow, ...],
    baseline: tuple[TerminalHoldoutRow, ...],
) -> None:
    if not day_rows[0].horizon_net_excess_returns:
        return
    accumulator.horizon.append(
        tuple(math.fsum(row.horizon_net_excess_returns[index] for row in selected) / 6.0 for index in range(4))
    )
    accumulator.baseline_horizon.append(
        tuple(math.fsum(row.horizon_net_excess_returns[index] for row in baseline) / 6.0 for index in range(4))
    )


def _portfolio_concentration(
    grouped: dict[date, list[TerminalHoldoutRow]],
    selected_rows: int,
) -> tuple[float, int]:
    board_counts: dict[str, int] = defaultdict(int)
    maximum_industry_count = 0
    for day in sorted(grouped):
        day_industries: dict[str, int] = defaultdict(int)
        for row in grouped[day]:
            if row.selected:
                board_counts[row.board] += 1
                day_industries[row.industry.strip()] += 1
        maximum_industry_count = max(maximum_industry_count, max(day_industries.values(), default=0))
    max_board = max(board_counts.values(), default=0) / selected_rows if selected_rows else 0.0
    return max_board, maximum_industry_count


def _horizon_means(values: list[tuple[float, ...]]) -> tuple[float, ...]:
    return tuple(_mean(tuple(item[index] for item in values)) for index in range(4)) if values else ()


def _metrics(
    rows: tuple[TerminalHoldoutRow, ...],
    *,
    strategy: TerminalStrategy,
    policy: ConstrainedOraclePolicy,
    control_scale: str | None,
    bootstrap_block_days: int,
) -> TerminalHoldoutMetrics:
    grouped: dict[date, list[TerminalHoldoutRow]] = defaultdict(list)
    for row in rows:
        grouped[row.trade_date].append(row)
    accumulator = _TerminalMetricAccumulator()
    for day in sorted(grouped):
        _accumulate_terminal_day(accumulator, tuple(grouped[day]), policy, control_scale)

    def ranking_mean(values: list[float]) -> float | None:
        # A partial series would compare different dates or omit a missing prediction.
        if not values or (control_scale is not None and len(values) != len(grouped)):
            return None
        return _mean(tuple(values))

    paired: tuple[float, float, float] = tuple(
        _mean(
            tuple(
                accumulator.candidate_daily[day][index] - accumulator.baseline_daily[day][index]
                for day in range(len(accumulator.candidate_daily))
            )
        )
        for index in range(3)
    )  # type: ignore[assignment]
    net_lowers, paired_lowers = _cost_lowers(
        accumulator.candidate_daily,
        accumulator.baseline_daily,
        strategy=strategy,
        bootstrap_block_days=bootstrap_block_days,
    )
    total_positive = math.fsum(accumulator.positive_by_code.values())
    shares = (
        sorted((value / total_positive for value in accumulator.positive_by_code.values()), reverse=True)
        if total_positive
        else []
    )
    selected_rows = sum(len(values) for values in accumulator.candidate_sets)
    baseline_rows = sum(len(values) for values in accumulator.baseline_sets)
    max_board, maximum_industry_count = _portfolio_concentration(grouped, selected_rows)
    return TerminalHoldoutMetrics(
        evaluated_trade_dates=len(grouped),
        evaluated_rows=len(rows),
        selected_rows=selected_rows,
        baseline_selected_rows=baseline_rows,
        mean_net_excess_returns=_cost_means(tuple(accumulator.candidate_daily)),
        baseline_mean_net_excess_returns=_cost_means(tuple(accumulator.baseline_daily)),
        paired_net_increments=paired,
        net_excess_lower_bounds=net_lowers,
        bootstrap_lower_bounds=paired_lowers,
        severe_loss_rate=_mean(tuple(accumulator.severe_values)) if accumulator.severe_values else None,
        baseline_severe_loss_rate=(
            _mean(tuple(accumulator.baseline_severe_values)) if accumulator.baseline_severe_values else None
        ),
        turnover=_turnover(accumulator.candidate_sets),
        baseline_turnover=_turnover(accumulator.baseline_sets),
        rank_ic=ranking_mean(accumulator.candidate_ranks.rank_ics),
        baseline_rank_ic=ranking_mean(accumulator.baseline_ranks.rank_ics),
        ndcg_at_6=ranking_mean(accumulator.candidate_ranks.ndcgs),
        baseline_ndcg_at_6=ranking_mean(accumulator.baseline_ranks.ndcgs),
        top_bottom_quintile_spread=ranking_mean(accumulator.candidate_ranks.spreads),
        baseline_top_bottom_quintile_spread=ranking_mean(accumulator.baseline_ranks.spreads),
        win_rate=sum(value[0] > 0.0 for value in accumulator.candidate_daily) / len(accumulator.candidate_daily),
        baseline_win_rate=sum(value[0] > 0.0 for value in accumulator.baseline_daily) / len(accumulator.baseline_daily),
        maximum_drawdowns=_cost_drawdowns(accumulator.candidate_daily),
        baseline_maximum_drawdowns=_cost_drawdowns(accumulator.baseline_daily),
        mean_mae_atr20=_mean(tuple(accumulator.mae_values)) if accumulator.mae_values else None,
        baseline_mean_mae_atr20=(
            _mean(tuple(accumulator.baseline_mae_values)) if accumulator.baseline_mae_values else None
        ),
        exit_untradable_rate=(
            _mean(tuple(accumulator.exit_untradable_values)) if accumulator.exit_untradable_values else None
        ),
        baseline_exit_untradable_rate=(
            _mean(tuple(accumulator.baseline_exit_untradable_values))
            if accumulator.baseline_exit_untradable_values
            else None
        ),
        maximum_stock_positive_fraction=shares[0] if shares else 0.0,
        top_five_positive_fraction=math.fsum(shares[:5]),
        maximum_board_fraction=max_board,
        maximum_industry_count=maximum_industry_count,
        capacity=_mean(tuple(accumulator.capacities)),
        baseline_capacity=_mean(tuple(accumulator.baseline_capacities)),
        horizon_mean_net_excess_returns=_horizon_means(accumulator.horizon),
        baseline_horizon_mean_net_excess_returns=_horizon_means(accumulator.baseline_horizon),
        state_sample_counts=tuple(sorted(accumulator.state_counts.items())),
    )


def _cost_means(values: tuple[tuple[float, float, float], ...]) -> tuple[float, float, float]:
    return (
        _mean(tuple(item[0] for item in values)),
        _mean(tuple(item[1] for item in values)),
        _mean(tuple(item[2] for item in values)),
    )


def _six_slot_returns(values: tuple[tuple[float, float, float], ...]) -> tuple[float, float, float]:
    return tuple(math.fsum(item[index] for item in values) / 6.0 for index in range(3))  # type: ignore[return-value]


def _ndcg_at_6(ranked: tuple[TerminalHoldoutRow, ...]) -> float | None:
    actual = tuple(row.net_excess_returns[0] for row in ranked)
    shift = min(0.0, min(actual))

    def discounted(values: tuple[float, ...]) -> float:
        return math.fsum((value - shift) / math.log2(index + 2.0) for index, value in enumerate(values))

    ideal_value = discounted(tuple(sorted(actual, reverse=True)[:6]))
    return discounted(actual[:6]) / ideal_value if ideal_value > 0.0 else None


def _cost_drawdowns(daily: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    primary, robust, stress = (_maximum_drawdown(tuple(day[i] for day in daily)) for i in range(3))
    return primary, robust, stress


def _maximum_drawdown(values: tuple[float, ...]) -> float:
    cumulative = 0.0
    peak = 0.0
    maximum = 0.0
    for value in values:
        cumulative += value
        peak = max(peak, cumulative)
        maximum = max(maximum, peak - cumulative)
    return maximum


def _cost_lowers(
    candidate_daily: list[tuple[float, float, float]],
    baseline_daily: list[tuple[float, float, float]],
    *,
    strategy: TerminalStrategy,
    bootstrap_block_days: int,
) -> tuple[_CostLowerBounds, _CostLowerBounds]:
    values = tuple(
        tuple(candidate_daily[day][index] - baseline_daily[day][index] for day in range(len(candidate_daily)))
        for index in range(3)
    )
    result = tuple(
        PairedMovingBlockStatistics(
            values[index],
            paired_metric=tuple(day[index] for day in candidate_daily),
            plan=PreregisteredBootstrapPlan(
                "historical_terminal_holdout",
                20260901,
                f"{strategy}_{index}",
                bootstrap_block_days,
                10_000,
            ),
        )
        for index in range(3)
    )
    first, second, stress = result
    return (
        (first.paired_metric_confidence_lower, second.paired_metric_confidence_lower, stress.paired_metric_confidence_lower),
        (first.confidence_lower, second.confidence_lower, stress.confidence_lower),
    )


def _gate_failures(
    metrics: TerminalHoldoutMetrics, strategy: TerminalStrategy, policy: ConstrainedOraclePolicy,
) -> tuple[str, ...]:
    failures = [
        *_return_gate_failures(metrics),
        *_risk_gate_failures(metrics),
        *_concentration_gate_failures(metrics, policy),
    ]
    if policy == SELECTION_PORTFOLIO_POLICY:
        if metrics.ndcg_at_6 is None or metrics.baseline_ndcg_at_6 is None:
            failures.append("ndcg_at_6_comparison_missing")
        elif metrics.ndcg_at_6 <= metrics.baseline_ndcg_at_6:
            failures.append("ndcg_at_6_not_improved")
    counts = dict(metrics.state_sample_counts)
    if any(counts.get(label, 0) < 40 for label in _REQUIRED_STATE_LABELS):
        failures.append("state_sample_below_40")
    if (
        strategy == "d25"
        and metrics.horizon_mean_net_excess_returns
        and sum(value > 0.0 for value in metrics.horizon_mean_net_excess_returns) < 3
    ):
        failures.append("d25_horizon_not_positive")
    return tuple(sorted(set(failures)))


def _lower_bound_failures(metrics: TerminalHoldoutMetrics) -> tuple[str, ...]:
    failures: list[str] = []
    if any(value is None or value <= 0.0 for value in metrics.net_excess_lower_bounds[:2]):
        failures.append("net_excess_lower_bound_not_positive")
    if any(value is None or value <= 0.0 for value in metrics.bootstrap_lower_bounds[:2]):
        failures.append("bootstrap_lower_bound_not_positive")
    return tuple(failures)


def _return_gate_failures(metrics: TerminalHoldoutMetrics) -> tuple[str, ...]:
    failures: list[str] = []
    if metrics.evaluated_trade_dates < _MIN_DATES:
        failures.append("terminal_trade_dates_below_200")
    if metrics.capacity < metrics.baseline_capacity:
        failures.append("capacity_below_production_baseline")
    if any(value <= 0.0 for value in metrics.mean_net_excess_returns[:2]) or any(
        value <= 0.0 for value in metrics.paired_net_increments[:2]
    ):
        failures.append("net_excess_not_positive")
    failures.extend(_lower_bound_failures(metrics))
    if metrics.rank_ic is None or metrics.rank_ic <= 0.0:
        failures.append("rank_ic_not_positive")
    if metrics.top_bottom_quintile_spread is None or metrics.top_bottom_quintile_spread <= 0.0:
        failures.append("quintile_spread_not_positive")
    return tuple(failures)


def _risk_gate_failures(metrics: TerminalHoldoutMetrics) -> tuple[str, ...]:
    failures: list[str] = []
    if (
        metrics.severe_loss_rate is None
        or metrics.baseline_severe_loss_rate is None
        or metrics.severe_loss_rate > metrics.baseline_severe_loss_rate
    ):
        failures.append("severe_loss_rate_worse")
    if metrics.turnover > metrics.baseline_turnover:
        failures.append("turnover_increased")
    for index, bps in enumerate(SELECTION_COST_BPS[:2]):
        if metrics.maximum_drawdowns[index] > metrics.baseline_maximum_drawdowns[index]:
            failures.append(f"maximum_drawdown_worse_{bps}bp")
    if (
        metrics.mean_mae_atr20 is None
        or metrics.baseline_mean_mae_atr20 is None
        or metrics.mean_mae_atr20 < metrics.baseline_mean_mae_atr20
    ):
        failures.append("mae_atr20_worse")
    if (
        metrics.exit_untradable_rate is None
        or metrics.baseline_exit_untradable_rate is None
        or metrics.exit_untradable_rate > metrics.baseline_exit_untradable_rate
    ):
        failures.append("exit_untradable_rate_worse")
    return tuple(failures)


def _concentration_gate_failures(
    metrics: TerminalHoldoutMetrics, policy: ConstrainedOraclePolicy,
) -> tuple[str, ...]:
    failures: list[str] = []
    if metrics.maximum_stock_positive_fraction > 0.10 or metrics.top_five_positive_fraction > 0.30:
        failures.append("stock_concentration")
    if policy == _INDEPENDENT_REVIEW_POLICY and metrics.maximum_board_fraction > 0.60:
        failures.append("board_concentration")
    return tuple(failures)


def _empty_metrics() -> TerminalHoldoutMetrics:
    return TerminalHoldoutMetrics(
        evaluated_trade_dates=0,
        evaluated_rows=0,
        selected_rows=0,
        baseline_selected_rows=0,
        mean_net_excess_returns=(0.0, 0.0, 0.0),
        baseline_mean_net_excess_returns=(0.0, 0.0, 0.0),
        paired_net_increments=(0.0, 0.0, 0.0),
        net_excess_lower_bounds=(None, None, None),
        bootstrap_lower_bounds=(None, None, None),
        severe_loss_rate=None,
        baseline_severe_loss_rate=None,
        turnover=0.0,
        baseline_turnover=0.0,
        rank_ic=None,
        baseline_rank_ic=None,
        ndcg_at_6=None,
        baseline_ndcg_at_6=None,
        top_bottom_quintile_spread=None,
        baseline_top_bottom_quintile_spread=None,
        win_rate=0.0,
        baseline_win_rate=0.0,
        maximum_drawdowns=(0.0, 0.0, 0.0),
        baseline_maximum_drawdowns=(0.0, 0.0, 0.0),
        mean_mae_atr20=None,
        baseline_mean_mae_atr20=None,
        exit_untradable_rate=None,
        baseline_exit_untradable_rate=None,
        maximum_stock_positive_fraction=0.0,
        top_five_positive_fraction=0.0,
        maximum_board_fraction=0.0,
        maximum_industry_count=0,
        capacity=0.0,
        baseline_capacity=0.0,
    )


def _turnover(sets: list[frozenset[str]]) -> float:
    if not sets:
        return 0.0
    previous: frozenset[str] = frozenset()
    values: list[float] = []
    for current in sets:
        values.append(len(current - previous) / 6.0)
        previous = current
    return _mean(tuple(values))


def _mean(values: tuple[float, ...]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def _anchor(strategy: TerminalStrategy) -> str:
    return "15:00_unadjusted_point_in_time"


def _canonical_hash(value: object) -> str:
    return CanonicalDigest(value)


__all__ = [
    "TerminalDecision",
    "TerminalHoldoutEvaluation",
    "TerminalHoldoutMetrics",
    "TerminalHoldoutParentState",
    "TerminalHoldoutReport",
    "TerminalHoldoutRow",
    "TerminalStatus",
    "TerminalStrategy",
    "EvaluateTerminalHoldout",
    "ValidateTerminalRow",
]
