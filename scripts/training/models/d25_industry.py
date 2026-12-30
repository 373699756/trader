"""Replay a published D25 model and optionally verify its sealed training population."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal

import numpy as np

from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.d25_industry_metrics import (
    IndustryDiagnostics,
    IndustryScores,
    PublishedRankings,
    PublishedSeatDiagnostics,
)
from scripts.training.models.d25_industry_returns import RankEvidenceError, RankReturnDiagnostics
from scripts.training.output_paths import RequireIndependentOutput
from scripts.training.samples.d25_history_coverage import HistoryCoverageError, HistoryWindowCoverage
from scripts.training.samples.d25_listing_impact import ListingEvidenceError, ListingImpact
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.download.infra.history_partition_repack import HistoryPartitionRepackError, RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.ports.loaded_profile import LoadedScoringProfile, ModelInput
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.tomorrow_training import ProductionTrainingWindow
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.history.history_training_input import (
    HistoryTrainingInputError,
    SQLiteHistoryTrainingInputSnapshot,
)
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError
from trader.training.infra.research_settings import LoadEvaluationCostScenarios
from trader.training.infra.resource_settings import LoadTrainingResourceSettings
from trader.training.infra.sample_builder import BuildTrainingSamples, TrainingSampleBuildRequest
from trader.training.infra.sample_cache import TrainingSampleCache
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.sample_schema import D25_CLASS_COLUMN
from trader.training.infra.sample_sequences import SampleSequenceReader
from trader.training.infra.tcn.settings import TcnFittingParameters
from trader.training.infra.training_contract import BuildTrainingContractHash
from trader.training.infra.training_settings import LoadD25TrainingSettings

if TYPE_CHECKING:
    from trader.training.infra.d25.probability_model import D25ProbabilityModel


class _ReplayMismatch(ValueError):
    """A rejected comparison with a stable, public reason."""


class _Progress:
    def __init__(self) -> None:
        self.started = time.monotonic()

    def check(self) -> None:
        if time.monotonic() - self.started >= 5400:
            raise TimeoutError("industry_replay_timeout")

    def publish(self, progress: TrainingProgress) -> None:
        self.check()


def _stamp(cache: TrainingSampleCache) -> tuple[tuple[int, ...], ...]:
    if cache.root.is_symlink() or any(
        path.is_symlink() for path in (cache.path, cache.manifest)
    ) or any(Path(f"{cache.path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        raise _ReplayMismatch("industry_replay_sample_not_isolated")
    return tuple(
        (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        for value in (cache.path.stat(), cache.manifest.stat())
    )


@contextmanager
def _verified_samples(cache: TrainingSampleCache, policy: SQLiteIoPolicy) -> Iterator[SQLiteConnection]:
    # TrainingSampleCache.open may rebuild. Only the full audit and prepared reader are allowed here.
    before = _stamp(cache)
    if not cache.audit():
        raise _ReplayMismatch("industry_replay_sample_seal_invalid")
    with SQLiteTrainingSampleIndex(
        cache.path, cache.feature_names, prepared_split_hash=cache.split_hash,
        sequence_layout=cache.sequence_layout, sample_settings=cache.sample_settings, sqlite_policy=policy,
    ):
        if _stamp(cache) != before:
            raise _ReplayMismatch("industry_replay_sample_changed")
    with SQLiteSession(
        cache.path, SQLiteConnectionOptions(read_only=True, immutable=True), sqlite_policy=policy,
    ) as connection:
        yield connection
    if _stamp(cache) != before:
        raise _ReplayMismatch("industry_replay_sample_changed")


def _score(
    connection: SQLiteConnection,
    loaded: LoadedScoringProfile,
    dates: tuple[date, ...],
    reader: SampleSequenceReader | None,
    progress: _Progress,
) -> IndustryScores:
    from trader.training.infra.d25.probability_model import ReadD25ProbabilityModel

    model = ReadD25ProbabilityModel(loaded)
    calendar = model.binding.training_calendar
    predictor = loaded.heads[Strategy.D25].predictor
    covered = frozenset(name for name, _ in model.industry_models)
    market = model.profile == "v3"
    width = V5_SAMPLE_LAYOUT.auxiliary if reader else len(model.features)
    columns = ",".join(model.features[:width])
    if reader:
        columns += ",sequence_start"
    # Training iterators skip pending outcomes. Rank every covered name before settlement.
    query = (
        f"SELECT code,industry,board,{columns},COALESCE({D25_CLASS_COLUMN}=2,-1) "
        "FROM samples WHERE trade_date=? ORDER BY code"
    )
    days: list[date] = []
    codes: list[str] = []
    industries: list[str] = []
    boards: list[str] = []
    probabilities: list[float] = []
    ranks: list[float] = []
    labels: list[int] = []
    for day in dates:
        progress.check()
        position = calendar.index(day)
        prior = calendar[position - 61:position]
        rows = [r for r in connection.run(query, (EncodeDate(day),)) if market or r[1] in covered]
        if not rows:
            raise _ReplayMismatch("industry_replay_empty_day")
        for start in range(0, len(rows), 256):
            batch = rows[start:start + 256]
            sequences = reader.read([(str(r[0]), int(r[-2])) for r in batch]) if reader else None
            inputs = tuple(
                ModelInput(
                    str(r[0]), tuple(float(value) for value in r[3:3 + width]), str(r[1]),
                    ModelPriceVolumeSequence(str(r[0]), prior, tuple(sequences[i]), model.binding.input_hash)
                    if sequences is not None else None,
                )
                for i, r in enumerate(batch)
            )
            predictions = predictor.predict(inputs)
            for row, item in zip(batch, predictions, strict=True):
                if item.code != row[0] or item.target_probability is None or not item.has_valid_probability:
                    raise _ReplayMismatch("industry_replay_prediction_mismatch")
                if market:
                    if item.rank_raw is None or not item.has_valid_rank:
                        raise _ReplayMismatch("industry_replay_rank_missing")
                    ranks.append(item.rank_raw)
                days.append(day)
                codes.append(item.code)
                industries.append(str(row[1]))
                boards.append(str(row[2]))
                probabilities.append(item.target_probability)
                labels.append(int(row[-1]))
    return IndustryScores(
        tuple(days), tuple(codes), tuple(industries), tuple(boards),
        np.asarray(probabilities, dtype=np.float64), np.asarray(labels, dtype=np.int8),
        rank_raw=np.asarray(ranks, dtype=np.float64) if market else None,
    )


def _verify(model: D25ProbabilityModel, calibration: IndustryScores, validation: IndustryScores) -> None:
    fitted = model.calibration
    observed = model.assessment
    known = calibration.labels >= 0
    settled = validation.labels >= 0
    if (
        tuple(sorted({calibration.dates[i] for i in np.flatnonzero(known)})) != model.calibration_dates
        or tuple(sorted({validation.dates[i] for i in np.flatnonzero(settled)})) != observed.scored_dates
        or observed.unavailable_reason is not None
        or known.sum() != fitted.rows or calibration.labels[known].sum() != fitted.positive_rows
        or settled.sum() != observed.scored_rows or validation.labels[settled].sum() != observed.positive_rows
        or not settled.any() or observed.brier is None
        or not math.isclose(float(calibration.probabilities[known].mean()), fitted.mean_probability, abs_tol=1e-7)
        or not math.isclose(
            float(np.square(validation.probabilities[settled] - validation.labels[settled]).mean()),
            observed.brier, abs_tol=1e-7,
        )
    ):
        raise _ReplayMismatch("industry_replay_assessment_mismatch")


def _replay(
    runtime: RuntimeSettings, profile: Literal["v2", "v3", "v5"], path: Path, *, sealed: Path | None = None,
    rank_returns: bool = False, listing_impact: bool = False,
) -> dict[str, object]:
    if listing_impact and (sealed is None or rank_returns):
        raise _ReplayMismatch("industry_listing_requires_separate_sealed_run")
    if rank_returns and sealed is None:
        raise _ReplayMismatch("industry_replay_returns_require_sealed_samples")
    from trader.bootstrap import BuildSQLitePolicy
    from trader.training.infra.d25.probability_model import LoadD25ScoringProfile, ReadD25ProbabilityModel
    from trader.training.infra.engine import ProfileTrainingRequest, _sample_cache_for

    progress = _Progress()
    paths = runtime.data_paths
    policy = BuildSQLitePolicy(runtime)
    resources = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown")
    settings = resources.samples
    if sealed is not None:
        if not sealed.is_absolute() or sealed.is_symlink():
            raise _ReplayMismatch("industry_replay_sample_path_invalid")
        RequireIndependentOutput(sealed, runtime.project_root)
        RequireIndependentOutput(sealed, paths.root)
    elif profile == "v3":
        raise _ReplayMismatch("industry_replay_market_requires_sealed_samples")
    target = LoadPredictionTargets(runtime.strategy_config_path).for_profile(profile, Strategy.D25)
    loaded = LoadD25ScoringProfile(paths.models, profile, target)
    model = ReadD25ProbabilityModel(loaded)
    training = LoadD25TrainingSettings(runtime.project_root, profile)
    contract = StandardD25Profile(profile, history_sessions=training.history_sessions)
    binding = model.binding
    history = SQLiteHistoryTrainingInputSnapshot.open(
        paths.history, industry_snapshot=binding.industry_snapshot, sqlite_policy=policy,
    )
    snapshot = history.snapshot
    calendar = snapshot.calendar.open_dates
    # The calibration-only rebuild needs one fit anchor. Sealed coverage needs the entire original split.
    plan = BuildProfileDiagnosticPlan(
        calendar, source_cutoff=snapshot.source_cutoff, fit_sessions=training.fit_dates if sealed is not None else 1,
        history_sessions=contract.history_sessions, algorithm=contract.algorithm, v2_window=training.v2_window,
    )
    if (
        snapshot.training_input_hash != binding.input_hash or calendar != binding.training_calendar
        or model.features != contract.heads[0].feature_manifest.names
        or plan.calibration_dates != model.calibration_dates or plan.validation_dates != model.assessment.validation_dates
        or (plan.fitting_dates + plan.early_stopping_dates)[-1] != model.fitting_dates[-1]
    ):
        raise _ReplayMismatch("industry_replay_input_mismatch")
    layout = V5_SAMPLE_LAYOUT if profile == "v5" else None
    observed = model.assessment
    details: dict[str, object] = {}
    if sealed is not None:
        threads = (training.fitting.compute_threads if isinstance(training.fitting, TcnFittingParameters)
                   else resources.cpu.profile_threads.for_profile(profile))
        if (
            plan.fitting_dates + plan.early_stopping_dates != model.fitting_dates
            or BuildTrainingContractHash(contract, contract.heads[0], training, compute_threads=threads)
            != binding.training_contract_hash
        ):
            raise _ReplayMismatch("industry_replay_training_contract_mismatch")
        request = ProfileTrainingRequest(
            paths.history, paths.models, contract, contract.heads, training, progress, sample_root=sealed,
            sample_settings=settings, industry_snapshot=binding.industry_snapshot, d25_target=target,
            compute_threads=threads,
        )
        cache = _sample_cache_for(snapshot, plan, request, sqlite_policy=policy)
        details.update(
            sample_identity=cache.identity, split_hash=plan.content_hash,
            history_hash=binding.price_snapshot_hash, industry_hash=binding.industry_content_hash,
            training_run_hash=binding.training_run_hash,
        )
        source = _verified_samples(cache, policy)
    else:
        with SQLiteTrainingSampleIndex(
            path, model.features, sample_settings=settings, sequence_layout=layout, sqlite_policy=policy,
        ) as index:
            BuildTrainingSamples(TrainingSampleBuildRequest(
                history, snapshot.training_codes, ProductionTrainingWindow(plan, calendar), index,
                contract, progress, d25_target=target,
            ))
            if index.d25_validation_counts() != (observed.sample_rows, observed.labeled_rows):
                raise _ReplayMismatch("industry_replay_population_mismatch")
        source = SQLiteSession(path, SQLiteConnectionOptions(read_only=True, immutable=True), sqlite_policy=policy)
    if listing_impact:
        details["target_identity"] = target.identity
        with source as connection:
            try:
                evidence = ListingImpact(connection, history, model, progress.check)
                details["listing_impact"] = evidence
                if evidence["short_listing_rows"]:
                    details["reason"] = "listing_interval_mismatch"
            except ListingEvidenceError as exc:
                # Keep member evidence only after both the seal and publication guards have run.
                details.update(reason=str(exc), listing_impact=exc.evidence())
    else:
        with source as connection:
            if sealed is not None:
                details["coverage"] = HistoryWindowCoverage(
                    connection, history, plan, model, training.fitting.minimum_industry_training_rows, progress.check,
                )
            reader = SampleSequenceReader(connection, layout, cache_bytes=settings.sequence_cache_bytes) if layout else None
            calibration = _score(connection, loaded, plan.calibration_dates, reader, progress)
            validation = _score(connection, loaded, plan.validation_dates, reader, progress)
        _verify(model, calibration, validation)
        details["validation_scored"] = len(validation.codes)
        if sealed is None:
            details["comparison"] = IndustryDiagnostics(calibration, validation)
        else:
            rankings = PublishedRankings(validation)
            details.update(
                published=PublishedSeatDiagnostics(validation, rankings),
                calibration_rows=model.calibration.rows, calibration_hits=model.calibration.positive_rows,
                calibration_mean=model.calibration.mean_probability, calibration_raw_slope=model.calibration.raw_slope,
                calibration_slope=model.calibration.slope,
            )
            if rank_returns:
                details["rank_returns"] = RankReturnDiagnostics(
                    validation, rankings, history, target, LoadEvaluationCostScenarios(runtime.config_path.parent),
                    progress.check,
                )
    after = SQLiteHistoryTrainingInputSnapshot.open(
        paths.history, industry_snapshot=binding.industry_snapshot, sqlite_policy=policy,
    )
    if after.snapshot != snapshot or LoadD25ScoringProfile(paths.models, profile, target).publications != loaded.publications:
        raise _ReplayMismatch("industry_replay_inputs_changed")
    return {
        "profile": profile, "model_hash": loaded.publications[0].model_hash, "input_hash": binding.input_hash,
        "scope": "production_diagnostic_dates", "production_authority": False, "terminal_holdout_opened": False,
        "calibration_dates": [d.isoformat() for d in plan.calibration_dates],
        "validation_dates": [d.isoformat() for d in plan.validation_dates],
        "validation_samples": observed.sample_rows,
        "validation_scored_settled": observed.scored_rows,
        "baseline_brier": observed.baseline_brier, "calibration_method": model.calibration.method,
        **details,
    }


def Main() -> int:
    """Emit a bounded report, including a safe failure category on rejected inputs."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--profile", required=True, choices=("v2", "v3", "v5"))
    parser.add_argument("--sealed-samples", type=Path, help="independent copy of this profile's sealed sample directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rank-returns", action="store_true", help="compare validation ranks and same-board swaps on sealed samples")
    mode.add_argument("--listing-impact", action="store_true", help="audit validation listing boundaries without scoring")
    args = parser.parse_args()
    try:
        runtime = LoadRuntimeSettings(args.config)
        with ReadOnlyTrainingSource(runtime.data_paths.history), TemporaryDirectory(prefix="industry-diagnostic-") as work:
            RequireHistoryRepackIdle(runtime.data_paths.history)
            report = _replay(
                runtime, args.profile, Path(work) / "samples.sqlite3", sealed=args.sealed_samples,
                rank_returns=args.rank_returns, listing_impact=args.listing_impact,
            )
    except (
        ProfilePublicationBusyError, HistoryTrainingInputError, HistoryPartitionRepackError,
        ImportError, OSError, sqlite3.Error, ValueError,
    ) as exc:
        reason = str(exc) if isinstance(exc, (_ReplayMismatch, HistoryCoverageError, RankEvidenceError)) else type(exc).__name__
        print(json.dumps({"status": "failed", "summary": {"profile": args.profile, "reason": reason}}))
        return 1
    failed = "reason" in report
    print(json.dumps({"status": "failed" if failed else "passed", "summary": report}, ensure_ascii=False, allow_nan=False))
    return int(failed)
