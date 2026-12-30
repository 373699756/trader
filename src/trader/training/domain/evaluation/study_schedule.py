"""Freeze daily proxy experiment identities and memory demand before reading labels."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date

from trader.recommendation.domain.market.feature_contracts import V2_D25_MAX_HISTORY, BuildV2D25Features
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_HISTORY_SESSIONS
from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan, ResearchSettings
from trader.training.domain.evaluation.study_factors import STUDY_FACTORS
from trader.training.domain.evaluation.study_inputs import HEAT_GROUPS, MAX_STUDY_EVALUATION_SESSIONS

CALIBRATIONS = ("production", "logistic_20", "logistic_60", "logistic_120", "isotonic")
INTERACTION_PAIRS = (
    ("industry_strength", "amount_to_20d_average"),
    ("breakout_deviation_pct", "volume_to_5d_average"),
    ("market_breadth", "relative_strength_5d"),
    ("volatility_compression", "breakout_20d"),
    ("return_5d", "upper_shadow_ratio"),
)
INTERACTION_FACTORS = tuple(dict.fromkeys(name for pair in INTERACTION_PAIRS for name in pair))
LOGISTIC_BATCH_ROWS = 4096
CORE_FACTORS = (
    "return_3d", "return_5d", "return_10d", "return_20d", "close_location",
    "volume_to_5d_average", "volatility_20d", "upper_shadow_ratio",
)


def StudyCalibrationDays(method: str, settings: ResearchSettings) -> int:
    if method not in CALIBRATIONS:
        raise ValueError("study_calibration_unknown")
    if method == "production":
        return settings.calibration_sessions
    if method in {"isotonic", "logistic_120"}:
        return 120
    return 60 if method == "logistic_60" else 20


@dataclass(frozen=True, slots=True)
class StudyCandidate:
    profile: ScoringProfileId
    target: PredictionTarget
    algorithm: str
    window: int
    factors: tuple[str, ...]
    calibration: str = "production"
    group: str = "B"
    local_rule: str = "full"
    change: str = "control"
    v2_history_sessions: int = V2_D25_MAX_HISTORY

    def __post_init__(self) -> None:
        if (self.window < 1 or self.group not in HEAT_GROUPS or self.calibration not in CALIBRATIONS
                or self.local_rule not in {"full", "no_risk", "equal", "probability", "rolling", "no_trend",
                                           "no_close_location", "with_industry", "with_financial"}
                or self.local_rule != "full" and self.profile != "v1"
                or len(self.factors) != len(set(self.factors))):
            raise ValueError("study_candidate_invalid")

    def required_prior_sessions(self, v3_history_sessions: int) -> int:
        """Count only bars needed before the first signal, independently of rolling cache capacity."""
        if self.profile == "v5":
            prior = SEQUENCE_STEPS + 1  # Base close and all completed sequence steps.
        elif self.target.strategy is Strategy.TOMORROW:
            prior = 0
        elif self.profile == "v1":
            prior = LEARNED_RANK_HISTORY_SESSIONS
        elif self.profile == "v2":
            prior = self.v2_history_sessions
        else:
            prior = v3_history_sessions
        # The factor catalog counts the signal itself.
        for factor in STUDY_FACTORS:
            if factor.name in self.factors:
                prior = max(prior, factor.sessions - 1)
        return prior

    @property
    def width(self) -> int:
        base = 6 if self.target.strategy is Strategy.TOMORROW else {
            "v1": 10, "v2": len(BuildV2D25Features(self.v2_history_sessions).model.names), "v3": 5, "v5": 5,
        }[self.profile]
        return base + len(self.factors) + (SEQUENCE_STEPS * len(SEQUENCE_CHANNELS) if self.profile == "v5" else 0)

    @property
    def lookback(self) -> int:
        if self.target.strategy is Strategy.D25 and self.profile == "v1":
            return LEARNED_RANK_HISTORY_SESSIONS
        return 120

    @property
    def trial_key(self) -> str:
        if self.change == "algorithm":
            return self.algorithm
        if self.change == "local_rule":
            return self.local_rule
        if self.change == "calibration":
            return self.calibration
        if self.change == "window":
            return f"window_{self.window}"
        if self.change == "heat":
            return self.group
        return self.change

    @property
    def identifier(self) -> str:
        return "_".join((
            self.profile, self.target.strategy.value, self.change, self.algorithm, str(self.window),
            self.group, self.calibration, self.local_rule,
        ))


@dataclass(frozen=True, slots=True)
class StudySplit:
    fitting: tuple[date, ...]
    early: tuple[date, ...]
    calibration: tuple[date, ...]
    evaluation: tuple[date, ...]

    @property
    def dates(self) -> tuple[date, ...]:
        return self.fitting + self.early + self.calibration + self.evaluation


def StudyEmbargoSessions(settings: ResearchSettings, strategies: frozenset[Strategy]) -> int:
    """Only a joint evaluation needs the more restrictive gap of both strategies."""
    if not strategies or not strategies <= {Strategy.TOMORROW, Strategy.D25}:
        raise ValueError("study_strategy_invalid")
    return max(
        settings.tomorrow_embargo_sessions if strategy is Strategy.TOMORROW else settings.d25_embargo_sessions
        for strategy in strategies
    )


def StudyEvaluationDates(
    calendar: tuple[date, ...], requested: tuple[date, ...], count: int, plan: ResearchExecutionPlan,
    *, strategies: frozenset[Strategy],
) -> tuple[date, ...]:
    if (
        not 1 <= count <= MAX_STUDY_EVALUATION_SESSIONS or len(requested) > MAX_STUDY_EVALUATION_SESSIONS
        or tuple(sorted(set(requested))) != requested
        or tuple(sorted(set(calendar))) != calendar
    ):
        raise ValueError("study_calendar_invalid")
    gap = StudyEmbargoSessions(plan.settings, strategies)
    # Keep even the last evaluation's D+5 label outside the reserved terminal interval.
    available = calendar[:max(0, len(calendar) - plan.settings.terminal_holdout_sessions - gap)]
    if requested:
        if not set(requested) <= set(available):
            raise ValueError("study_dates_outside_development_period")
        return requested
    return available[-count:]


def RollingStudySplits(
    candidate: StudyCandidate, calendar: tuple[date, ...], evaluation: tuple[date, ...],
    folds: int, plan: ResearchExecutionPlan,
) -> tuple[StudySplit, ...]:
    if not 1 <= folds <= 12 or candidate.window not in plan.study_windows(candidate.profile, candidate.target.strategy):
        raise ValueError("study_window_not_registered")
    return _study_splits(
        candidate.target.strategy, calendar, evaluation, folds, plan, candidate.window,
        candidate.required_prior_sessions(plan.v3_history_sessions),
        StudyCalibrationDays(candidate.calibration, plan.settings),
    )


def SequenceStudySplits(
    strategy: Strategy, calendar: tuple[date, ...], evaluation: tuple[date, ...], plan: ResearchExecutionPlan,
    *, extra_factors: tuple[str, ...] = (),
) -> tuple[StudySplit, ...]:
    """Use the separate sequence experiment window, never the production V5 fitting dates."""
    sequence = plan.settings.sequence_study
    combined = replace(sequence, factors=sequence.factors + extra_factors)
    return _study_splits(
        strategy, calendar, evaluation, 1, plan, sequence.fit_sessions,
        combined.prior_sessions, plan.settings.calibration_sessions,
    )


def _study_splits(
    strategy: Strategy, calendar: tuple[date, ...], evaluation: tuple[date, ...],
    folds: int, plan: ResearchExecutionPlan, window: int, prior: int, calibration_days: int,
) -> tuple[StudySplit, ...]:
    if len(evaluation) < folds:
        return ()
    strategies = frozenset((strategy,))
    if StudyEvaluationDates(calendar, evaluation, len(evaluation), plan, strategies=strategies) != evaluation:
        raise ValueError("study_evaluation_identity_invalid")
    gap = StudyEmbargoSessions(plan.settings, strategies)
    result = []
    for index in range(folds):
        test = evaluation[len(evaluation) * index // folds:len(evaluation) * (index + 1) // folds]
        stop = calendar.index(test[0]) - gap
        start = stop - calibration_days
        early_stop = start - gap
        early_start = early_stop - plan.settings.early_sessions
        fit_stop = early_start - gap
        fit_start = fit_stop - window
        if fit_start < prior:
            return ()
        result.append(StudySplit(
            calendar[fit_start:fit_stop], calendar[early_start:early_stop], calendar[start:stop], test,
        ))
    return tuple(result)


def StudyWorkspaceBytes(
    universe: int,
    evaluation_days: int,
    candidate: StudyCandidate | None,
    *,
    settings: ResearchSettings,
    scan_lookback: int = 120,
) -> int:
    """Bound one rolling history, dense numeric storage, worker scratch and retained control statistics."""
    if universe < 0 or evaluation_days < 0:
        raise ValueError("study_capacity_input_invalid")
    # Each history point retains scalar fields and its position, never an all-date Python row matrix.
    lookback = scan_lookback if candidate is None else candidate.lookback
    rolling = universe * ((lookback + 8) * 864 + 4096)
    if candidate is None or candidate.profile == "v5":
        return rolling + 64 * 1024**2
    calibration_days = StudyCalibrationDays(candidate.calibration, settings)
    days = candidate.window + settings.early_sessions + calibration_days + evaluation_days
    width = candidate.width
    # Float32 predictors plus labels, date, industry, regime, response and model-dependent copies.
    row_bytes = width * 4 + (18 if candidate.profile == "v3" else 14)
    scratch = 192 * 1024**2
    retained = rolling + scratch + universe * evaluation_days * 720
    if candidate.profile == "v1":
        design_width = width + (len(INTERACTION_PAIRS) if candidate.algorithm == "logistic_interactions" else 0)
        # One shared input spans the four partitions. A regime expert takes one additional slice at a time.
        dense = universe * days * row_bytes * (2 if candidate.algorithm == "logistic_experts" else 1)
        # Fitting retains the transformed matrix, bias-augmented design, weighted design and row vectors.
        fitting = universe * candidate.window * 8 * (3 * (design_width + 1) + 8)
        # Prediction needs only one working batch in addition to score and calibration vectors.
        predictions = universe * (calibration_days + evaluation_days)
        batch = min(predictions, max(universe, LOGISTIC_BATCH_ROWS))
        # The history iterator and last population are released before fitting creates its designs.
        # Keep the matrix, retained forecasts and worker reserve in both peak phases.
        rank_windows = universe * 32 * 1024 if candidate.target.strategy is Strategy.D25 else 0
        workspace = max(rolling + rank_windows, fitting + 8 * (10 * predictions + 3 * batch * design_width))
        return scratch + universe * evaluation_days * 720 + dense + workspace
    return retained + universe * days * row_bytes * 3
