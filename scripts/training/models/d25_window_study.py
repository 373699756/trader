"""Compare D25 V5 windows and sequence contribution on a fixed development fold."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, replace
from datetime import date, datetime
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.core.paths import ExternalPath
from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.d25_window_metrics import WindowComparison, WindowIndustryChanges, WindowIndustrySeats
from scripts.training.models.d25_window_seats import WindowSeats
from scripts.training.output_paths import RequireIndependentOutput
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.company import LoadCompanyScoringPolicy
from trader.training.domain.evaluation.history_qualification import AggregateHistoryQualification, HistoryDayQualification
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_metrics import CandidateMetrics, MeasureCandidate
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import RollingStudySplits, StudyCandidate, StudySplit
from trader.training.infra.implementation_identity import TrainingImplementationIdentity
from trader.training.infra.memory_admission import (
    FittingMemoryCapacity, TrainingMemoryBudget, TrainingMemoryRequestExceedsBudget,
)
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError
from trader.training.infra.research.study_features import StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.resource_settings import LoadTrainingResourceSettings


class _WindowRejected(ValueError):
    """Public reason for refusing a development comparison."""


def _implementation() -> str:
    TrainingImplementationIdentity.cache_clear()
    scripts = tuple(
        (name, sha256(Path(__file__).with_name(name).read_bytes()).hexdigest())
        for name in (
            "d25_window_study.py", "d25_window_metrics.py", "d25_window_seats.py",
            "d25_market_metrics.py", "tomorrow_rank_metrics.py",
        )
    )
    return CanonicalResearchHash((TrainingImplementationIdentity(), scripts))


def _require_network() -> None:
    # Resolve the optional scorer and its shared research imports before the long history scan.
    try:
        from trader.training.infra.research.study_networks import NetworkScores
    except (ImportError, OSError) as exc:
        raise _WindowRejected("d25_window_network_import_failed") from exc
    if not callable(NetworkScores):
        raise _WindowRejected("d25_window_network_invalid")


def WindowJobs(
    calendar: tuple[date, ...], plan: ResearchExecutionPlan,
) -> tuple[tuple[StudyCandidate, StudySplit], ...]:
    """Freeze the arms before observing labels. RollingStudySplits also rejects holdout dates."""
    first, last = date(2025, 3, 27), date(2025, 5, 13)
    dates = tuple(day for day in calendar if first <= day <= last)
    if len(dates) != 30 or dates[0] != first or dates[-1] != last:
        raise _WindowRejected("d25_window_calendar_incomplete")
    if plan.settings.d25_embargo_sessions != 5 or plan.settings.terminal_holdout_sessions < 200:
        raise _WindowRejected("d25_window_isolation_changed")
    base = StudyCandidate("v5", plan.prediction_targets.for_profile("v5", Strategy.D25), "tcn", 120, ())
    if base.target.threshold_bps != 100:
        raise _WindowRejected("d25_window_target_changed")
    jobs = []
    for candidate in (
        base, replace(base, window=61, change="window"), replace(base, window=250, change="window"),
        replace(base, algorithm="tcn_no_sequence", change="algorithm"),
    ):
        splits = RollingStudySplits(candidate, calendar, dates, 1, plan)
        if not splits or calendar.index(splits[0].fitting[0]) < 61:
            raise _WindowRejected("d25_window_history_insufficient")
        jobs.append((candidate, splits[0]))
    return tuple(jobs)


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _study(
    config: Path,
    runtime: RuntimeSettings,
    deadline: float,
    progress: Callable[[str], None],
    clock: Callable[[], datetime] = _now,
) -> dict[str, object]:
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("d25_window_timeout")

    _require_network()
    implementation = _implementation()
    plan = LoadResearchPlan(config.parent, runtime.strategy_config_path)
    capacity = min(3 * 1024**3, FittingMemoryCapacity(
        LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").memory,
    ))
    RequireHistoryRepackIdle(runtime.data_paths.history)
    source = StudyHistory(
        runtime.data_paths.root, sqlite_policy=BuildSQLitePolicy(runtime),
        cancel_requested=lambda: time.monotonic() >= deadline,
        company_policy=LoadCompanyScoringPolicy(runtime.strategy_config_path).events,
        current_industry_at=clock(),
    )
    industry = source.industry_receipt
    if (
        industry is None or industry.issue or not industry.members or not industry.publication_hash
        or not industry.content_hash or industry.members + industry.missing != source.universe_size
    ):
        raise _WindowRejected("d25_window_industry_missing")
    jobs = WindowJobs(source.calendar, plan)
    candidates = tuple(candidate for candidate, _ in jobs)
    full = max((split for _, split in jobs), key=lambda split: len(split.fitting))
    scheduled = full.dates
    first, = source.days(scheduled[:1], lookback=0)
    company = first.qualification.company_hash
    if first.qualification.company_issue or not company:
        raise _WindowRejected("d25_window_company_missing")
    del first
    versions = {name: version(name) for name in ("numpy", "torch")}
    identity = CanonicalResearchHash((
        jobs, plan.content_hash, implementation, source.snapshot_hash, industry, company, capacity, tuple(versions.items()),
    ))
    progress(f"registered {identity} memory_bytes={capacity} fits={len(jobs)}")
    costs = tuple(scenario.round_trip_return for scenario in plan.cost_scenarios)
    observations: list[HistoryDayQualification] = []
    measured: list[CandidateMetrics | None] = []
    failures: dict[str, str] = {}
    eligible: Counter[str] = Counter()
    industries: dict[str, list[dict[str, object]]] = {}
    seats: dict[str, dict[str, object]] = {}

    def check_inputs() -> None:
        check()
        source.check_publication()
        source.check_industry_publication(clock())
        if _implementation() != implementation:
            raise _WindowRejected("d25_window_implementation_changed")
        check()

    def observe(day: StudyDay, population: StudyPopulation) -> None:
        item = day.qualification
        index = len(observations)
        if (item.company_hash != company or item.company_issue or len(population.rows) > item.coverage.eligible
                or index >= len(scheduled) or item.trade_date != scheduled[index]):
            raise _WindowRejected("d25_window_input_changed")
        observations.append(item)
        if day.trade_date in full.evaluation:
            eligible.update(row.industry or "unknown" for row in day.population(Strategy.D25))
        if len(observations) in (1, len(scheduled)) or len(observations) % 20 == 0:
            progress(f"samples {len(observations)}/{len(scheduled)} {item.trade_date}")
        if len(observations) == len(scheduled):
            check_inputs()

    def consume(candidate: StudyCandidate, split: StudySplit, run: StudyRun, control: StudyRun | None) -> None:
        check_inputs()
        index = len(measured)
        if index >= len(jobs) or jobs[index] != (candidate, split) or (index == 0) != (control is None):
            raise _WindowRejected("d25_window_candidate_changed")
        if run.unavailable:
            failures[candidate.identifier] = run.unavailable
            measured.append(None)
        else:
            reference = control if control is not None and not control.unavailable else None
            metrics = MeasureCandidate(
                candidate, run, candidates[0], reference, (split,), source.calendar, costs,
            )
            measured.append(metrics)
            industries[candidate.identifier] = WindowIndustrySeats(
                eligible, candidate, run, candidates[0], reference, metrics,
            )
            seats[candidate.identifier] = WindowSeats(
                candidate, run, candidates[0], reference, metrics, costs, check,
            )
            if reference is not None:
                seats[candidate.identifier]["industry_changes"] = WindowIndustryChanges(
                    split.evaluation, seats[candidates[0].identifier], seats[candidate.identifier],
                )
        progress(f"{candidate.identifier} {run.unavailable or 'completed'}")

    runner = StudyFitRunner(
        source,
        TrainingMemoryBudget(capacity),
        monotonic=time.monotonic,
        cpu_time=time.process_time,
        observe_population=observe,
    )
    runner.run_v5_windows(jobs, check, consume)
    if len(observations) != len(scheduled) or len(measured) != len(jobs):
        raise _WindowRejected("d25_window_incomplete")
    qualification = AggregateHistoryQualification(tuple(observations[-len(full.evaluation):]))
    comparison = WindowComparison(identity, candidates, tuple(measured), check)
    check_inputs()
    return {
        "registration": identity, "implementation": implementation, "history": source.snapshot_hash,
        "industry": industry.content_hash, "industry_members": industry.members, "company": company,
        "d25_industry_grouping": {
            "scope": "按当前行业分组回测", "point_in_time": False, "missing": industry.missing,
            "publication_hash": industry.publication_hash,
            "observed_at": industry.observed_at.isoformat() if industry.observed_at else None,
        },
        "target": candidates[0].target.identity,
        "windows": {
            candidate.identifier: {
                key: [dates[0].isoformat(), dates[-1].isoformat(), len(dates)]
                for key, dates in (
                    ("fitting", split.fitting), ("early", split.early),
                    ("calibration", split.calibration), ("evaluation", split.evaluation),
                )
            } for candidate, split in jobs
        },
        "versions": versions, "plan": plan.content_hash, "memory_bytes": capacity,
        "input": CanonicalResearchHash(tuple(observations)), "sample_days": len(observations),
        "evaluation": [day.isoformat() for day in full.evaluation],
        "coverage": asdict(qualification.totals), "gaps": qualification.failure_reasons,
        "unavailable": failures, "comparison": comparison, "industries": industries, "seats": seats,
        "terminal_holdout_opened": False,
        "production_authority": False, "scope": "development_daily_proxy",
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--progress-file", type=Path)
    args = parser.parse_args()
    started = time.monotonic()
    try:
        runtime = LoadRuntimeSettings(args.config)
        with ExitStack() as stack:
            stream = sys.stderr
            path = ExternalPath(args.progress_file, "--progress-file")
            if path is not None:
                if args.progress_file.expanduser().is_symlink():
                    raise _WindowRejected("d25_window_progress_symlink")
                RequireIndependentOutput(path, runtime.project_root)
                RequireIndependentOutput(path, runtime.data_paths.root)
                stream = stack.enter_context(path.open("x", encoding="utf-8"))

            def progress(message: str) -> None:
                print(f"{time.monotonic() - started:.1f}s {message}", file=stream, flush=True)

            stack.enter_context(ReadOnlyTrainingSource(runtime.data_paths.history))
            progress("checking published inputs")
            report = _study(args.config, runtime, started + 10_800, progress)
            progress("study complete")
    except (RuntimeError, ImportError, OSError, sqlite3.Error, ValueError, MemoryError) as exc:
        reason = type(exc).__name__
        if isinstance(exc, (_WindowRejected, StudyAlgorithmUnavailableError, TrainingMemoryRequestExceedsBudget)) or str(exc) in {
            "company_publication_unreadable", "study_company_publication_changed", "study_price_publication_changed",
            "study_daily_evidence_changed", "study_dates_outside_development_period", "study_industry_publication_changed",
            "d25_window_timeout", "research_cancelled",
        }:
            reason = str(exc)
        print(json.dumps({"status": "failed", "summary": {"reason": reason}}))
        return 1
    failed = bool(report["unavailable"])
    print(json.dumps({"status": "failed" if failed else "passed", "summary": report}, allow_nan=False))
    return int(failed)
