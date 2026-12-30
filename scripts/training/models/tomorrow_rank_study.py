"""Compare one registered Tomorrow V3 ranking objective with binary LambdaRank."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass, replace
from datetime import date
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from typing import BinaryIO

import numpy as np
from numpy.typing import NDArray
from threadpoolctl import threadpool_limits

from scripts.core.paths import ExternalPath
from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.study_implementation import StudyImplementationIdentity
from scripts.training.models.tomorrow_rank_metrics import RankAdmission, RankComparison
from scripts.training.output_paths import RequireIndependentOutput
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.settings.company import LoadCompanyScoringPolicy
from trader.training.domain.evaluation.history_qualification import (
    AggregateHistoryQualification,
    HistoryDayQualification,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import (
    RollingStudySplits,
    StudyCandidate,
    StudySplit,
    StudyWorkspaceBytes,
)
from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix
from trader.training.infra.research.study_features import StudyAdmission
from trader.training.infra.research.study_fit import StudyFitRunner
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research.study_scoring import FitStudyScores, LoadStudyFittingSettings, StudyFittingSettings
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.resource_settings import LoadTrainingResourceSettings

_CHALLENGERS = ("lambdarank_graded", "lambdarank_percentile", "rank_xendcg")


class _RankRejected(ValueError):
    """A safe diagnostic reason without paths or stock identifiers."""


@dataclass(frozen=True, slots=True)
class RankPlan:
    control: StudyCandidate
    challenger: StudyCandidate
    split: StudySplit


def BuildRankPlan(
    calendar: tuple[date, ...], plan: ResearchExecutionPlan, challenger_algorithm: str = _CHALLENGERS[0],
) -> RankPlan:
    """Reserve the terminal period and require the registered 500-day fit and 30-day evaluation."""
    first, last = date(2025, 3, 27), date(2025, 5, 13)
    dates = tuple(day for day in calendar if first <= day <= last)
    if len(dates) != 30 or dates[0] != first or dates[-1] != last:
        raise _RankRejected("tomorrow_rank_calendar_incomplete")
    target = plan.prediction_targets.for_profile("v3", Strategy.TOMORROW)
    if target.threshold_bps != 500:
        raise _RankRejected("tomorrow_rank_target_changed")
    if plan.settings.tomorrow_embargo_sessions != 5 or plan.settings.terminal_holdout_sessions < 200:
        raise _RankRejected("tomorrow_rank_isolation_changed")
    control = StudyCandidate("v3", target, "lambdarank", 500, ())
    if challenger_algorithm not in _CHALLENGERS:
        raise _RankRejected("tomorrow_rank_challenger_invalid")
    challenger = replace(control, algorithm=challenger_algorithm, change="algorithm")
    splits = RollingStudySplits(control, calendar, dates, 1, plan)
    if not splits:
        raise _RankRejected("tomorrow_rank_history_insufficient")
    if splits != RollingStudySplits(challenger, calendar, dates, 1, plan):
        raise _RankRejected("tomorrow_rank_split_changed")
    return RankPlan(control, challenger, splits[0])


class _RankHistory(StudyHistory):
    """Audit both passes through the same published price, reference and company data."""

    def __init__(self, runtime: RuntimeSettings, deadline: float) -> None:
        super().__init__(
            runtime.data_paths.root,
            sqlite_policy=BuildSQLitePolicy(runtime),
            cancel_requested=lambda: time.monotonic() >= deadline,
            company_policy=LoadCompanyScoringPolicy(runtime.strategy_config_path).events,
        )
        self.qualifications: list[HistoryDayQualification] = []
        self.jobs: RankPlan | None = None
        self.admissions: list[RankAdmission] = []
        self.calibration: list[str] = []

    def days(self, dates: tuple[date, ...], *, lookback: int = 120) -> Generator[StudyDay, None, None]:
        for day in super().days(dates, lookback=lookback):
            item = day.qualification
            if item.company_issue or not item.company_hash:
                raise _RankRejected("tomorrow_rank_company_unverified")
            if self.qualifications and self.qualifications[0].company_hash != item.company_hash:
                raise _RankRejected("tomorrow_rank_company_changed")
            self.qualifications.append(item)
            if self.jobs is not None and day.trade_date >= self.jobs.split.calibration[0]:
                arm = self.jobs.control
                population = day.population(arm.target.strategy)
                positions, vetoes = StudyAdmission(population, arm)
                if day.trade_date in self.jobs.split.evaluation:
                    self.admissions.append(RankAdmission(
                        day.trade_date, tuple(population[index].code for index in positions), vetoes,
                        tuple(row.code for row in population if row.change_pct is None),
                    ))
                else:
                    self.calibration.append(CanonicalResearchHash((
                        day.trade_date, tuple((population[i].code, population[i].hit(arm.target)) for i in positions),
                    )))
            count = len(self.qualifications)
            if count == 1 or count % 25 == 0 or count == len(dates):
                print(f"samples {count}/{len(dates)} {day.trade_date}", file=sys.stderr, flush=True)
            yield day


def ComparableRankRows(part: StudyMatrix) -> StudyMatrix:
    """Require comparable returns in both supervised arms, without changing the blind or calibration rows."""
    keep = np.isfinite(part.returns_pct)
    if np.isinf(part.returns_pct).any() or np.any(part.labels[~keep] != 0):
        raise _RankRejected("tomorrow_rank_return_invalid")
    if keep.all():
        return part
    if not np.array_equal(np.unique(part.dates[keep]), np.unique(part.dates)):
        raise _RankRejected("tomorrow_rank_comparable_day_missing")
    return StudyMatrix(
        part.features[keep],
        part.labels[keep],
        part.returns_pct[keep],
        part.dates[keep],
        part.industries[keep],
        part.regimes[keep],
    )


@dataclass(frozen=True, slots=True)
class _RankInput:
    matrix_hash: str
    fitting_rows: int
    fitting_positives: int
    early_rows: int
    fitting_unpriced_misses: int
    early_unpriced_misses: int


class _RankFit:
    def __init__(self, algorithm: str, implementation: str, expected: _RankInput | None, split: StudySplit) -> None:
        self.split = split
        self.algorithm = algorithm
        self.implementation = implementation
        self.expected = expected
        self.observed: _RankInput | None = None
        self.best_iteration = 0
        self.curve: tuple[float, ...] = ()

    def _record(self, best: int, curve: tuple[float, ...]) -> None:
        self.best_iteration = best
        self.curve = curve

    def __call__(
        self,
        profile: ScoringProfileId,
        strategy: Strategy,
        algorithm: str,
        fitting: StudyMatrix,
        early: StudyMatrix,
        prediction: StudyMatrix,
        *,
        check: Callable[[], None],
        settings: StudyFittingSettings,
        **kwargs: object,
    ) -> NDArray[np.float64]:
        check()
        if RankImplementationIdentity() != self.implementation:
            raise _RankRejected("tomorrow_rank_implementation_changed")
        if (
            self.observed is not None or profile != "v3" or strategy is not Strategy.TOMORROW
            or algorithm != self.algorithm
            or np.any(prediction.labels != -1) or not np.isnan(prediction.returns_pct).all()
        ):
            raise _RankRejected("tomorrow_rank_blind_fit_invalid")
        digest = sha256()
        for part, count in (
            (fitting, len(self.split.fitting)),
            (early, len(self.split.early)),
            (prediction, len(self.split.calibration) + len(self.split.evaluation)),
        ):
            check()
            if part.features.shape[1] != 6 or len(np.unique(part.dates)) != count:
                raise _RankRejected("tomorrow_rank_partition_incomplete")
            for column in (part.dates, part.features, part.labels, part.returns_pct):
                digest.update(column.data)
        trained = ComparableRankRows(fitting)
        stopping = ComparableRankRows(early)
        self.observed = _RankInput(
            digest.hexdigest(),
            len(trained.labels),
            int(trained.labels.sum()),
            len(stopping.labels),
            len(fitting.labels) - len(trained.labels),
            len(early.labels) - len(stopping.labels),
        )
        if self.expected is not None and self.observed != self.expected:
            raise _RankRejected("tomorrow_rank_matrix_changed")
        return FitStudyScores(
            profile, strategy, algorithm, trained, stopping, prediction,
            settings=settings, check=check, collect_rank=self._record,
        )


def RankImplementationIdentity() -> str:
    return StudyImplementationIdentity(__file__, ("tomorrow_rank_metrics.py", "d25_market_metrics.py"))


def _run(
    config: Path,
    runtime: RuntimeSettings,
    deadline: float,
    stream: BinaryIO,
    challenger: str = _CHALLENGERS[0],
) -> dict[str, object]:
    def check() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("tomorrow_rank_timeout")

    implementation = RankImplementationIdentity()
    # Resolve the fitting module before opening the long history scan.
    try:
        from trader.training.infra.research.study_trees import RankScores
    except (ImportError, OSError) as exc:
        raise _RankRejected("tomorrow_rank_tree_import_failed") from exc
    if not callable(RankScores):
        raise _RankRejected("tomorrow_rank_tree_import_failed")
    plan = LoadResearchPlan(config.parent, runtime.strategy_config_path)
    memory = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").memory
    capacity = min(3 * 1024**3, FittingMemoryCapacity(memory))
    RequireHistoryRepackIdle(runtime.data_paths.history)
    source = _RankHistory(runtime, deadline)
    jobs = BuildRankPlan(source.calendar, plan, challenger)
    split = jobs.split
    size = len(split.evaluation)
    # Both full forecasts plus the admitted views and their membership evidence.
    settings = LoadStudyFittingSettings(runtime.project_root, plan)
    required = StudyWorkspaceBytes(
        source.universe_size, size, jobs.control, settings=plan.settings,
    ) + source.universe_size * size * 1080
    if required > capacity:
        raise _RankRejected("tomorrow_rank_memory_insufficient")
    versions = {name: version(name) for name in ("numpy", "lightgbm")}
    first, = source.days(split.fitting[:1], lookback=0)
    company = first.qualification.company_hash
    identity = CanonicalResearchHash((
        jobs, _CHALLENGERS, plan.content_hash, implementation, source.snapshot_hash, company, tuple(versions.items()),
        "comparable_returns_fitting_and_early_only", required, capacity,
    ))
    print(f"registered {identity} required_bytes={required} capacity_bytes={capacity}", file=sys.stderr, flush=True)
    del first
    source.jobs = jobs
    stopping: dict[str, object] = {}
    runs: list[StudyRun] = []
    inputs: list[_RankInput] = []
    manifests: list[str] = []
    for arm in (jobs.control, jobs.challenger):
        check()
        source.check_publication()
        source.qualifications.clear()
        source.calibration.clear()
        source.admissions.clear()
        fit = _RankFit(arm.algorithm, implementation, inputs[0] if inputs else None, split)
        runner = StudyFitRunner(
            source, TrainingMemoryBudget(capacity), monotonic=time.monotonic, cpu_time=time.process_time, fit=fit,
            settings=settings, evaluate_before_filters=True,
        )
        print(arm.identifier, file=sys.stderr, flush=True)
        run = runner.run(arm, (split,), required, check)
        source.check_publication()
        if RankImplementationIdentity() != implementation:
            raise _RankRejected("tomorrow_rank_implementation_changed")
        if run.unavailable:
            raise StudyAlgorithmUnavailableError(run.unavailable)
        rows = fit.observed
        if (
            rows is None or len(run.receipts) != 1 or source.qualifications[0].company_hash != company
            or tuple(item.trade_date for item in source.qualifications) != split.dates
            or len(source.calibration) != len(split.calibration) or not fit.curve
        ):
            raise _RankRejected("tomorrow_rank_inputs_incomplete")
        manifests.append(CanonicalResearchHash((
            tuple(source.qualifications), tuple(source.calibration), tuple(source.admissions),
        )))
        if manifests[0] != manifests[-1]:
            raise _RankRejected("tomorrow_rank_inputs_changed")
        # The generic runner counts all known binary labels; report the actual comparable training subset.
        receipt = replace(
            run.receipts[0],
            training_rows=rows.fitting_rows,
            training_prevalence=rows.fitting_positives / rows.fitting_rows,
            early_rows=rows.early_rows,
        )
        inputs.append(rows)
        stopping[arm.algorithm] = {"best_iteration": fit.best_iteration, "early_ndcg_at_6": fit.curve}
        runs.append(replace(run, receipts=(receipt,)))
    coverage = AggregateHistoryQualification(tuple(source.qualifications[-size:]))
    costs = tuple(scenario.round_trip_return for scenario in plan.cost_scenarios)
    digest = sha256()

    def write_day(payload: bytes) -> None:
        check()
        stream.write(payload)
        digest.update(payload)

    comparison = RankComparison(
        (jobs.control, jobs.challenger), (runs[0], runs[1]), split, source.calendar, costs,
        tuple(source.admissions), write_day,
        identity=identity, check=check, challengers=_CHALLENGERS,
    )
    check()
    source.check_publication()
    if RankImplementationIdentity() != implementation:
        raise _RankRejected("tomorrow_rank_implementation_changed")
    return {
        "registration": identity, "history": source.snapshot_hash, "company": company,
        "implementation": implementation, "versions": versions, "plan": plan.content_hash,
        "input": manifests[0], "memory_bytes": capacity, "required_bytes": required,
        "windows": {
            name: [days[0].isoformat(), days[-1].isoformat(), len(days)]
            for name, days in (
                ("fitting", split.fitting), ("early", split.early),
                ("calibration", split.calibration), ("evaluation", split.evaluation),
            )
        },
        "supervised_sample": "comparable_returns_fitting_and_early_only",
        "early_stopping": stopping, "signal_evidence": {"sha256": digest.hexdigest(), "lines": 2 * size},
        "inputs": {
            arm.algorithm: asdict(rows) for arm, rows in zip((jobs.control, jobs.challenger), inputs, strict=True)
        },
        "coverage": asdict(coverage.totals), "gaps": coverage.failure_reasons, "comparison": comparison,
        "terminal_holdout_opened": False, "production_authority": False, "scope": "development_daily_proxy",
    }


def Main() -> int:
    """Write an aggregate receipt and an independent daily signal ledger."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--signals-file", type=Path)
    mode.add_argument("--resolution-sample", type=int, help="Fixed development sub-universe, 128 to 1024 stocks")
    parser.add_argument("--challenger", choices=_CHALLENGERS)
    args = parser.parse_args()
    if args.resolution_sample is not None and (
        args.challenger is not None or not 128 <= args.resolution_sample <= 1024
    ):
        parser.error("--resolution-sample requires 128 to 1024 stocks and excludes --challenger")
    try:
        runtime = LoadRuntimeSettings(args.config)
        with ReadOnlyTrainingSource(runtime.data_paths.history), threadpool_limits(limits=1):
            deadline = time.monotonic() + 10_800
            if args.resolution_sample is not None:
                from scripts.training.models.tomorrow_rank_resolution import CompareRankResolution

                report = CompareRankResolution(args.config, runtime, args.resolution_sample, deadline)
            else:
                path = ExternalPath(args.signals_file, "--signals-file")
                if path is None or args.signals_file.expanduser().is_symlink():
                    raise _RankRejected("tomorrow_rank_output_invalid")
                RequireIndependentOutput(path, runtime.project_root)
                RequireIndependentOutput(path, runtime.data_paths.root)
                with path.open("xb") as stream:
                    report = _run(args.config, runtime, deadline, stream, args.challenger or _CHALLENGERS[0])
    except (ValueError, RuntimeError, OSError, ImportError, MemoryError, sqlite3.Error) as exc:
        reason = type(exc).__name__
        if isinstance(exc, (_RankRejected, StudyAlgorithmUnavailableError)) or str(exc) in {
            "tomorrow_rank_timeout", "study_dates_outside_development_period", "study_daily_evidence_changed",
            "study_price_publication_changed", "study_company_publication_changed", "company_publication_unreadable",
            "tomorrow_rank_resolution_isolation_invalid", "tomorrow_rank_resolution_history_insufficient",
            "tomorrow_rank_resolution_sample_invalid", "tomorrow_rank_resolution_empty_day",
            "tomorrow_rank_resolution_labels_missing", "tomorrow_rank_resolution_inputs_changed",
            "tomorrow_rank_resolution_implementation_changed",
        }:
            reason = str(exc)
        print(json.dumps({"status": "failed", "summary": {"reason": reason}}))
        return 1
    print(json.dumps({"status": "passed", "summary": report}, allow_nan=False))
    return 0


__all__ = ["BuildRankPlan", "ComparableRankRows", "Main", "RankImplementationIdentity", "RankPlan"]
