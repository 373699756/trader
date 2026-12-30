"""Run one offline experiment against a pinned publication. No production writes or model adoption."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.research_commands import ReturnStudyCommand
from trader.training.application.return_evaluation import ReturnEvaluation
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.history_qualification import AggregateHistoryQualification
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import DailyReturnCandidate
from trader.training.domain.evaluation.study_inputs import MAX_STUDY_EVALUATION_SESSIONS
from trader.training.domain.evaluation.study_local import LOCAL_FACTORS
from trader.training.domain.evaluation.study_schedule import (
    RollingStudySplits,
    SequenceStudySplits,
    StudyEmbargoSessions,
    StudyEvaluationDates,
)
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.research.return_history import PublishedReturnHistory
from trader.training.infra.research.return_report import BuildReturnReport
from trader.training.infra.research.return_run import ReturnStudy, ReturnWorkspaceBytes, RunReturnStudy
from trader.training.infra.research.sequence_run import RunSequenceStudy, SequenceStudy, SequenceWorkspaceBytes
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import StudyFittingSettings


def _preflight(
    command: ReturnStudyCommand,
    plan: ResearchExecutionPlan,
    source: StudyHistory,
    capacity: int,
    implementation_hash: str,
) -> ReturnEvaluation:
    settings = plan.settings
    count = command.evaluation_days if command.evaluation_days is not None else settings.evaluation_sessions
    calendar = source.calendar
    strategies = frozenset((command.strategy,))
    evaluation = StudyEvaluationDates(calendar, (), count, plan, strategies=strategies)
    required = None
    if command.profile == "v5":
        sequence = settings.sequence_study
        extra = tuple(name for name in LOCAL_FACTORS if name not in sequence.factors) if sequence.compare_local else ()
        combined = replace(sequence, factors=sequence.factors + extra)
        window, prior = sequence.fit_sessions, combined.prior_sessions
        splits = SequenceStudySplits(command.strategy, calendar, evaluation, plan, extra_factors=extra)
        if splits:
            required = SequenceWorkspaceBytes(source.universe_size, splits[0], combined)
    else:
        candidate = DailyReturnCandidate(plan, command.profile, command.strategy)
        window, prior = candidate.window, candidate.lookback
        splits = RollingStudySplits(candidate, calendar, evaluation, 1, plan)
        if splits:
            required = ReturnWorkspaceBytes(source.universe_size, count, candidate, plan)
    available = len(calendar) - settings.terminal_holdout_sessions
    maximum = available - prior - window - settings.early_sessions - settings.calibration_sessions
    maximum -= 4 * StudyEmbargoSessions(settings, strategies)
    issue = None
    if required is None or len(evaluation) != count:
        issue = "return_study_dates_insufficient"
    elif required > capacity:
        issue = "training_memory_request_exceeds_budget"
    return ReturnEvaluation(
        command.profile, command.strategy, window, count, prior, len(calendar),
        min(MAX_STUDY_EVALUATION_SESSIONS, max(0, maximum)),
        calendar[available] if 0 <= available < len(calendar) else None,
        source.universe_size, source.snapshot_hash, plan.content_hash, implementation_hash,
        splits[0] if splits else None, required, capacity, issue,
    )


def EvaluatePublishedReturns(
    command: ReturnStudyCommand,
    plan: ResearchExecutionPlan,
    source: StudyHistory,
    budget: TrainingMemoryBudget,
    *,
    settings: StudyFittingSettings,
    implementation_hash: str,
    cancel_requested: Callable[[], bool],
) -> ReturnEvaluation:
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    check()
    source.check_publication()
    report = _preflight(command, plan, source, budget.capacity_bytes, implementation_hash)
    split = report.split
    if not command.fit or report.issue is not None or split is None:
        return report
    target = plan.prediction_targets.for_profile(command.profile, command.strategy)
    with PublishedReturnHistory(source, plan, target, split, lookback=report.prior_sessions) as history:
        study: ReturnStudy | SequenceStudy
        try:
            if command.profile == "v5":
                study = RunSequenceStudy(
                    command.strategy, plan=plan, calendar=source.calendar, evaluation=split.evaluation,
                    universe_size=source.universe_size, snapshot=history.snapshot, budget=budget, check=check,
                )
            else:
                study = RunReturnStudy(
                    command.profile, command.strategy, plan=plan, settings=settings, calendar=source.calendar,
                    evaluation=split.evaluation, universe_size=source.universe_size, snapshot=history.snapshot,
                    budget=budget, check=check,
                )
        except StudyAlgorithmUnavailableError as exc:
            return replace(report, issue=str(exc))
        if study.split != split:
            raise ValueError("return_evaluation_split_changed")
        trials = BuildReturnReport(study, outcomes=history.evaluation_labels, check=check)
        qualification = AggregateHistoryQualification(history.qualifications)
        # The other horizon is outside this experiment. In particular a Tomorrow
        # reader never requests D+2 through D+5 merely to populate diagnostics.
        unrelated = "d25_labels_incomplete" if command.strategy is Strategy.TOMORROW else "tomorrow_labels_incomplete"
        qualification = replace(
            qualification, failure_reasons=tuple(reason for reason in qualification.failure_reasons if reason != unrelated),
        )
        check()
    return replace(
        report, qualification=qualification, trials=trials,
        tomorrow_raw_qfq_conflicts=history.tomorrow_raw_qfq_conflicts,
    )
