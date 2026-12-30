"""Read a published daily proxy for one return experiment, without reconstructing a live decision."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import date
from itertools import pairwise
from types import TracebackType

from trader.download.domain.history_reference import HistoryStEvidence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.history_qualification import HistoryDayQualification
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import ReturnSnapshot, SignalCutoff
from trader.training.domain.evaluation.study_inputs import StudyDay, StudySecurity
from trader.training.domain.evaluation.study_schedule import StudyEmbargoSessions, StudyEvaluationDates, StudySplit
from trader.training.domain.evaluation.study_selection import StudyRealization
from trader.training.infra.research.study_history import StudyHistory


def _realization(row: StudySecurity, target: PredictionTarget) -> StudyRealization:
    hit = row.hit(target)
    # A raw/adjusted hit disagreement disqualifies the return too. Confirmed suspensions retain a miss.
    realized = row.realized(target.strategy) if hit is not None else None
    return StudyRealization(row.code, hit, realized, row.resumed, row.resumed_after_inferred)


def _raw_qfq_conflicts(day: StudyDay, target: PredictionTarget) -> int:
    """Keep the qualification denominator of eligible securities before heat filtering."""
    if target.strategy is not Strategy.TOMORROW:
        return 0
    return sum(
        row.eligible and row.tomorrow_raw_return_pct is not None and row.tomorrow_return_pct is not None
        and row.hit(target) is None
        for row in day.rows
    )


def _signal_evidence(day: HistoryDayQualification) -> HistoryDayQualification:
    """Only outcome coverage may change when the publication is read for settlement."""
    coverage = replace(
        day.coverage,
        tomorrow_priced=0,
        tomorrow_raw_comparable=0,
        tomorrow_suspended=0,
        tomorrow_immature=0,
        d25_priced=0,
        d25_immature=0,
    )
    return replace(day, coverage=coverage)


class PublishedReturnHistory:
    """One chronological pass through the fold, then a separate evaluation-only outcome pass."""

    def __init__(
        self, source: StudyHistory, plan: ResearchExecutionPlan, target: PredictionTarget, split: StudySplit,
        *, lookback: int,
    ) -> None:
        if source.industry_receipt is not None:
            raise ValueError("return_current_industry_forbidden")
        strategy = target.strategy
        calendar = source.calendar
        positions = {day: index for index, day in enumerate(calendar)}
        dates = split.dates
        groups = (split.fitting, split.early, split.calibration, split.evaluation)
        horizon = 1 if strategy is Strategy.TOMORROW else 5
        strategies = frozenset((strategy,))
        gap = max(horizon, StudyEmbargoSessions(plan.settings, strategies))
        if (
            type(lookback) is not int or lookback < 1 or not all(groups)
            or dates != tuple(sorted(set(dates))) or not set(dates) <= positions.keys()
            or positions[dates[0]] < lookback
            or any(positions[left[-1]] + gap >= positions[right[0]] for left, right in pairwise(groups))
        ):
            raise ValueError("return_split_invalid")
        StudyEvaluationDates(calendar, split.evaluation, len(split.evaluation), plan, strategies=strategies)
        if dates[-1] > source.label_cutoff or positions[dates[-1]] + horizon >= (
            len(calendar) - plan.settings.terminal_holdout_sessions
        ):
            raise ValueError("return_labels_not_mature")
        self._source = source
        self._target = target
        self._conflicts = 0
        self._horizon = horizon
        self._dates = dates
        self._positions = positions
        self._evaluation = split.evaluation
        self._stream = source.observations(
            dates, lookback=lookback, horizon=horizon, blind_from=split.evaluation[0],
        )
        self._qualifications: list[HistoryDayQualification] = []
        self._active: bool | None = None
        self._settled = False

    def __enter__(self) -> PublishedReturnHistory:
        if self._active is not None:
            raise ValueError("return_history_already_used")
        self._source.check_publication()
        self._active = True
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None,
    ) -> None:
        self._active = False
        self._stream.close()
        if exc_type is None:
            self._source.check_publication()

    @property
    def qualifications(self) -> tuple[HistoryDayQualification, ...]:
        """Evaluation counts remain blind until the complete settlement pass succeeds."""
        return tuple(self._qualifications)

    @property
    def tomorrow_raw_qfq_conflicts(self) -> int | None:
        """Count eligible stock-days across all four periods only after successful settlement."""
        return self._conflicts if self._settled and self._target.strategy is Strategy.TOMORROW else None

    def snapshot(self, day: date) -> ReturnSnapshot:
        cursor = len(self._qualifications)
        if not self._active or cursor >= len(self._dates) or self._dates[cursor] != day:
            raise ValueError("return_history_order_invalid")
        observed, reference = next(self._stream)
        if observed.trade_date != day:
            raise ValueError("return_history_order_invalid")
        maturity = None
        if day < self._evaluation[0]:
            maturity = self._source.calendar[self._positions[day] + self._horizon]
        st: tuple[HistoryStEvidence, ...] = ()
        if reference is not None:
            members = {row.code for row in observed.rows}
            st = tuple(item for item in reference.reference.st_evidence if item.code in members)
        # Daily prices prove the market session only. No receipt timestamp, live eligibility,
        # original probabilities, actions or intraday quote is present in this publication.
        snapshot = ReturnSnapshot(
            observed,
            SignalCutoff(day),
            st,
            labels_received_at=None,
            daily_label_maturity=maturity,
            daily_reference=reference,
        )
        if maturity is not None:
            self._conflicts += _raw_qfq_conflicts(observed, self._target)
        self._qualifications.append(observed.qualification)
        if len(self._qualifications) == len(self._dates):
            self._stream.close()
        return snapshot

    def evaluation_labels(self, target: PredictionTarget) -> tuple[tuple[date, tuple[StudyRealization, ...]], ...]:
        if not self._active or self._settled or len(self._qualifications) != len(self._dates):
            raise ValueError("return_evaluation_not_ready")
        if target != self._target:
            raise ValueError("return_evaluation_target_mismatch")
        labels = []
        settled = []
        conflicts = 0
        blind = self._qualifications[-len(self._evaluation):]
        # One preceding market day suffices for resumption flags and the Tencent close proxy.
        with closing(self._source.observations(self._evaluation, lookback=1, horizon=self._horizon)) as stream:
            for expected, (day, _) in zip(blind, stream, strict=True):
                if _signal_evidence(expected) != _signal_evidence(day.qualification):
                    raise ValueError("study_daily_evidence_changed")
                conflicts += _raw_qfq_conflicts(day, target)
                settled.append(day.qualification)
                labels.append((day.trade_date, tuple(_realization(row, target) for row in day.rows)))
        self._source.check_publication()
        self._qualifications[-len(settled):] = settled
        self._conflicts += conflicts
        self._settled = True
        return tuple(labels)
