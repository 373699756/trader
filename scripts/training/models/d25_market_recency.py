"""Fixed D25 market LightGBM sensitivity study on earlier development dates only."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from importlib.metadata import version
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.core.paths import ExternalPath
from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.d25_market_metrics import MarketPairMetrics
from scripts.training.models.study_implementation import StudyImplementationIdentity
from scripts.training.output_paths import RequireIndependentOutput
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.company import LoadCompanyScoringPolicy
from trader.training.domain.evaluation.history_qualification import (
    AggregateHistoryQualification,
    HistoryDayQualification,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_inference import EvaluateStudyFamily
from trader.training.domain.evaluation.study_run import CalibrationReceipt, StudyRun
from trader.training.domain.evaluation.study_schedule import (
    RollingStudySplits,
    StudyCandidate,
    StudyEvaluationDates,
    StudySplit,
)
from trader.training.domain.evaluation.study_selection import (
    EvaluateStudyDay,
    RankStudySignals,
    SelectionDay,
    StudyProbabilityMetrics,
    SumCounts,
)
from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import MARKET_HALF_LIVES, MARKET_RECENCY_ALGORITHMS
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import LoadStudyFittingSettings
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.resource_settings import LoadTrainingResourceSettings


@dataclass(frozen=True)
class MarketPeriod:
    name: str
    family: tuple[StudyCandidate, ...]
    splits: tuple[StudySplit, ...]


def MarketPeriods(calendar: tuple[date, ...], plan: ResearchExecutionPlan) -> tuple[MarketPeriod, ...]:
    """Keep the original 2024–25 study, confirmation and terminal ranges out of the experiment."""
    dates = tuple(d for d in calendar if date(2023, 4, 28) <= d <= date(2024, 7, 24))
    if len(dates) != 300 or dates[0] != date(2023, 4, 28) or dates[-1] != date(2024, 7, 24):
        raise ValueError("market_recency_calendar_incomplete")
    StudyEvaluationDates(calendar, dates, len(dates), plan, strategies=frozenset((Strategy.D25,)))
    if calendar[calendar.index(dates[-1]) + 5] >= date(2024, 8, 9) or plan.settings.d25_embargo_sessions != 5:
        raise ValueError("market_recency_embargo_changed")
    target = plan.prediction_targets.for_profile("v2", Strategy.D25)
    base = StudyCandidate("v2", target, "lightgbm_market", 750, (), v2_history_sessions=plan.v2_history_sessions)
    arms = tuple(replace(base, algorithm=name, change="algorithm") for name in MARKET_RECENCY_ALGORITHMS[1:])
    repeat = tuple(arm for arm in arms if arm.algorithm == "lightgbm_recent_market")
    if len(arms) != 3 or len(repeat) != 1 or MARKET_HALF_LIVES[repeat[0].algorithm] != 250:
        raise ValueError("market_recency_candidates_changed")
    periods = []
    for name, family, days, folds in (
        ("sensitivity", (base, *arms), dates[:180], 3),
        ("replication", (base, *repeat), dates[185:], 2),
    ):
        splits = RollingStudySplits(base, calendar, days, folds, plan)
        if len(splits) != folds:
            raise ValueError("market_recency_history_insufficient")
        periods.append(MarketPeriod(name, family, splits))
    return tuple(periods)


@dataclass(frozen=True)
class _FoldMetrics:
    first: str
    last: str
    receipt: CalibrationReceipt
    scored_rows: int
    labeled_rows: int
    brier: float
    prior_brier: float
    hits: int
    pending: int


@dataclass
class _Arm:
    candidate: StudyCandidate
    days: list[SelectionDay] = field(default_factory=list)
    folds: list[_FoldMetrics] = field(default_factory=list)
    previous: frozenset[str] | None = None

    def consume(
        self, split: StudySplit, run: StudyRun, control: StudyRun | None, base: StudyCandidate, costs: tuple[float, ...],
    ) -> None:
        receipt, = run.receipts
        observations: list[tuple[float, float, float]] = []
        scored = 0
        for i, (expected, day) in enumerate(zip(split.evaluation, run.forecasts, strict=True)):
            reference = control.forecasts[i] if control is not None else None
            if day.trade_date != expected or (reference is not None and (
                tuple(row.code for row in day.signals) != tuple(row.code for row in reference.signals)
            )):
                raise ValueError("market_recency_coverage_changed")
            ranking = RankStudySignals(self.candidate, day.signals)
            self.days.append(EvaluateStudyDay(
                self.candidate, day, ranking, self.previous, costs, reference, base,
            ))
            self.previous = frozenset(ranking.selected)
            labels = {row.code: row.hit for row in day.outcomes}
            scored += len(day.signals)
            observations.extend(
                (signal.probability, float(hit), receipt.training_prevalence)
                for signal in day.signals if (hit := labels[signal.code]) is not None
            )
        metrics = StudyProbabilityMetrics(tuple(observations))
        if metrics.brier is None or metrics.prevalence_brier is None:
            raise ValueError("market_recency_scored_labels_missing")
        selected = SumCounts(tuple(day.selected for day in self.days[-len(split.evaluation):]))
        self.folds.append(_FoldMetrics(
            str(split.evaluation[0]), str(split.evaluation[-1]), receipt, scored, metrics.count,
            metrics.brier, metrics.prevalence_brier, selected.hits, selected.pending,
        ))

    def report(self) -> dict[str, object]:
        count = sum(item.labeled_rows for item in self.folds)
        return {
            "half_life": MARKET_HALF_LIVES[self.candidate.algorithm],
            "folds": [asdict(item) for item in self.folds],
            "selected": asdict(SumCounts(tuple(day.selected for day in self.days))),
            "labeled_rows": count,
            "brier": sum(item.labeled_rows * item.brier for item in self.folds) / count,
            "prior_brier": sum(item.labeled_rows * item.prior_brier for item in self.folds) / count,
        }


def _period_report(
    period: MarketPeriod, arms: tuple[_Arm, ...], identity: str, check: Callable[[], None],
) -> dict[str, object]:
    control = tuple(arms[0].days)
    candidates = tuple((arm.candidate.identifier, tuple(arm.days)) for arm in arms[1:])
    comparisons = EvaluateStudyFamily(identity, Strategy.D25, control, candidates, check=check)
    return {
        "name": period.name,
        "arms": {arm.candidate.algorithm: arm.report() for arm in arms},
        "paired": {
            arm.candidate.algorithm: {
                **MarketPairMetrics(control, tuple(arm.days)), "inference": asdict(inference),
            } for arm, inference in zip(arms[1:], comparisons, strict=True)
        },
    }


def _implementation() -> str:
    return StudyImplementationIdentity(__file__, ("d25_market_metrics.py",))


def _study(config: Path, runtime: RuntimeSettings, deadline: float, progress: Callable[[str], None]) -> dict[str, object]:
    from trader.bootstrap import BuildSQLitePolicy

    implementation = _implementation()
    plan = LoadResearchPlan(config.parent, runtime.strategy_config_path)
    capacity = min(3 * 1024**3, FittingMemoryCapacity(
        LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").memory,
    ))

    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("market_recency_timeout")

    RequireHistoryRepackIdle(runtime.data_paths.history)
    source = StudyHistory(
        runtime.data_paths.root, sqlite_policy=BuildSQLitePolicy(runtime),
        cancel_requested=lambda: time.monotonic() >= deadline,
        company_policy=LoadCompanyScoringPolicy(runtime.strategy_config_path).events,
        current_industry_at=datetime.now(ZoneInfo("Asia/Shanghai")),
    )
    industry = source.industry_receipt
    if industry is None or industry.issue or industry.missing:
        raise ValueError("market_recency_industry_missing")
    periods = MarketPeriods(source.calendar, plan)
    jobs = tuple((split, period.family) for period in periods for split in period.splits)
    first, = source.days((jobs[0][0].fitting[0],), lookback=0)
    company = first.qualification.company_hash
    if first.qualification.company_issue or not company:
        raise ValueError("market_recency_company_missing")
    versions = {name: version(name) for name in ("numpy", "lightgbm")}
    identity = CanonicalResearchHash((
        periods, plan.content_hash, implementation, source.snapshot_hash, industry, company, capacity,
        tuple(versions.items()), tuple(MARKET_HALF_LIVES.items()),
    ))
    progress(f"registered {identity} memory_bytes={capacity} folds={len(jobs)} fits={sum(len(f) for _, f in jobs)}")
    runner = StudyFitRunner(
        source, TrainingMemoryBudget(capacity), settings=LoadStudyFittingSettings(runtime.project_root, plan),
        monotonic=time.monotonic, cpu_time=time.process_time,
    )
    batches = tuple(tuple(_Arm(c) for c in period.family) for period in periods)
    observations: dict[date, HistoryDayQualification] = {}
    costs = tuple(scenario.round_trip_return for scenario in plan.cost_scenarios)
    scheduled = tuple(sorted({day for split, _ in jobs for day in split.dates}))

    def observe(item: HistoryDayQualification) -> None:
        index = len(observations)
        if (item.company_hash != company or item.company_issue
                or index >= len(scheduled) or item.trade_date != scheduled[index]):
            raise ValueError("market_recency_input_changed")
        observations[item.trade_date] = item
        total = len(observations)
        if total in (1, len(scheduled)) or total % 25 == 0:
            progress(f"samples {total}/{len(scheduled)} {item.trade_date}")

    def consume(split: StudySplit, candidate: StudyCandidate, run: StudyRun, control: StudyRun | None) -> None:
        period, arms = next((p, group) for p, group in zip(periods, batches, strict=True) if split in p.splits)
        arm = arms[period.family.index(candidate)]
        if control is not None and run.receipts[0].rows != control.receipts[0].rows:
            raise ValueError("market_recency_calibration_coverage_changed")
        arm.consume(split, run, control, period.family[0], costs)
        progress(f"completed {period.name} {split.evaluation[0]} {candidate.algorithm}")

    runner.run_market_folds(jobs, check, observe, consume)
    if len(observations) != len(scheduled):
        raise ValueError("market_recency_input_changed")
    evaluation = tuple(observations[d] for split, _ in jobs for d in split.evaluation)
    qualification = AggregateHistoryQualification(evaluation)
    reports = [_period_report(p, arms, identity, check) for p, arms in zip(periods, batches, strict=True)]
    check()
    if _implementation() != implementation:
        raise ValueError("market_recency_implementation_changed")
    check()
    return {
        "registration": identity, "implementation": implementation, "history": source.snapshot_hash,
        "industry": industry.content_hash, "industry_members": industry.members, "company": company,
        "versions": versions, "plan": plan.content_hash, "memory_bytes": capacity,
        "input": CanonicalResearchHash(tuple(observations.values())), "sample_days": len(observations),
        "coverage": asdict(qualification.totals), "gaps": qualification.failure_reasons,
        "periods": reports, "terminal_holdout_opened": False, "production_authority": False,
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--progress-file", type=Path, help="New absolute path outside the checkout for live progress")
    args = parser.parse_args()
    runtime = LoadRuntimeSettings(args.config)
    started = time.monotonic()
    with ExitStack() as stack:
        stream = sys.stderr
        path = ExternalPath(args.progress_file, "--progress-file")
        if path is not None:
            if args.progress_file.expanduser().is_symlink():
                raise ValueError("market_recency_progress_symlink")
            RequireIndependentOutput(path, runtime.project_root)
            RequireIndependentOutput(path, runtime.data_paths.root)
            stream = stack.enter_context(path.open("x", encoding="utf-8"))

        def progress(message: str) -> None:
            print(f"{time.monotonic() - started:.1f}s {message}", file=stream, flush=True)

        stack.enter_context(ReadOnlyTrainingSource(runtime.data_paths.history))
        progress("checking published inputs")
        report = _study(args.config, runtime, started + 21_600, progress)
        progress("study complete")
    print(json.dumps({"status": "passed", "summary": report}, ensure_ascii=False, allow_nan=False))
    return 0
