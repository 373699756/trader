"""Replay a published D25 industry model on its own calibration and validation dates."""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import time
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

import numpy as np

from scripts.training.jobs.training_source_guard import ReadOnlyTrainingSource
from scripts.training.models.d25_industry_metrics import IndustryDiagnostics, IndustryScores
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from trader.bootstrap import BuildSQLitePolicy
from trader.download.infra.history_partition_repack import HistoryPartitionRepackError, RequireHistoryRepackIdle
from trader.infra.settings import LoadRuntimeSettings, RuntimeSettings
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession
from trader.recommendation.application.ports.loaded_profile import LoadedScoringProfile, ModelInput
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.tomorrow_training import ProductionTrainingWindow
from trader.training.application.training_progress import TrainingProgress
from trader.training.domain.profile_training import BuildProfileDiagnosticPlan
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import D25ProbabilityModel, LoadD25ScoringProfile, ReadD25ProbabilityModel
from trader.training.infra.history.history_training_input import HistoryTrainingInputError, SQLiteHistoryTrainingInputSnapshot
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError
from trader.training.infra.resource_settings import LoadTrainingResourceSettings
from trader.training.infra.sample_builder import BuildTrainingSamples, TrainingSampleBuildRequest
from trader.training.infra.sample_index import SQLiteTrainingSampleIndex
from trader.training.infra.sample_schema import D25_HIT_COLUMN
from trader.training.infra.sample_sequences import SampleSequenceReader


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


def _score(
    connection: SQLiteConnection,
    loaded: LoadedScoringProfile,
    dates: tuple[date, ...],
    reader: SampleSequenceReader | None,
    progress: _Progress,
) -> IndustryScores:
    model = ReadD25ProbabilityModel(loaded)
    calendar = model.binding.training_calendar
    predictor = loaded.heads[Strategy.D25].predictor
    covered = frozenset(name for name, _ in model.industry_models)
    width = V5_SAMPLE_LAYOUT.auxiliary if reader else len(model.features)
    columns = ",".join(model.features[:width])
    if reader:
        columns += ",sequence_start"
    # Training iterators skip pending outcomes. Rank every covered name before settlement.
    query = (
        f"SELECT code,industry,board,{columns},COALESCE({D25_HIT_COLUMN},-1) "
        "FROM samples WHERE trade_date=? ORDER BY code"
    )
    days: list[date] = []
    codes: list[str] = []
    industries: list[str] = []
    boards: list[str] = []
    probabilities: list[float] = []
    labels: list[int] = []
    for day in dates:
        progress.check()
        position = calendar.index(day)
        prior = calendar[position - 61:position]
        rows = [r for r in connection.run(query, (EncodeDate(day),)).fetchall() if r[1] in covered]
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
                if item.code != row[0] or item.target_probability is None:
                    raise _ReplayMismatch("industry_replay_prediction_mismatch")
                days.append(day)
                codes.append(item.code)
                industries.append(str(row[1]))
                boards.append(str(row[2]))
                probabilities.append(item.target_probability)
                labels.append(int(row[-1]))
    return IndustryScores(
        tuple(days), tuple(codes), tuple(industries), tuple(boards),
        np.asarray(probabilities, dtype=np.float64), np.asarray(labels, dtype=np.int8),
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


def _replay(runtime: RuntimeSettings, profile: Literal["v2", "v5"], path: Path) -> dict[str, object]:
    progress = _Progress()
    paths = runtime.data_paths
    policy = BuildSQLitePolicy(runtime)
    settings = LoadTrainingResourceSettings(runtime.project_root, runtime.disk_medium or "unknown").samples
    target = LoadPredictionTargets(runtime.strategy_config_path).for_profile(profile, Strategy.D25)
    loaded = LoadD25ScoringProfile(paths.models, profile, target)
    model = ReadD25ProbabilityModel(loaded)
    contract = StandardD25Profile(profile)
    binding = model.binding
    history = SQLiteHistoryTrainingInputSnapshot.open(
        paths.history, industry_snapshot=binding.industry_snapshot, sqlite_policy=policy,
    )
    snapshot = history.snapshot
    calendar = snapshot.calendar.open_dates
    # No fitting. Keep one calendar anchor and the normal gaps ahead of calibration.
    plan = BuildProfileDiagnosticPlan(
        calendar, source_cutoff=snapshot.source_cutoff, fit_sessions=1,
        history_sessions=contract.history_sessions, algorithm=contract.algorithm,
    )
    if (
        snapshot.training_input_hash != binding.input_hash or calendar != binding.training_calendar
        or plan.calibration_dates != model.calibration_dates or plan.validation_dates != model.assessment.validation_dates
        or plan.fitting_dates[-1] != model.fitting_dates[-1]
    ):
        raise _ReplayMismatch("industry_replay_input_mismatch")
    layout = V5_SAMPLE_LAYOUT if profile == "v5" else None
    with SQLiteTrainingSampleIndex(
        path, model.features, sample_settings=settings, sequence_layout=layout, sqlite_policy=policy,
    ) as index:
        BuildTrainingSamples(TrainingSampleBuildRequest(
            history, snapshot.training_codes, ProductionTrainingWindow(plan, calendar), index,
            contract, progress, d25_target=target,
        ))
        observed = model.assessment
        if index.d25_validation_counts() != (observed.sample_rows, observed.labeled_rows):
            raise _ReplayMismatch("industry_replay_population_mismatch")
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True, immutable=True), sqlite_policy=policy) as connection:
        reader = SampleSequenceReader(connection, layout, cache_bytes=settings.sequence_cache_bytes) if layout else None
        calibration = _score(connection, loaded, plan.calibration_dates, reader, progress)
        validation = _score(connection, loaded, plan.validation_dates, reader, progress)
    _verify(model, calibration, validation)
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
        "validation_samples": observed.sample_rows, "validation_scored": len(validation.codes),
        "validation_scored_settled": observed.scored_rows,
        "baseline_brier": observed.baseline_brier, "calibration_method": model.calibration.method,
        "comparison": IndustryDiagnostics(calibration, validation),
    }


def Main() -> int:
    """Emit a bounded report, including a safe failure category on rejected inputs."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--profile", required=True, choices=("v2", "v5"))
    args = parser.parse_args()
    try:
        runtime = LoadRuntimeSettings(args.config)
        with ReadOnlyTrainingSource(runtime.data_paths.history), TemporaryDirectory(prefix="industry-diagnostic-") as work:
            RequireHistoryRepackIdle(runtime.data_paths.history)
            report = _replay(runtime, args.profile, Path(work) / "samples.sqlite3")
    except (
        ProfilePublicationBusyError, HistoryTrainingInputError, HistoryPartitionRepackError,
        ImportError, OSError, sqlite3.Error, ValueError,
    ) as exc:
        reason = str(exc) if isinstance(exc, _ReplayMismatch) else type(exc).__name__
        print(json.dumps({"status": "failed", "summary": {"profile": args.profile, "reason": reason}}))
        return 1
    print(json.dumps({"status": "passed", "summary": report}, ensure_ascii=False, allow_nan=False))
    return 0
