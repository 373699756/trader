"""Run isolated Tomorrow development comparisons with independent fitting windows."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from array import array
from collections.abc import Callable, Generator
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime
from datetime import time as clock_time
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
from threadpoolctl import threadpool_limits

from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.study_implementation import StudyImplementationIdentity
from scripts.training.models.tomorrow_breadth import AddBreadthColumn, BreadthInteraction
from scripts.training.models.tomorrow_downside import DownsideLabel, FitDownside
from scripts.training.models.tomorrow_loss_weight import (
    INDEPENDENT_WINDOW,
    LAST_OBSERVED,
    LOSS_WEIGHT_CHANGE,
    PrepareLossWeightedTree,
    RequireIndependentDay,
)
from scripts.training.models.tomorrow_rank_metrics import RankAdmission
from scripts.training.models.tomorrow_selection_metrics import AdmittedLocal, SelectionComparison, VolatilityDay
from trader.download.infra.history_partition_repack import RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.domain.scoring.profile_selection import ParseTrainingProfiles
from trader.recommendation.infra.settings.company import LoadCompanyScoringPolicy
from trader.training.domain.evaluation.history_qualification import (
    AggregateHistoryQualification,
    HistoryDayQualification,
)
from trader.training.domain.evaluation.research_identity import CanonicalResearchHash
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.study_factors import ComputeStudyFactors
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.domain.evaluation.study_local import (
    ConstrainedLocalWeights,
    LocalStudyRanks,
    LocalStudyScores,
    LocalWeights,
    MeasureLocalSpread,
)
from trader.training.domain.evaluation.study_run import StudyRun
from trader.training.domain.evaluation.study_schedule import (
    RollingStudySplits,
    StudyCandidate,
    StudySplit,
    StudyWorkspaceBytes,
)
from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix
from trader.training.infra.research.study_features import StudyAdmission, StudyPopulation
from trader.training.infra.research.study_fit import StudyFitRunner, StudyFoldInputs
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research_settings import LoadResearchPlan
from trader.training.infra.resource_settings import LoadTrainingResourceSettings

_LOSS_BATCHES = ("v2-loss-weight", "v2-loss-weight-independent")
_BATCHES = ("v1-v2", "v5", "v2-volatility", *_LOSS_BATCHES)


@dataclass(frozen=True, slots=True)
class Trial:
    control: StudyCandidate
    candidate: StudyCandidate
    split: StudySplit


def SelectionTrials(calendar: tuple[date, ...], plan: ResearchExecutionPlan, batch: str) -> tuple[Trial, ...]:
    if batch == "v2-loss-weight-independent":
        first, last = INDEPENDENT_WINDOW
        if (
            LAST_OBSERVED not in calendar or first not in calendar or last not in calendar
            or calendar.index(first) - calendar.index(LAST_OBSERVED) != 6
        ):
            raise StudyAlgorithmUnavailableError("selection_independent_dates_unavailable")
    elif batch in ("v2-volatility", "v2-loss-weight"):
        first, last = date(2024, 11, 12), date(2024, 12, 23)
    else:
        first, last = date(2025, 3, 27), date(2025, 5, 13)
    dates = tuple(day for day in calendar if first <= day <= last)
    if (
        batch not in _BATCHES or len(dates) != 30
        or dates[0] != first or dates[-1] != last
        or plan.settings.tomorrow_embargo_sessions != 5 or plan.settings.terminal_holdout_sessions < 200
    ):
        raise StudyAlgorithmUnavailableError("selection_plan_invalid")
    trials = []
    profiles: tuple[ScoringProfileId, ...] = ("v2", "v1")
    if batch != "v1-v2":
        profiles = ("v5",) if batch == "v5" else ("v2",)
    for profile in profiles:
        target = plan.prediction_targets.for_profile(profile, Strategy.TOMORROW)
        if profile == "v1":
            base = StudyCandidate("v1", target, "logistic", 500, ())
            other = replace(base, local_rule="rolling", change="local_rule")
        elif profile == "v2":
            base = StudyCandidate("v2", target, "lightgbm", 750, ())
            change = "volatility_top20" if batch == "v2-volatility" else "up_minus_down"
            other = replace(base, change=LOSS_WEIGHT_CHANGE if batch in _LOSS_BATCHES else change)
        else:
            base = StudyCandidate("v5", target, "tcn", 120, ())
            other = replace(base, change="features", factors=("breadth_open_return_pct",))
        splits = RollingStudySplits(base, calendar, dates, 1, plan)
        if (
            target.threshold_bps != 500 or not splits or calendar.index(splits[0].fitting[0]) < 61
            or splits != RollingStudySplits(other, calendar, dates, 1, plan)
        ):
            raise StudyAlgorithmUnavailableError("selection_window_invalid")
        trials.append(Trial(base, other, splits[0]))
    if len(trials) == 2 and trials[0].split.dates[-len(trials[1].split.dates):] != trials[1].split.dates:
        raise StudyAlgorithmUnavailableError("selection_dates_mismatch")
    return tuple(trials)


class _History(StudyHistory):
    def days(self, dates: tuple[date, ...], *, lookback: int = 120) -> Generator[StudyDay, None, None]:
        # Both the V1 local score and the V2 volatility comparison use 20 completed returns.
        yield from super().days(dates, lookback=21 if lookback == 1 else lookback)

    def required_codes(self, day: StudyDay) -> frozenset[str]:
        """Use the same completed reference as the signal, never the latest ST classification."""
        stamp = day.trade_date
        close = datetime.combine(stamp, clock_time(15), ZoneInfo("Asia/Shanghai"))
        observation = self._references.read_as_of(close)
        if observation is None or observation.reference.identity != day.qualification.reference_hash:
            raise StudyAlgorithmUnavailableError("selection_independent_reference_unavailable")
        reference = observation.reference
        listed = frozenset(
            item.code for item in reference.official_universe
            if item.listed_on <= stamp and (item.delisted_on is None or stamp < item.delisted_on)
        )
        if len(listed) != day.qualification.coverage.official or any(row.code not in listed for row in day.rows):
            raise StudyAlgorithmUnavailableError("selection_independent_population_incomplete")
        return frozenset(item.code for item in reference.eligible_universe if item.code in listed)


@dataclass(frozen=True, slots=True)
class _Local:
    day: date
    full: tuple[tuple[str, float], ...]
    rolling: tuple[tuple[str, float], ...]
    admitted: AdmittedLocal


class _Observations:
    """Align the additional target or feature to the exact rows retained by the common fitter."""

    def __init__(self, trials: tuple[Trial, ...], source: _History) -> None:
        self._source = source
        self.main = trials[0]
        self.local = trials[1] if len(trials) == 2 else None
        self.losses = array("b")
        self.interactions = array("f")
        self.spreads: list[LocalWeights] = []
        self.scores: list[_Local] = []
        self.volatility: list[VolatilityDay] = []
        self.admissions: list[RankAdmission] = []
        self.inputs: list[HistoryDayQualification] = []
        self.counts: list[int] = []
        self.membership: list[str] = []

    def capture(self, day: StudyDay, population: StudyPopulation) -> None:
        split = self.main.split
        stamp = day.trade_date
        info = day.qualification
        if (
            len(self.inputs) >= len(split.dates) or stamp != split.dates[len(self.inputs)]
            or info.company_issue or not info.company_hash
            or self.inputs and info.company_hash != self.inputs[0].company_hash
        ):
            raise StudyAlgorithmUnavailableError("selection_source_changed")
        self.inputs.append(info)
        if len(self.inputs) == 1 or len(self.inputs) % 25 == 0:
            print(f"samples {len(self.inputs)}/{len(split.dates)} {stamp}", file=sys.stderr, flush=True)
        if stamp in split.evaluation:
            if self.main.candidate.change == LOSS_WEIGHT_CHANGE and split.evaluation[0] == INDEPENDENT_WINDOW[0]:
                RequireIndependentDay(day, self.main.control.target, self._source.required_codes(day))
            eligible = day.population(Strategy.TOMORROW)
            if tuple(item.security for item in population.rows) != eligible:
                raise StudyAlgorithmUnavailableError("selection_pre_filter_population_changed")
            positions, vetoes = StudyAdmission(eligible, self.main.control)
            admitted = tuple(eligible[i] for i in positions)
            self.admissions.append(RankAdmission(
                stamp, tuple(row.code for row in admitted), vetoes,
                tuple(row.code for row in eligible if row.change_pct is None),
            ))
            if self.main.candidate.change == "volatility_top20":
                values = ComputeStudyFactors(eligible, ("volatility_20d",))
                self.volatility.append(VolatilityDay(stamp, tuple(
                    (row.code, value) for row, (value,) in zip(eligible, values, strict=True)
                )))
            if self.local is not None:
                # Percentiles and risk deductions must use the population of each decision.
                weights = ConstrainedLocalWeights(tuple(self.spreads))
                if weights is None:
                    raise StudyAlgorithmUnavailableError("study_local_weights_unavailable")
                self.scores.append(_Local(
                    stamp,
                    LocalStudyScores(eligible, self.local.control, None, None),
                    LocalStudyScores(eligible, self.local.candidate, weights, None),
                    AdmittedLocal(
                        LocalStudyScores(admitted, self.local.control, None, None),
                        LocalStudyScores(admitted, self.local.candidate, weights, None),
                    ),
                ))
        rows = tuple(item.security for item in population.rows if item.features is not None)
        retained = rows if stamp >= split.calibration[0] else tuple(
            row for row in rows if row.hit(self.main.control.target) is not None
        )
        self.counts.append(len(retained))
        codes = tuple(row.code for row in retained)
        self.membership.append(CanonicalResearchHash((stamp, codes)))
        if self.main.candidate.change == LOSS_WEIGHT_CHANGE:
            if stamp <= split.fitting[-1]:
                self.losses.extend(DownsideLabel(row.realized(Strategy.TOMORROW)) for row in retained)
            return
        if self.main.control.profile == "v5":
            self.interactions.extend(BreadthInteraction(day, codes))
            return
        if self.local is None:
            return
        if stamp < split.evaluation[0]:
            self.losses.extend(
                DownsideLabel(row.realized(Strategy.TOMORROW)) if row.hit(self.main.control.target) is not None else -1
                for row in retained
            )
        if stamp in split.fitting[-60:]:
            spread = MeasureLocalSpread(LocalStudyRanks(rows), tuple(
                (row.code, label) for row in rows if (label := row.hit(self.local.control.target)) is not None
            ))
            if spread is not None:
                self.spreads.append(spread)


def _local_inputs(
    inputs: StudyFoldInputs, trial: Trial, evidence: _Observations, calendar: tuple[date, ...],
) -> StudyFoldInputs:
    first = calendar.index(trial.split.fitting[0])
    fitting = inputs.fitting
    start = int(np.searchsorted(fitting.dates, first))
    if tuple(np.unique(fitting.dates[start:])) != tuple(calendar.index(d) for d in trial.split.fitting):
        raise StudyAlgorithmUnavailableError("selection_v1_fitting_dates_incomplete")
    fitted = StudyMatrix(
        fitting.features[start:], fitting.labels[start:], fitting.returns_pct[start:], fitting.dates[start:],
        fitting.industries[start:], fitting.regimes[start:],
    )
    evaluation = []
    for day, observed, gate in zip(inputs.evaluation, evidence.scores, evidence.admissions, strict=True):
        local = dict(observed.full)
        present = local.keys() & set(gate.retained)
        if (
            day.trade_date != observed.day or day.trade_date != gate.trade_date
            or present != dict(observed.admitted.full).keys()
            or present != dict(observed.admitted.rolling).keys()
        ):
            raise StudyAlgorithmUnavailableError("selection_v1_coverage_changed")
        positions = tuple(
            None if position is None else (position[0], local.get(row[0]))
            for row, position in zip(day.population, day.positions, strict=True)
        )
        evaluation.append(replace(day, positions=positions))
    return replace(inputs, fitting=fitted, evaluation=tuple(evaluation))


def _rerank(control: StudyRun, evidence: _Observations) -> StudyRun:
    weights = ConstrainedLocalWeights(tuple(evidence.spreads))
    if weights is None:
        raise StudyAlgorithmUnavailableError("study_local_weights_unavailable")
    forecasts = []
    for day, observed in zip(control.forecasts, evidence.scores, strict=True):
        scores = dict(observed.rolling)
        if observed.day != day.trade_date or scores.keys() != dict(observed.full).keys():
            raise StudyAlgorithmUnavailableError("selection_v1_coverage_changed")
        forecasts.append(replace(day, signals=tuple(
            replace(item, local_score=scores[item.code]) for item in day.signals
        )))
    return StudyRun(tuple(forecasts), (replace(control.receipts[0], rolling_local_weights=weights),))


def _implementation() -> str:
    return StudyImplementationIdentity(__file__, (
        "tomorrow_selection_metrics.py", "tomorrow_breadth.py", "tomorrow_downside.py",
        "d25_market_metrics.py", "tomorrow_rank_metrics.py", "tomorrow_loss_weight.py", "tomorrow_failure_analysis.py",
    ))


def _attach_breadth(inputs: StudyFoldInputs, observed: _Observations) -> StudyFoldInputs:
    column = np.frombuffer(observed.interactions, dtype=np.float32)
    start = len(inputs.fitting.labels)
    end = start + len(inputs.early.labels)
    return replace(
        inputs, fitting=AddBreadthColumn(inputs.fitting, column[:start]),
        early=AddBreadthColumn(inputs.early, column[start:end]),
        prediction=AddBreadthColumn(inputs.prediction, column[end:]),
    )


def _matrix_hash(inputs: StudyFoldInputs, check: Callable[[], None]) -> str:
    digest = sha256()
    for part in (inputs.fitting, inputs.early, inputs.prediction):
        check()
        for column in (part.features, part.dates, part.labels, part.returns_pct):
            digest.update(column.data)
        if part.sequences is not None:
            digest.update(part.sequences.offsets.data)
            # Unpopulated space in the sequence pool is uninitialized. Only bind addressed rows.
            for start in range(0, len(part.labels), 256):
                check()
                digest.update(part.sequences.batch(part.features, slice(start, start + 256)).data)
    digest.update(inputs.calibration_labels.data)
    return digest.hexdigest()


def _partition_report(split: StudySplit, evidence: _Observations) -> dict[str, object]:
    qualified = {day.trade_date: day for day in evidence.inputs}
    counts = dict(zip(evidence.main.split.dates, evidence.counts, strict=True))
    report: dict[str, object] = {}
    for name, dates in (
        ("fitting", split.fitting), ("early", split.early),
        ("calibration", split.calibration), ("evaluation", split.evaluation),
    ):
        coverage = AggregateHistoryQualification(tuple(qualified[day] for day in dates))
        report[name] = {
            "first": dates[0].isoformat(), "last": dates[-1].isoformat(), "sessions": len(dates),
            "dates_hash": CanonicalResearchHash(dates), "matrix_rows": sum(counts[day] for day in dates),
            "gaps": coverage.failure_reasons,
        }
    return report


class SelectionRunner(StudyFitRunner):
    """One daily fold per batch. Only pre-registered views can reach each estimator."""

    def compare(
        self, trials: tuple[Trial, ...], evidence: _Observations, costs: tuple[float, ...],
        required: int, check: Callable[[], None], *, identity: str, implementation: str,
    ) -> dict[str, object]:
        main = trials[0]
        calendar = self._source.calendar
        with self._budget.reserve(required, check):
            self._source.check_publication()
            inputs = self._prepare_fold(main.control, main.split, check, None)
            self._source.check_publication()
            inputs.freeze()
            parts = (inputs.fitting, inputs.early, inputs.prediction)
            dates = np.concatenate(tuple(part.dates for part in parts))
            if (
                tuple(row.trade_date for row in evidence.inputs) != main.split.dates
                or tuple(gate.trade_date for gate in evidence.admissions) != main.split.evaluation
                or not np.array_equal(dates, np.repeat([calendar.index(day) for day in main.split.dates], evidence.counts))
                or np.any(inputs.prediction.labels != -1) or not np.isnan(inputs.prediction.returns_pct).all()
            ):
                raise StudyAlgorithmUnavailableError("selection_rows_misaligned")
            del dates
            matrix = _matrix_hash(inputs, check)
            reports: dict[str, object] = {}
            for trial in trials:
                check()
                self._source.check_publication()
                if _implementation() != implementation:
                    raise StudyAlgorithmUnavailableError("selection_identity_changed")
                profile, split = trial.control.profile, trial.split
                print(f"fitting {profile}", file=sys.stderr, flush=True)
                fold = _local_inputs(inputs, trial, evidence, calendar) if profile == "v1" else inputs
                receipt, days = self._score_fold(trial.control, split, check, None, fold, trial == main)
                control = StudyRun(days, (receipt,))
                self._source.check_publication()
                if _implementation() != implementation:
                    raise StudyAlgorithmUnavailableError("selection_identity_changed")
                downside = None
                loss_receipt = None
                weight_receipt = None
                admitted_local = None
                if profile == "v1":
                    candidate = _rerank(control, evidence)
                    admitted_local = tuple(item.admitted for item in evidence.scores)
                    auxiliary = CanonicalResearchHash(tuple(
                        CanonicalResearchHash(row) for row in evidence.scores
                    ))
                elif trial.candidate.change == "volatility_top20":
                    candidate = control
                    auxiliary = CanonicalResearchHash(tuple(CanonicalResearchHash(row) for row in evidence.volatility))
                elif trial.candidate.change == LOSS_WEIGHT_CHANGE:
                    labels = np.frombuffer(evidence.losses, dtype=np.int8)
                    auxiliary = sha256(labels.data).hexdigest()
                    weighted = PrepareLossWeightedTree(fold.fitting, labels)
                    weight_receipt = asdict(weighted.receipt)
                    runner = SelectionRunner(
                        self._source, self._budget, monotonic=self._monotonic, cpu_time=self._cpu_time, fit=weighted,
                    )
                    result, forecast = runner._score_fold(trial.candidate, split, check, None, fold, False)
                    candidate = StudyRun(forecast, (result,))
                elif profile == "v2":
                    labels = np.frombuffer(evidence.losses, dtype=np.int8)
                    labels.flags.writeable = False
                    auxiliary = sha256(labels.data).hexdigest()
                    middle = len(fold.fitting.labels)
                    end = middle + len(fold.early.labels)
                    if len(labels) != end + len(fold.calibration_labels):
                        raise StudyAlgorithmUnavailableError("selection_downside_extent_invalid")
                    estimate = FitDownside(
                        replace(fold.fitting, labels=labels[:middle]), replace(fold.early, labels=labels[middle:end]),
                        fold.prediction, labels[end:], check,
                    )
                    sizes = tuple(len(day.signals) for day in days)
                    if sum(sizes) != estimate.probabilities.size:
                        raise StudyAlgorithmUnavailableError("selection_prediction_extent_invalid")
                    downside = tuple(tuple(float(v) for v in group) for group in np.split(
                        estimate.probabilities, np.cumsum(sizes)[:-1],
                    ))
                    candidate = control
                    loss_receipt = asdict(estimate.receipt)
                else:
                    enriched = _attach_breadth(fold, evidence)
                    auxiliary = sha256(memoryview(evidence.interactions)).hexdigest()
                    result, forecast = self._score_fold(trial.candidate, split, check, None, enriched, False)
                    candidate = StudyRun(forecast, (result,))
                    del enriched
                if _matrix_hash(inputs, check) != matrix:
                    raise StudyAlgorithmUnavailableError("selection_matrix_changed")
                reports[profile] = {
                    "control": trial.control.identifier, "candidate": trial.candidate.identifier,
                    "partitions": _partition_report(split, evidence),
                    "training": [asdict(control.receipts[0]), asdict(candidate.receipts[0])],
                    "downside": loss_receipt, "shared_matrix": matrix, "auxiliary_inputs": auxiliary,
                    **({"loss_weight": weight_receipt} if weight_receipt is not None else {}),
                    "comparison": SelectionComparison(
                        (trial.control, trial.candidate), (control, candidate), split, calendar, costs, downside,
                        admissions=tuple(evidence.admissions), admitted_local=admitted_local,
                        volatility=tuple(evidence.volatility) or None,
                        identity=identity, check=check,
                    ),
                }
                del control, candidate, days
                self._source.check_publication()
            return reports


def _run(config: Path, runtime: RuntimeSettings, batch: str, deadline: float) -> dict[str, object]:
    from trader.bootstrap import BuildSQLitePolicy

    def check() -> None:
        if time.monotonic() >= deadline:
            raise StudyAlgorithmUnavailableError("selection_timeout")

    implementation = _implementation()
    # Import the selected estimator before reading history, including its optional native dependencies.
    if batch == "v5":
        from trader.training.infra.research.study_networks import NetworkScores
        if not callable(NetworkScores):
            raise StudyAlgorithmUnavailableError("selection_network_unavailable")
    else:
        from trader.training.infra.research.study_trees import TreeScores
        if not callable(TreeScores):
            raise StudyAlgorithmUnavailableError("selection_tree_unavailable")
    packages = ("numpy", "lightgbm", "torch") if batch == "v5" else ("numpy", "lightgbm")
    versions = tuple((name, version(name)) for name in packages)
    plan = LoadResearchPlan(config.parent, runtime.strategy_config_path)
    RequireHistoryRepackIdle(runtime.data_paths.history)
    capacity = min(3 * 1024**3, FittingMemoryCapacity(
        LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").memory,
    ))
    source = _History(
        runtime.data_paths.root, sqlite_policy=BuildSQLitePolicy(runtime),
        cancel_requested=lambda: time.monotonic() >= deadline,
        company_policy=LoadCompanyScoringPolicy(runtime.strategy_config_path).events,
    )
    trials = SelectionTrials(source.calendar, plan, batch)
    universe = source.universe_size
    # Keep the admitted and full forecasts together. V1 also holds four sets of daily
    # local ranks and the 250 extra training dates still owned by the V2 matrix.
    retained = 30 * (1600 if batch == "v1-v2" else 1100)
    extra = 250 * 38 if batch == "v1-v2" else len(trials[0].split.dates) * 8 * 4
    required = max(StudyWorkspaceBytes(
        universe, len(trial.split.evaluation), trial.candidate,
        splits=(trial.split,), calendar=source.calendar,
    ) for trial in trials) + universe * (retained + extra)
    if required > capacity:
        raise StudyAlgorithmUnavailableError("selection_memory_insufficient")
    first, = source.days(trials[0].split.fitting[:1], lookback=0)
    company = first.qualification.company_hash
    if first.qualification.company_issue or not company:
        raise StudyAlgorithmUnavailableError("selection_company_unverified")
    del first
    identity = CanonicalResearchHash((
        trials, plan.content_hash, implementation, source.snapshot_hash, company, versions, required, capacity,
    ))
    print(f"registered {identity} required_bytes={required} capacity_bytes={capacity}", file=sys.stderr, flush=True)
    evidence = _Observations(trials, source)
    runner = SelectionRunner(
        source, TrainingMemoryBudget(capacity), monotonic=time.monotonic, cpu_time=time.process_time,
        observe_population=evidence.capture, evaluate_before_filters=True,
    )
    costs = tuple(item.round_trip_return for item in plan.cost_scenarios)
    reports = runner.compare(
        trials,
        evidence,
        costs,
        required,
        check,
        identity=identity,
        implementation=implementation,
    )
    if evidence.inputs[0].company_hash != company or _implementation() != implementation:
        raise StudyAlgorithmUnavailableError("selection_identity_changed")
    coverage = AggregateHistoryQualification(tuple(evidence.inputs[-len(trials[0].split.evaluation):]))
    input_hash = CanonicalResearchHash((
        tuple(evidence.inputs), tuple(evidence.membership), tuple(evidence.admissions),
    ))
    source.check_publication()
    check()
    independent = batch == "v2-loss-weight-independent"
    return {
        "registration": identity, "history": source.snapshot_hash, "company": company,
        "implementation": implementation, "plan": plan.content_hash, "versions": dict(versions),
        "inputs": input_hash, "coverage": asdict(coverage.totals),
        "gaps": coverage.failure_reasons, "memory_bytes": capacity, "required_bytes": required,
        "results": reports, "scope": "out_of_time_daily_proxy" if independent else "development_daily_proxy",
        **({"independent_evaluation": {
            "last_observed": LAST_OBSERVED.isoformat(),
            "planned_first": INDEPENDENT_WINDOW[0].isoformat(),
            "planned_last": INDEPENDENT_WINDOW[1].isoformat(),
            "evaluated": independent,
            "gap": None if independent else "independent_sample_not_evaluated",
            "point_in_time_parity_proven": False,
        }} if batch in _LOSS_BATCHES else {}),
        "terminal_holdout_opened": False,
        "production_authority": False,
    }


def Main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--batch", choices=_BATCHES, required=True)
    args = parser.parse_args()
    try:
        if args.batch == "v5":
            try:
                ParseTrainingProfiles("v5")
            except ValueError as exc:
                raise StudyAlgorithmUnavailableError(str(exc)) from exc
        runtime = LoadRuntimeSettings(args.config)
        with ReadOnlyTrainingSource(runtime.data_paths.history), threadpool_limits(limits=1):
            result = _run(args.config, runtime, args.batch, time.monotonic() + 10_800)
        encoded = json.dumps({"status": "passed", "summary": result}, allow_nan=False)
    except (ValueError, RuntimeError, OSError, ImportError, MemoryError, sqlite3.Error) as exc:
        reason = type(exc).__name__
        if isinstance(exc, StudyAlgorithmUnavailableError) or str(exc) in {
            "study_dates_outside_development_period", "study_daily_evidence_changed",
            "study_price_publication_changed", "study_company_publication_changed", "company_publication_unreadable",
        }:
            reason = str(exc)
        print(json.dumps({"status": "failed", "summary": {"reason": reason}}))
        return 1
    print(encoded)
    return 0
