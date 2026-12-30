"""Register, audit and (only on request) fit daily development experiments."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import date
from typing import Protocol

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import DEFAULT_PROFILES
from trader.training.application.factor_study import ExecuteFactorStudy, FactorStudyReport
from trader.training.application.research_commands import DailyStudyCommand, KronosEvidence
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.baseline_training import BaselineTraining
from trader.training.domain.evaluation.history_qualification import (
    AggregateHistoryQualification,
    HistoryDayQualification,
    HistoryQualification,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_factors import STUDY_FACTOR_NAMES
from trader.training.domain.evaluation.study_inference import MINIMUM_REGIME_DAYS, EvaluateStudyFamily, StudyInference
from trader.training.domain.evaluation.study_inputs import HEAT_GROUPS, StudyDay, StudyIndustryReceipt
from trader.training.domain.evaluation.study_metrics import CandidateMetrics, MeasureCandidate
from trader.training.domain.evaluation.study_run import StudyInputCoverage, StudyRun
from trader.training.domain.evaluation.study_schedule import (
    CALIBRATIONS,
    CORE_FACTORS,
    INTERACTION_FACTORS,
    RollingStudySplits,
    StudyCandidate,
    StudyEvaluationDates,
    StudySplit,
    StudyWorkspaceBytes,
)
from trader.training.domain.evaluation.study_selection import HeatDay, ObserveHeat


class StudyHistoryPort(Protocol):
    calendar: tuple[date, ...]
    universe_size: int
    snapshot_hash: str
    industry_receipt: StudyIndustryReceipt | None

    def days(self, dates: tuple[date, ...], *, lookback: int = 120) -> Iterator[StudyDay]: ...


class StudyRunnerPort(Protocol):
    @property
    def kronos_evidence(self) -> KronosEvidence | None: ...

    def algorithms(self, profile: ScoringProfileId, strategy: Strategy) -> tuple[str, ...]: ...

    def audit(self, day: StudyDay, candidate: StudyCandidate, check: Callable[[], None]) -> StudyInputCoverage: ...

    def run(
        self, candidate: StudyCandidate, splits: tuple[StudySplit, ...], required: int, check: Callable[[], None],
    ) -> StudyRun: ...


@dataclass(frozen=True, slots=True)
class StudyExecution:
    candidate: StudyCandidate
    splits: tuple[StudySplit, ...]
    required_bytes: int
    heat: tuple[HeatDay, ...]
    unavailable: str | None
    elapsed_seconds: float | None = None
    metrics: CandidateMetrics | None = None
    inference: StudyInference | None = None
    input_coverage: tuple[StudyInputCoverage, ...] = ()

    @property
    def passed(self) -> bool:
        return bool(
            self.metrics is not None and not self.metrics.issues and self.inference is not None
            and self.inference.proxy_passed
        )


@dataclass(frozen=True, slots=True)
class DevelopmentRegimes:
    declining: int
    neutral: int
    rising: int
    signal_only_no_labels: bool = False

    @property
    def sufficient(self) -> bool:
        return min(self.declining, self.neutral, self.rising) >= MINIMUM_REGIME_DAYS


@dataclass(frozen=True, slots=True)
class DailyStudyReport:
    kind: str
    registration_hash: str
    implementation_hash: str
    source_hash: str
    plan_hash: str
    dates: tuple[date, ...]
    capacity_bytes: int
    scan_bytes: int
    qualification: HistoryQualification
    factors: FactorStudyReport | None
    training: BaselineTraining | None
    results: tuple[StudyExecution, ...]
    gaps: tuple[str, ...]
    fit_requested: bool
    confirmation_hash: str | None
    kronos: KronosEvidence | None = None
    industry_receipt: StudyIndustryReceipt | None = None
    development_regimes: DevelopmentRegimes | None = None

    @property
    def complete(self) -> bool:
        return not self.gaps and bool(self.dates)


def _families(
    command: DailyStudyCommand, plan: ResearchExecutionPlan, runner: StudyRunnerPort,
) -> tuple[tuple[StudyCandidate, ...], ...]:
    allowed_profiles = DEFAULT_PROFILES if command.fit else SCORING_PROFILE_IDS
    if (
        command.kind not in {"heat", "qualification", "models", "factors"}
        or len(set(command.features)) != len(command.features) or not set(command.features) <= set(STUDY_FACTOR_NAMES)
        or not command.profiles or not set(command.profiles) <= set(allowed_profiles)
        or len(set(command.profiles)) != len(command.profiles)
        or len(set(command.algorithms)) != len(command.algorithms) or not 1 <= command.folds <= 12
        or command.kind != "models" and (command.algorithms or command.window is not None or command.confirm_days or command.trials)
        or len(set(command.trials)) != len(command.trials) or len(command.trials) > 3
        or command.trials and (
            command.algorithms or command.window is not None or command.features and "features" not in command.trials
        )
        or command.kind in {"factors", "qualification"} and command.fit
        or command.kind == "heat" and command.profiles != allowed_profiles
        or command.confirm_days < 0 or command.confirm_days and not command.fit
    ):
        raise ValueError("study_registration_invalid")
    if command.kind in {"factors", "qualification"}:
        return ()
    families = []
    known: set[str] = set()
    registered: set[str] = set()
    for profile in command.profiles:
        windows = plan.settings.candidates_for(profile)
        window = {"v1": 750, "v2": 1000, "v3": 750, "v5": 61}[profile]
        if window not in windows or command.window is not None and command.window not in windows:
            raise ValueError("study_window_not_registered")
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            algorithms = runner.algorithms(profile, strategy)
            known.update(algorithms)
            target = plan.prediction_targets.for_profile(profile, strategy)
            base = StudyCandidate(profile, target, algorithms[0], window, command.features if command.kind == "heat" else ())
            if profile == "v2" and strategy is Strategy.D25:
                base = replace(base, v2_history_sessions=plan.v2_history_sessions)
            trials = [base]
            if command.kind == "heat":
                trials.extend(replace(base, group=group, change="heat") for group in HEAT_GROUPS if group != "B")
            else:
                trials.extend(replace(base, algorithm=name, change="algorithm",
                                      factors=INTERACTION_FACTORS if name == "logistic_interactions" else ())
                              for name in algorithms[1:]
                              if not command.algorithms or name in command.algorithms)
                trials.extend(replace(base, window=size, change="window") for size in windows if size != window)
                trials.extend(replace(base, calibration=name, change="calibration") for name in CALIBRATIONS[1:])
                trials.append(replace(base, factors=command.features or CORE_FACTORS, change="features"))
                trials.append(replace(
                    base, group="E", change="heat_structure", factors=(
                        "close_location", "upper_shadow_ratio", "volume_to_5d_average", "return_5d", "return_10d",
                        "industry_relative_5d", "industry_breadth", "breakout_20d", "market_breadth",
                    ),
                ))
                if profile == "v1":
                    trials.extend(replace(base, local_rule=rule, change="local_rule")
                                  for rule in ("equal", "no_risk", "probability", "rolling", "no_trend",
                                               "no_close_location", "with_industry", "with_financial"))
                registered.update(item.trial_key for item in trials[1:])
                keys = command.trials
                if not keys and (command.algorithms or command.window is not None or command.features):
                    keys = (
                        *command.algorithms,
                        *((f"window_{command.window}",) if command.window is not None else ()),
                        *(("features",) if command.features else ()),
                    )
                if command.fit and not keys:
                    keys = {
                        "v1": ("equal", "no_risk", "rolling"),
                        "v2": ("lightgbm_recent", "catboost", "features"),
                        "v3": ("lambdarank_6", "lambdarank_20", "lambdarank_graded"),
                    }[profile]
                if keys:
                    trials = [base, *(item for item in trials[1:] if item.trial_key in keys)]
                if command.fit and len(trials) > 4:
                    raise ValueError("study_challenger_budget_exceeded")
            families.append(tuple(trials))
    if any(not set(item.factors) <= set(STUDY_FACTOR_NAMES) for family in families for item in family):
        raise ValueError("study_factor_not_registered")
    if not set(command.algorithms) <= known or not set(command.trials) <= registered:
        raise ValueError("study_algorithm_not_registered")
    return tuple(families)


def _combine(results: tuple[StudyExecution, ...]) -> StudyCandidate | None:
    """Use the first passing arm in preregistered order for each independent change."""
    base = results[0].candidate
    passing: dict[str, StudyCandidate] = {}
    for result in results[1:]:
        if result.passed:
            passing.setdefault(result.candidate.change, result.candidate)
    if len(passing) < 2:
        return None
    structure = passing.get("heat_structure", base)
    return replace(
        base, change="combined", group=structure.group, algorithm=passing.get("algorithm", base).algorithm,
        window=passing.get("window", base).window, factors=tuple(dict.fromkeys((
            *passing.get("algorithm", base).factors, *passing.get("features", base).factors, *structure.factors,
        ))),
        calibration=passing.get("calibration", base).calibration, local_rule=passing.get("local_rule", base).local_rule,
    )


def _execute_family(
    family: tuple[StudyCandidate, ...], dates: tuple[date, ...], identity: str, command: DailyStudyCommand,
    source: StudyHistoryPort, runner: StudyRunnerPort, plan: ResearchExecutionPlan, capacity: int,
    heat: dict[tuple[PredictionTarget, str], list[HeatDay]], check: Callable[[], None], monotonic: Callable[[], float],
    *, blocked: str | None = None,
) -> tuple[StudyExecution, ...]:
    results = []
    control: StudyRun | None = None
    costs = tuple(scenario.round_trip_return for scenario in plan.cost_scenarios)
    for candidate in family:
        check()
        splits = RollingStudySplits(candidate, source.calendar, dates, command.folds, plan)
        required = StudyWorkspaceBytes(
            source.universe_size, (len(dates) + command.folds - 1) // command.folds, candidate,
            splits=splits, calendar=source.calendar,
        )
        # All folds retain compact forecasts for the paired evaluation until this arm finishes.
        required += source.universe_size * (len(dates) - len(dates) // command.folds) * 720
        if candidate.algorithm == "kronos_mini" and (probe := runner.kronos_evidence) is not None:
            # Include the measured CPU encoder peak and the bounded read and deserialization buffers.
            required += probe.peak_rss_bytes + 2 * probe.disk_bytes
        reason = None
        if not splits:
            reason = "study_history_too_short"
        elif blocked:
            reason = blocked
        elif required > capacity:
            reason = "study_memory_budget_insufficient"
        elif not command.fit:
            reason = "fit_not_requested"
        elif (candidate.target.strategy is Strategy.D25 and source.industry_receipt is not None
              and source.industry_receipt.issue):
            reason = source.industry_receipt.issue
        elif candidate != family[0] and control is None:
            reason = "study_control_unavailable"
        elapsed = None
        metrics = None
        if reason is None:
            started = monotonic()
            run = runner.run(candidate, splits, required, check)
            elapsed = monotonic() - started
            check()
            reason = run.unavailable
            if reason is None:
                metrics = MeasureCandidate(candidate, run, family[0], control, splits, source.calendar, costs)
                if candidate == family[0]:
                    control = run
            del run
        results.append(StudyExecution(
            candidate, splits, required, tuple(heat.get((candidate.target, candidate.group), ())), reason, elapsed, metrics,
        ))
    baseline = results[0].metrics
    if baseline is None or len(results) == 1:
        return tuple(results)
    comparisons = EvaluateStudyFamily(
        identity, family[0].target.strategy, baseline.days,
        tuple((item.candidate.identifier, item.metrics.days if item.metrics else ()) for item in results[1:]), check=check,
    )
    return (results[0], *(replace(item, inference=comparison)
                          for item, comparison in zip(results[1:], comparisons, strict=True)))


def ExecuteDailyStudy(
    command: DailyStudyCommand, plan: ResearchExecutionPlan, source: StudyHistoryPort, runner: StudyRunnerPort,
    *, capacity_bytes: int, implementation_hash: str, diagnostics: BaselineTraining | None,
    cancel_requested: Callable[[], bool], monotonic: Callable[[], float],
) -> DailyStudyReport:
    def check() -> None:
        if cancel_requested():
            raise ResearchCancelledError("research_cancelled")

    check()
    families = _families(command, plan, runner)
    dates = StudyEvaluationDates(source.calendar, command.dates, command.evaluation_days, plan)
    development = dates
    confirmation: tuple[date, ...] = ()
    if command.confirm_days:
        confirmation = dates[-command.confirm_days:]
        gap = max(plan.settings.tomorrow_embargo_sessions, plan.settings.d25_embargo_sessions)
        development = dates[:-command.confirm_days - gap]
        if min(len(development), len(confirmation)) < command.folds:
            raise ValueError("study_confirmation_split_invalid")
    capacity = min(3 * 1024**3, capacity_bytes)
    kronos = runner.kronos_evidence
    if (kronos is None) != (command.kronos is None) or (
        kronos is not None and command.kronos is not None and (
            kronos.encoder_sha256 != command.kronos.encoder_sha256 or kronos.cutoff != command.kronos.cutoff
            or kronos.probe_sha256 != command.kronos.probe_sha256
        )
    ):
        raise ValueError("kronos_registration_mismatch")
    industry = source.industry_receipt
    identity = CanonicalResearchHash((
        command.kind, dates, development, confirmation, families, command.features, command.folds, command.fit,
        plan.content_hash, source.snapshot_hash, implementation_hash, diagnostics, capacity, kronos, industry,
        command.require_regimes,
    ))
    confirmation_hash = None
    controls = tuple(family[0] for family in families) if command.kind == "models" and not command.fit else ()
    inputs: dict[StudyCandidate, list[StudyInputCoverage]] = {item: [] for item in controls}
    lookback = max((item.lookback for item in controls), default=120)
    scan = StudyWorkspaceBytes(source.universe_size, len(dates), None, scan_lookback=lookback)
    observations: list[HistoryDayQualification] = []
    heat: dict[tuple[PredictionTarget, str], list[HeatDay]] = {}
    if command.kind == "heat":
        heat = {(c.target, c.group): [] for family in families for c in family}

    def observe(period: tuple[date, ...]) -> Iterator[StudyDay]:
        for expected, day in zip(period, source.days(period, lookback=lookback), strict=True):
            check()
            if day.trade_date != expected or len(day.rows) > source.universe_size:
                raise ValueError("study_source_identity_changed")
            observations.append(day.qualification)
            for item, samples in inputs.items():
                samples.append(runner.audit(day, item, check))
            for (target, group), rows in heat.items():
                rows.append(ObserveHeat(day, target, group))
            yield day

    gaps: list[str] = []
    regimes = None
    if industry is not None and industry.issue:
        gaps.append(industry.issue)
    factors = None
    results: list[StudyExecution] = []
    if scan > capacity:
        gaps.append("study_memory_budget_insufficient")
    elif not dates or not command.dates and len(dates) != command.evaluation_days:
        gaps.append("study_history_too_short")
    else:
        states: list[int] = []
        if command.require_regimes:
            for expected, day in zip(development, source.days(development, lookback=0), strict=True):
                check()
                if day.trade_date != expected or len(day.rows) > source.universe_size:
                    raise ValueError("study_source_identity_changed")
                states.append(day.regime)
                observations.append(day.qualification)
                del day
            regimes = DevelopmentRegimes(states.count(-1), states.count(0), states.count(1), signal_only_no_labels=True)
            if regimes.sufficient:
                observations.clear()
            else:
                gaps.append("regime_days_insufficient")
        if command.kind == "factors":
            factors = ExecuteFactorStudy(observe(dates), plan.prediction_targets, names=command.features, check=check)
            if not factors.complete:
                gaps.append("factor_evidence_incomplete")
        elif regimes is None or regimes.sufficient:
            observed_states = []
            for observed in observe(development):
                check()
                if command.kind == "models" and command.fit:
                    observed_states.append(observed.regime)
                del observed
            if observed_states:
                if states and observed_states != states:
                    raise ValueError("study_regime_evidence_changed")
                regimes = DevelopmentRegimes(
                    observed_states.count(-1), observed_states.count(0), observed_states.count(1),
                )
                # In a development-only run this limits inference, not execution of the requested fits.
                if confirmation and not regimes.sufficient:
                    gaps.append("regime_days_insufficient")
        if families and not command.fit:
            gaps.append("fit_not_requested")
        company_issues = {day.company_issue for day in observations if day.company_issue is not None}
        gaps.extend(sorted(company_issues))
        blocked = "study_company_evidence_unverified" if company_issues else None
        if regimes is not None and regimes.signal_only_no_labels:
            blocked = "regime_days_insufficient"
        confirmations: list[tuple[StudyCandidate, ...]] = []
        for family in families:
            executions = _execute_family(
                family, development, identity, command, source, runner, plan, capacity, heat, check, monotonic,
                blocked=blocked,
            )
            if family[0] in inputs:
                results.append(replace(executions[0], input_coverage=tuple(inputs[family[0]])))
                results.extend(executions[1:])
            else:
                results.extend(executions)
            if confirmation:
                combined = _combine(executions)
                selected = tuple(
                    replace(item.candidate, change="confirm_" + item.candidate.change)
                    for item in executions[1:] if item.passed
                )
                if selected:
                    confirmations.append((
                        replace(family[0], change="confirmation_control"), *selected,
                        *((combined,) if combined is not None else ()),
                    ))
        if confirmation:
            if not confirmations:
                gaps.append("no_independently_validated_candidate")
            else:
                # Freeze every combined trial before reading a single confirmation day.
                confirmation_hash = CanonicalResearchHash((identity, tuple(confirmations)))
                for observed in observe(confirmation):
                    check()
                    del observed
                for pair in confirmations:
                    results.extend(_execute_family(
                        pair, confirmation, confirmation_hash, command, source, runner, plan, capacity, heat, check, monotonic,
                    ))
        if any(result.unavailable for result in results):
            gaps.append("study_family_incomplete")
    qualification = AggregateHistoryQualification(tuple(observations))
    if command.kind == "qualification":
        gaps.extend(qualification.failure_reasons)
    if diagnostics is not None and diagnostics.history_snapshot_hash != source.snapshot_hash:
        gaps.append("diagnostics_history_mismatch")
    check()
    return DailyStudyReport(
        command.kind, identity, implementation_hash, source.snapshot_hash, plan.content_hash, dates, capacity, scan,
        qualification, factors, diagnostics, tuple(results), tuple(dict.fromkeys(gaps)), command.fit, confirmation_hash,
        kronos, industry, regimes,
    )
