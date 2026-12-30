"""Return experiments. No production scores or evaluation labels are predictors."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import ROUND_HALF_UP, Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.prepared_reference import PreparedReferenceObservation
from trader.recommendation.domain.candidate.filters import BoardForCode
from trader.recommendation.domain.market.models import Board, MarketQuote
from trader.recommendation.domain.market.quote_freshness import QuoteSessionTimes
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.tomorrow_probability import TOMORROW_FEATURE_NAMES
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_factors import STUDY_FACTORS
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.domain.evaluation.study_schedule import StudyCandidate
from trader.training.domain.evaluation.study_selection import SelectStudySeats, StudyRanking

_TOMORROW_EXTRA = tuple(name for name in LOCAL_FACTORS if name != "close_location")


@dataclass(frozen=True, slots=True)
class ReturnCandidate(StudyCandidate):
    """Use only explicitly named factors, without the regular profile's implicit base columns."""

    @property
    def width(self) -> int:
        return len(self.factors)

    @property
    def base_factors(self) -> tuple[str, ...]:
        # close_in_range already represents close_location, including the flat-price case.
        extra = _TOMORROW_EXTRA if "close_in_range" in self.factors else LOCAL_FACTORS
        if self.factors[-len(extra):] != extra:
            raise ValueError("return_factor_order_invalid")
        return self.factors[:-len(extra)]

    @property
    def lookback(self) -> int:
        return max(factor.sessions for factor in STUDY_FACTORS if factor.name in self.factors) - 1

    def required_prior_sessions(self, v3_history_sessions: int) -> int:
        return self.lookback


def DailyReturnCandidate(
    plan: ResearchExecutionPlan, profile: ScoringProfileId, strategy: Strategy,
) -> ReturnCandidate:
    """Freeze the configured strategy-specific window and the unranked daily factor order."""
    if profile not in ("v1", "v2", "v3"):
        raise ValueError("return_daily_profile_invalid")
    target = plan.prediction_targets.for_profile(profile, strategy)
    window = plan.study_windows(profile, strategy)[0]
    base = TOMORROW_FEATURE_NAMES if strategy is Strategy.TOMORROW else (
        "return_1d", "return_3d", "return_10d", "qfq_average_amount_20d", "amount_to_20d_average",
    )
    extra = _TOMORROW_EXTRA if strategy is Strategy.TOMORROW else LOCAL_FACTORS
    factors = LOCAL_FACTORS if profile == "v1" else base + extra
    return ReturnCandidate(profile, target, "daily_return", window, factors)


def SignalCutoff(day: date) -> datetime:
    return datetime.combine(day, time(15), ZoneInfo("Asia/Shanghai"))


@dataclass(frozen=True, slots=True)
class ReturnQuotePolicy:
    max_age_seconds: float
    sessions: QuoteSessionTimes

    def __post_init__(self) -> None:
        if not isfinite(self.max_age_seconds) or self.max_age_seconds <= 0:
            raise ValueError("return_quote_age_invalid")


@dataclass(frozen=True, slots=True)
class ReturnReference:
    """Original same-cutoff evidence, kept out of the feature matrix."""

    code: str
    profile: ScoringProfileId
    strategy: Strategy
    cutoff: datetime
    probabilities: ReturnProbabilities
    order_value: float
    local_score: float | None

    def __post_init__(self) -> None:
        if not isfinite(self.order_value) or self.local_score is not None and not 0 <= self.local_score <= 100:
            raise ValueError("return_reference_invalid")


@dataclass(frozen=True, slots=True)
class ReturnSnapshot:
    """One as-of roster, including unpriced rows. Receipt times are maxima for the entire batch."""

    day: StudyDay
    observed_at: datetime
    st: tuple[HistoryStEvidence, ...]
    labels_received_at: datetime | None
    actions: tuple[tuple[str, RecommendationAction], ...] = ()
    quotes: tuple[MarketQuote, ...] | None = None
    references: tuple[ReturnReference, ...] = ()
    intraday_eligibility: tuple[tuple[str, bool], ...] = ()
    daily_label_maturity: date | None = None
    daily_reference: PreparedReferenceObservation | None = None

    def _verified_exclusions(self, members: frozenset[str]) -> frozenset[str]:
        """Only an on-time, identity-bound official reference can justify absent ST securities."""
        day = self.day
        coverage = day.qualification.coverage
        observation = self.daily_reference
        if observation is None:
            if coverage.official != coverage.matched:
                raise ValueError("return_roster_conflict")
            return frozenset()
        source = observation.reference
        if (
            self.quotes is not None or source.identity != day.qualification.reference_hash
            or observation.completed_at.date() != day.trade_date or observation.completed_at > self.observed_at
            or day.trade_date not in source.open_dates
        ):
            raise ValueError("return_reference_mismatch")
        official = {
            item.code: item for item in source.official_universe
            if item.listed_on <= day.trade_date and (item.delisted_on is None or day.trade_date < item.delisted_on)
        }
        allowed = frozenset(item.code for item in source.eligible_universe if item.code in official)
        excluded = members - allowed
        if (
            len(official) != coverage.official or not allowed <= members <= official.keys()
            or len(excluded) != coverage.st_excluded
            or any(official[row.code].board != row.board.value for row in day.rows)
            or self.st != tuple(item for item in source.st_evidence if item.code in members)
        ):
            raise ValueError("return_roster_conflict")
        return excluded

    def __post_init__(self) -> None:
        day = self.day
        codes = tuple(row.code for row in day.rows)
        members = frozenset(codes)
        coverage = day.qualification.coverage
        if self.daily_label_maturity is not None and (
            self.quotes is not None or self.references or self.actions or self.labels_received_at is not None
            or type(self.daily_label_maturity) is not date or self.daily_label_maturity <= day.trade_date
        ):
            raise ValueError("return_daily_maturity_invalid")
        if (
            coverage.identity_conflicts
            or day.qualification.reference_hash is not None and coverage.matched != coverage.listed
            or any(BoardForCode(row.code) is not row.board for row in day.rows)
        ):
            raise ValueError("return_roster_conflict")
        if self.quotes is not None:
            if (
                len(self.intraday_eligibility) != len(codes)
                or {code for code, _ in self.intraday_eligibility} != members
                or any(type(allowed) is not bool for _, allowed in self.intraday_eligibility)
            ):
                raise ValueError("return_intraday_eligibility_missing")
            if len({quote.code for quote in self.quotes}) != len(self.quotes) or any(
                quote.code not in members or quote.board is not BoardForCode(quote.code) for quote in self.quotes
            ):
                raise ValueError("return_quote_identity_invalid")
        elif self.intraday_eligibility or self.observed_at != SignalCutoff(day.trade_date):
            raise ValueError("return_daily_cutoff_invalid")
        excluded = self._verified_exclusions(members)
        eligible = dict(self.intraday_eligibility)
        unknown_daily = (
            not self.st and self.quotes is None and not self.actions and not self.references
            and day.qualification.reference_hash is None and coverage.st_unknown == len(codes)
        )
        if (
            self.observed_at.utcoffset() is None or self.observed_at > SignalCutoff(day.trade_date)
            or self.observed_at.astimezone(ZoneInfo("Asia/Shanghai")).date() != day.trade_date
            or day.d25_industries is not None
            or len({ref.code for ref in self.references}) != len(self.references)
            or any(ref.code not in members or ref.cutoff != self.observed_at for ref in self.references)
            or len(codes) != coverage.listed
            or not unknown_daily and (
                tuple(item.code for item in self.st) != codes
                or sum(item.status == "unknown" and item.code not in excluded for item in self.st) != coverage.st_unknown
                or any(item.checked_on > day.trade_date or (item.status == "ever_st" or item.code in excluded) and (
                       eligible[row.code] if self.quotes is not None else row.eligible
                   )
                   for row, item in zip(day.rows, self.st, strict=True))
            )
            or len({code for code, _ in self.actions}) != len(self.actions)
            or any(code not in members or not isinstance(action, RecommendationAction) for code, action in self.actions)
        ):
            raise ValueError("return_snapshot_invalid")


@dataclass(frozen=True, slots=True)
class ReturnSignal:
    code: str
    board: Board
    probability: float
    order_value: float
    action: RecommendationAction
    predicted_return_pct: float | None = None
    reference: ReturnReference | None = None

    def __post_init__(self) -> None:
        if (
            BoardForCode(self.code) is not self.board or not 0 <= self.probability <= 1
            or not isfinite(self.order_value)
            or self.predicted_return_pct is not None and not isfinite(self.predicted_return_pct)
        ):
            raise ValueError("return_signal_invalid")

    @property
    def display_value(self) -> Decimal:
        """Keep negative returns and defer rounding until display."""
        return Decimal(str(self.order_value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class ReturnRanking:
    trade_date: date
    signals: tuple[ReturnSignal, ...]
    seats: StudyRanking
    executable: tuple[str, ...]


def RankReturnSignals(trade_date: date, signals: tuple[ReturnSignal, ...]) -> ReturnRanking:
    ordered = tuple(sorted(signals, key=lambda item: (-item.order_value, item.code)))
    seats = SelectStudySeats(tuple((item.code, item.board) for item in ordered))
    executable = tuple(
        item.code for item in ordered
        if item.code in seats.selected and item.action is RecommendationAction.EXECUTABLE
    )
    return ReturnRanking(trade_date, ordered, seats, executable)
