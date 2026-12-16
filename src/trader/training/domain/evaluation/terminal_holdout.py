"""Pure, one-shot terminal holdout evaluation for Tomorrow and D25."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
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
    SCORING_PROFILE_IDS,
    TOMORROW_PROBABILITY_SCORE_SCALE,
    WEIGHTED_EVIDENCE_SCORE_SCALE,
    ScoringProfileId,
    TomorrowScoreScale,
)
from trader.training.domain.evaluation.research_registration import (
    CandidateResearchRegistration,
    IsSevereLoss,
    ValidateDailyProbabilityRanks,
)
from trader.training.domain.evaluation.paired_statistics import (
    PairedMovingBlockStatistics,
    PreregisteredBootstrapPlan,
)
from trader.training.domain.evaluation.selection_experiment import SELECTION_PORTFOLIO_POLICY, SELECTION_RESEARCH_IDENTITY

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
class TerminalHoldoutRow:
    """One point-in-time candidate row and its matched local-only control row."""

    trade_date: date
    code: str
    board: str
    industry: str
    market_state: str
    volatility_state: str
    liquidity_state: str
    actual_net_excess_returns: tuple[float, float, float]
    baseline_net_excess_returns: tuple[float, float, float]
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
    horizon_net_excess_returns: tuple[float, ...] = ()
    baseline_horizon_net_excess_returns: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if len(self.code) != 6 or not self.code.isdigit():
            raise ValueError("terminal holdout code must contain six digits")
        if self.board not in _BOARDS or not self.industry.strip() or len(self.industry) > 256:
            raise ValueError("terminal holdout identity is invalid")
        if not self.market_state or not self.volatility_state or not self.liquidity_state:
            raise ValueError("terminal holdout state labels are required")
        if len(self.actual_net_excess_returns) != 3 or len(self.baseline_net_excess_returns) != 3:
            raise ValueError("terminal holdout requires 20bp, 50bp and 100bp returns")
        values: tuple[float, ...] = (
            *self.actual_net_excess_returns,
            *self.baseline_net_excess_returns,
            *self.horizon_net_excess_returns,
            *self.baseline_horizon_net_excess_returns,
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
        if self.baseline_horizon_net_excess_returns and len(self.horizon_net_excess_returns) != len(
            self.baseline_horizon_net_excess_returns
        ):
            raise ValueError("terminal holdout horizon returns must be paired")
        if self.horizon_net_excess_returns and len(self.horizon_net_excess_returns) not in {4}:
            raise ValueError("terminal holdout horizon returns must contain T+2 through T+5")


def ValidateTerminalRow(strategy: TerminalStrategy, profile_id: ScoringProfileId, row: TerminalHoldoutRow) -> None:
    if row.severe_loss is not IsSevereLoss(strategy, row.mae_atr20):
        raise ValueError("terminal candidate severe-loss label conflicts with strategy MAE/ATR20")
    if row.baseline_severe_loss is not IsSevereLoss(strategy, row.baseline_mae_atr20):
        raise ValueError("terminal baseline severe-loss label conflicts with strategy MAE/ATR20")
    scale = TomorrowScoreScale(profile_id) if strategy == "tomorrow" else D25ScoreScale(profile_id)
    if scale == LEARNED_RANK_SCORE_SCALE:
        if row.event_rank_model_hash is None or _SHA256.fullmatch(row.event_rank_model_hash) is None:
            raise ValueError("terminal D25 V3 event ranking identity missing")
    elif row.event_rank_model_hash is not None:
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
    ndcg_at_6: float | None
    top_bottom_quintile_spread: float | None
    win_rate: float
    baseline_win_rate: float
    maximum_drawdown: float
    baseline_maximum_drawdown: float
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
            self.maximum_drawdown,
            self.baseline_maximum_drawdown,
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
                self.ndcg_at_6,
                self.top_bottom_quintile_spread,
                self.mean_mae_atr20,
                self.baseline_mean_mae_atr20,
                self.exit_untradable_rate,
                self.baseline_exit_untradable_rate,
            )
            if value is not None
        )
        if any(not math.isfinite(value) for value in all_values):
            raise ValueError("terminal holdout metrics must be finite")
        rates = (
            self.severe_loss_rate,
            self.baseline_severe_loss_rate,
            self.ndcg_at_6,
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
        if min(self.maximum_drawdown, self.baseline_maximum_drawdown, self.capacity, self.baseline_capacity) < 0.0:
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
        if self.status != "historical_validated" and not reasons:
            raise ValueError("non-validated terminal holdout requires a failure reason")
        if self.terminal_holdout_opened != bool(self.terminal_trade_dates):
            raise ValueError("terminal holdout opened state must match dates")
        object.__setattr__(self, "failure_reasons", reasons)
        object.__setattr__(self, "terminal_trade_dates", tuple(self.terminal_trade_dates))
        object.__setattr__(self, "content_hash", _canonical_hash(self))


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
    if evaluation.strategy == "d25" and D25ScoreScale(evaluation.profile_id) == MODEL_PREDICTION_RANK_SCORE_SCALE:
        ValidateDailyProbabilityRanks((row.trade_date, row.target_probability, row.ranking_score) for row in ordered)
    if evaluation.strategy == "d25" and any(
        len(item.horizon_net_excess_returns) != 4 or len(item.baseline_horizon_net_excess_returns) != 4
        for item in ordered
    ):
        raise ValueError("D25 terminal holdout requires paired T+2 through T+5 returns")
    dates = tuple(sorted({item.trade_date for item in ordered}))
    if len(dates) < _MIN_DATES:
        return _closed_report(
            evaluation,
            "historical_data_insufficient",
            ("terminal_trade_dates_below_200",),
        )
    if evaluation.research_identity == SELECTION_RESEARCH_IDENTITY:
        policy = SELECTION_PORTFOLIO_POLICY
    elif evaluation.research_identity == f"score_{evaluation.strategy}_historical_candidate":
        policy = _INDEPENDENT_REVIEW_POLICY
    else:
        raise ValueError("unrecognized terminal holdout research identity")
    metrics = _metrics(
        ordered,
        strategy=evaluation.strategy,
        policy=policy,
        bootstrap_block_days=evaluation.bootstrap_block_days or (10 if evaluation.strategy == "d25" else 5),
    )
    failures = _gate_failures(metrics, evaluation.strategy, policy)
    state_counts = dict(metrics.state_sample_counts)
    insufficient_state = any(state_counts.get(label, 0) < 40 for label in _REQUIRED_STATE_LABELS)
    if insufficient_state and "state_sample_below_40" not in failures:
        failures = tuple(sorted((*failures, "state_sample_below_40")))
    if insufficient_state:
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
class _TerminalMetricAccumulator:
    candidate_daily: list[tuple[float, float, float]] = field(default_factory=list)
    baseline_daily: list[tuple[float, float, float]] = field(default_factory=list)
    candidate_sets: list[frozenset[str]] = field(default_factory=list)
    baseline_sets: list[frozenset[str]] = field(default_factory=list)
    rank_ics: list[float] = field(default_factory=list)
    spreads: list[float] = field(default_factory=list)
    ndcgs: list[float] = field(default_factory=list)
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
) -> None:
    selected = tuple(row for row in day_rows if row.selected)
    baseline = tuple(row for row in day_rows if row.baseline_selected)
    _validate_daily_seats(selected, policy, "candidate")
    _validate_daily_seats(baseline, policy, "baseline")
    accumulator.candidate_sets.append(frozenset(row.code for row in selected))
    accumulator.baseline_sets.append(frozenset(row.code for row in baseline))
    accumulator.candidate_daily.append(_six_slot_returns(tuple(row.actual_net_excess_returns for row in selected)))
    accumulator.baseline_daily.append(_six_slot_returns(tuple(row.baseline_net_excess_returns for row in baseline)))
    _accumulate_terminal_risk(accumulator, selected, baseline)
    _accumulate_terminal_rank(accumulator, day_rows)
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
            accumulator.positive_by_code[row.code] += max(0.0, row.actual_net_excess_returns[0])
    if baseline:
        accumulator.baseline_severe_values.extend(float(row.baseline_severe_loss) for row in baseline)
        accumulator.baseline_mae_values.extend(row.baseline_mae_atr20 for row in baseline)
        accumulator.baseline_exit_untradable_values.extend(float(row.baseline_exit_untradable) for row in baseline)
    accumulator.capacities.append(math.fsum(row.capacity for row in selected))
    accumulator.baseline_capacities.append(math.fsum(row.baseline_capacity for row in baseline))


def _accumulate_terminal_rank(
    accumulator: _TerminalMetricAccumulator,
    day_rows: tuple[TerminalHoldoutRow, ...],
) -> None:
    pairs = tuple((row.ranking_score, row.actual_net_excess_returns[0]) for row in day_rows)
    value = PopulationSpearman(pairs)
    ndcg = _ndcg_at_6(day_rows)
    if ndcg is not None:
        accumulator.ndcgs.append(ndcg)
    if value is None:
        return
    accumulator.rank_ics.append(value)
    ordered = sorted(day_rows, key=lambda row: (-row.ranking_score, row.code))
    split = max(1, len(ordered) // 5)
    accumulator.spreads.append(
        _mean(tuple(row.actual_net_excess_returns[0] for row in ordered[:split]))
        - _mean(tuple(row.actual_net_excess_returns[0] for row in ordered[-split:]))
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
        tuple(math.fsum(row.baseline_horizon_net_excess_returns[index] for row in baseline) / 6.0 for index in range(4))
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
    rows: tuple[TerminalHoldoutRow, ...], *, strategy: TerminalStrategy, policy: ConstrainedOraclePolicy,
    bootstrap_block_days: int,
) -> TerminalHoldoutMetrics:
    grouped: dict[date, list[TerminalHoldoutRow]] = defaultdict(list)
    for row in rows:
        grouped[row.trade_date].append(row)
    accumulator = _TerminalMetricAccumulator()
    for day in sorted(grouped):
        _accumulate_terminal_day(accumulator, tuple(grouped[day]), policy)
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
        rank_ic=_mean(tuple(accumulator.rank_ics)) if accumulator.rank_ics else None,
        ndcg_at_6=_mean(tuple(accumulator.ndcgs)) if accumulator.ndcgs else None,
        top_bottom_quintile_spread=_mean(tuple(accumulator.spreads)) if accumulator.spreads else None,
        win_rate=sum(value[0] > 0.0 for value in accumulator.candidate_daily) / len(accumulator.candidate_daily),
        baseline_win_rate=sum(value[0] > 0.0 for value in accumulator.baseline_daily) / len(accumulator.baseline_daily),
        maximum_drawdown=_maximum_drawdown(tuple(value[0] for value in accumulator.candidate_daily)),
        baseline_maximum_drawdown=_maximum_drawdown(tuple(value[0] for value in accumulator.baseline_daily)),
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


def _ndcg_at_6(rows: tuple[TerminalHoldoutRow, ...]) -> float | None:
    actual = {row.code: row.actual_net_excess_returns[0] for row in rows}
    shift = min(0.0, min(actual.values()))
    ranked = sorted(rows, key=lambda row: (-row.ranking_score, row.code))[:6]
    ideal = sorted(rows, key=lambda row: (-actual[row.code], row.code))[:6]

    def discounted(values: list[TerminalHoldoutRow]) -> float:
        return math.fsum((actual[row.code] - shift) / math.log2(index + 2.0) for index, row in enumerate(values))

    ideal_value = discounted(ideal)
    return discounted(ranked) / ideal_value if ideal_value > 0.0 else None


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
        failures.append("turnover_increase_above_5_percent")
    if metrics.maximum_drawdown > metrics.baseline_maximum_drawdown:
        failures.append("maximum_drawdown_worse")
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
        ndcg_at_6=None,
        top_bottom_quintile_spread=None,
        win_rate=0.0,
        baseline_win_rate=0.0,
        maximum_drawdown=0.0,
        baseline_maximum_drawdown=0.0,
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
