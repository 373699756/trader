"""Freeze daily proxy experiment identities and memory demand before reading labels."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from trader.recommendation.domain.market.feature_contracts import V2_D25_MAX_HISTORY, BuildV2D25Features
from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_inputs import HEAT_GROUPS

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
TCN_BATCH_ROWS = 256
KRONOS_FEATURE_LIMIT = 128
CORE_FACTORS = (
    "return_3d", "return_5d", "return_10d", "return_20d", "close_location",
    "volume_to_5d_average", "volatility_20d", "upper_shadow_ratio",
)


def StudyCalibrationDays(method: str) -> int:
    if method not in CALIBRATIONS:
        raise ValueError("study_calibration_unknown")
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

    @property
    def calibration_days(self) -> int:
        return StudyCalibrationDays(self.calibration)

    @property
    def width(self) -> int:
        base = 6 if self.target.strategy is Strategy.TOMORROW else {
            "v1": 10, "v2": len(BuildV2D25Features(self.v2_history_sessions).model.names), "v3": 5, "v5": 5,
        }[self.profile]
        return base + len(self.factors) + (360 if self.profile == "v5" else 0)

    @property
    def lookback(self) -> int:
        return 251 if self.target.strategy is Strategy.D25 and self.profile == "v1" else 120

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


def StudyEvaluationDates(
    calendar: tuple[date, ...], requested: tuple[date, ...], count: int, plan: ResearchExecutionPlan,
) -> tuple[date, ...]:
    if (
        not 1 <= count <= 366 or len(requested) > 366 or tuple(sorted(set(requested))) != requested
        or tuple(sorted(set(calendar))) != calendar
    ):
        raise ValueError("study_calendar_invalid")
    gap = max(plan.settings.tomorrow_embargo_sessions, plan.settings.d25_embargo_sessions)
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
    if not 1 <= folds <= 12 or candidate.window not in plan.settings.candidates_for(candidate.profile):
        raise ValueError("study_window_not_registered")
    if len(evaluation) < folds:
        return ()
    if StudyEvaluationDates(calendar, evaluation, len(evaluation), plan) != evaluation:
        raise ValueError("study_evaluation_identity_invalid")
    gap = (plan.settings.tomorrow_embargo_sessions if candidate.target.strategy is Strategy.TOMORROW
           else plan.settings.d25_embargo_sessions)
    result = []
    for index in range(folds):
        test = evaluation[len(evaluation) * index // folds:len(evaluation) * (index + 1) // folds]
        stop = calendar.index(test[0]) - gap
        start = stop - candidate.calibration_days
        early_stop = start - gap
        early_start = early_stop - 20
        fit_stop = early_start - gap
        fit_start = fit_stop - candidate.window
        if fit_start < 0:
            return ()
        result.append(StudySplit(
            calendar[fit_start:fit_stop], calendar[early_start:early_stop], calendar[start:stop], test,
        ))
    return tuple(result)


def StudySequenceOffsets(calendar: tuple[date, ...], dates: tuple[date, ...]) -> tuple[int, ...]:
    """Locate each signal's history by trading session. Disjoint windows share no steps."""
    positions = {day: index for index, day in enumerate(calendar)}
    if not dates or any(day not in positions for day in dates):
        raise ValueError("study_sequence_dates_invalid")
    offsets = [0]
    for previous, current in zip(dates, dates[1:]):
        gap = positions[current] - positions[previous]
        if gap <= 0:
            raise ValueError("study_sequence_dates_invalid")
        offsets.append(offsets[-1] + min(SEQUENCE_STEPS, gap))
    return tuple(offsets)


def StudyWorkspaceBytes(
    universe: int,
    evaluation_days: int,
    candidate: StudyCandidate | None,
    *,
    scan_lookback: int = 120,
    splits: tuple[StudySplit, ...] = (),
    calendar: tuple[date, ...] = (),
) -> int:
    """Bound one rolling history, dense numeric storage, worker scratch and retained control statistics."""
    if universe < 0 or evaluation_days < 0:
        raise ValueError("study_capacity_input_invalid")
    # Each history point retains scalar fields and its position, never an all-date Python row matrix.
    lookback = scan_lookback if candidate is None else candidate.lookback
    rolling = universe * ((lookback + 8) * 864 + 4096)
    if candidate is None:
        return rolling + 64 * 1024**2
    days = candidate.window + 20 + candidate.calibration_days + evaluation_days
    width = candidate.width
    # Float32 predictors plus labels, date, industry, regime, response and model-dependent copies.
    row_bytes = width * 4 + (18 if candidate.profile == "v3" else 14)
    scratch = 384 * 1024**2 if candidate.profile == "v5" else 192 * 1024**2
    retained = rolling + scratch + universe * evaluation_days * 720
    if candidate.profile == "v5":
        # Reserve each stock's largest calendar span, including embargoes and non-contiguous dates.
        # Without a pinned schedule, every window could be disjoint.
        if any(
            len(split.fitting) > candidate.window or len(split.early) > 20
            or len(split.calibration) > candidate.calibration_days or len(split.evaluation) > evaluation_days
            for split in splits
        ):
            raise ValueError("study_capacity_input_invalid")
        steps = max(
            (StudySequenceOffsets(calendar, split.dates)[-1] + SEQUENCE_STEPS for split in splits),
            default=days * SEQUENCE_STEPS,
        )
        step_bytes = len(SEQUENCE_CHANNELS) * 4
        # Keep one int64 offset per row plus two intp index vectors and eight bytes for masks/labels.
        dense = universe * (steps * step_bytes + days * (row_bytes - SEQUENCE_STEPS * step_bytes + 8 + 24))
        # Tomorrow's auxiliary head also constructs same-day means and excess returns.
        auxiliary = universe * candidate.window * 32 if candidate.algorithm == "tcn_auxiliary" else 0
        # Raw scores, calibration design, weighted design, labels, sort buffers and outputs.
        predictions = universe * (candidate.calibration_days + evaluation_days) * 16 * 8
        # Gather, context, transforms and normalized inputs never exceed one batch each.
        # Fixed CPU runtime and 5/20/60-step autograd activations are in the V5 scratch above.
        extra = {"tcn_regime": 3, "kronos_mini": KRONOS_FEATURE_LIMIT}.get(candidate.algorithm, 0)
        batch = TCN_BATCH_ROWS * (width + extra) * 8 * 8
        # Each stock keeps its last Python sequence and references to the original points.
        return retained + dense + auxiliary + predictions + batch + universe * 16 * 1024
    if candidate.profile == "v1":
        design_width = width + (len(INTERACTION_PAIRS) if candidate.algorithm == "logistic_interactions" else 0)
        # One shared input spans the four partitions. A regime expert takes one additional slice at a time.
        dense = universe * days * row_bytes * (2 if candidate.algorithm == "logistic_experts" else 1)
        # Fitting retains the transformed matrix, bias-augmented design, weighted design and row vectors.
        fitting = universe * candidate.window * 8 * (3 * (design_width + 1) + 8)
        # Prediction needs only one working batch in addition to score and calibration vectors.
        predictions = universe * (candidate.calibration_days + evaluation_days)
        batch = min(predictions, max(universe, LOGISTIC_BATCH_ROWS))
        # The history iterator and last population are released before fitting creates its designs.
        # Keep the matrix, retained forecasts and worker reserve in both peak phases.
        rank_windows = universe * 32 * 1024 if candidate.target.strategy is Strategy.D25 else 0
        workspace = max(rolling + rank_windows, fitting + 8 * (10 * predictions + 3 * batch * design_width))
        return scratch + universe * evaluation_days * 720 + dense + workspace
    return retained + universe * days * row_bytes * 3
