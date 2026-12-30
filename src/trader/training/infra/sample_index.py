"""SQLite repository for disposable profile-scoped D25 samples."""

from __future__ import annotations

import math
import mmap
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import numpy as np

from trader.infra.sqlite_codec import DecodeDate, EncodeDate, EncodeHash
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    OpenSQLiteConnection,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteResult,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.resources import TrainingSampleSettings
from trader.training.domain.production_diagnostic_dates import (
    ProductionDiagnosticDatePlan,
    TrainingSampleDatePartitions,
)
from trader.training.domain.sample_coverage import SampleCoverage, SampleDateGap, TrainingSplitName
from trader.training.domain.training_dates import TrainingDateSplit
from trader.training.infra.model_bundles.contracts import TrainedHeadContract
from trader.training.infra.sample_schema import D25_CLASS_COLUMN, SampleFeatureHash, TrainingSampleSchema
from trader.training.infra.sample_sequences import SampleSequenceLayout, SampleSequenceReader, SampleSequenceWriter


@dataclass(frozen=True)
class TrainingSample:
    code: str
    trade_date: date
    board: str
    industry: str
    average_amount_20d: float
    features: tuple[float, ...]
    d25_class: int | None


@dataclass(frozen=True)
class TrainingSampleMatrix:
    features: np.ndarray
    labels: np.ndarray


@dataclass(frozen=True)
class TrainingSampleBatch(TrainingSampleMatrix):
    trade_dates: tuple[date, ...]
    codes: tuple[str, ...]
    industries: tuple[str, ...]
    boards: tuple[str, ...]


@dataclass(frozen=True)
class TrainingIndustryCounts:
    industry: str
    training: int
    early_stopping: int
    calibration: int
    validation: int
    calibration_dates: int = 0
    holdout: int = 0


class SQLiteTrainingSampleIndex:
    """Own one temporary SQLite database for a D25 three-class model."""

    def __init__(
        self,
        path: Path,
        feature_names: tuple[str, ...],
        *,
        sample_settings: TrainingSampleSettings,
        prepared_split_hash: str | None = None,
        sequence_layout: SampleSequenceLayout | None = None, sqlite_policy: SQLiteIoPolicy,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self.sample_settings = sample_settings
        self._feature_hash = SampleFeatureHash(feature_names, sequence_layout)
        self._path = path
        self._feature_names = feature_names
        self._feature_count = len(feature_names)
        self._sequence_layout = sequence_layout
        self._column_features = sequence_layout.auxiliary if sequence_layout else len(feature_names)
        self._prepared_split_hash = prepared_split_hash
        self._industry_counts: tuple[TrainingIndustryCounts, ...] | None = None
        self._date_values: dict[int, date] = {}
        self._connection = OpenSQLiteConnection(
            path,
            SQLiteConnectionOptions(
                read_only=prepared_split_hash is not None,
                journal_mode="OFF" if prepared_split_hash is None else None,
                durability="rebuildable" if prepared_split_hash is None else "durable",
                cache_kib=sample_settings.sqlite_cache_bytes // 1024,
                mmap_bytes=sample_settings.sqlite_mmap_bytes,
                temp_mode="FILE",
            ), sqlite_policy=self._sqlite_policy,
        )
        self._transaction = SQLiteTransaction(self._connection, immediate=True)
        self._sequence_writer = (
            SampleSequenceWriter(self._connection, sequence_layout, maximum_codes=sample_settings.sequence_writer_codes)
            if sequence_layout else None
        )
        try:
            self._initialize()
        except BaseException:
            self._connection.close()
            raise

    def _initialize(self) -> None:
        EnsureSQLiteSchema(
            self._connection,
            TrainingSampleSchema(self._feature_names, self._sequence_layout),
            allow_create=self._prepared_split_hash is None,
            initialize=self._initialize_contract,
            validate=self._validate_contract,
        )
        if self._prepared_split_hash is None:
            self._transaction.begin()

    def _initialize_contract(self, connection: SQLiteConnection) -> None:
        connection.run("INSERT INTO sample_contract(singleton,feature_hash,split_hash) VALUES(1,?,NULL)", (self._feature_hash,))

    def _validate_contract(self, connection: SQLiteConnection) -> None:
        row = connection.run("SELECT feature_hash,split_hash FROM sample_contract WHERE singleton=1").require_one()
        if row[0] != self._feature_hash:
            raise ValueError("training_sample_feature_contract_mismatch")
        expected = EncodeHash(self._prepared_split_hash) if self._prepared_split_hash is not None else None
        if row[1] != expected:
            raise ValueError("training_sample_split_contract_mismatch")

    def _feature_columns(self, contract: TrainedHeadContract) -> tuple[str, ...]:
        if not contract.feature_positions or any(
            position < 0 or position >= self._feature_count for position in contract.feature_positions
        ):
            raise ValueError("training_sample_feature_contract_mismatch")
        names = tuple(self._feature_names[position] for position in contract.feature_positions)
        if names != contract.feature_manifest.names:
            raise ValueError("training_sample_feature_contract_mismatch")
        return names

    def close(self) -> None:
        try:
            self._transaction.rollback()
        finally:
            self._connection.close()

    def __enter__(self) -> SQLiteTrainingSampleIndex:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def add_final(self, samples: Iterable[TrainingSample]) -> None:
        if self._prepared_split_hash is not None:
            raise RuntimeError("training samples are sealed")
        self._industry_counts = None
        values = tuple(samples)
        column_width = self._column_features + int(self._sequence_layout is not None)
        placeholders = ", ".join("?" for _ in range(6 + column_width))
        self._connection.run_many(
            f"INSERT INTO samples VALUES ({placeholders})",  # noqa: S608
            (self._encode(sample) for sample in values),
        )
        counts: dict[tuple[date, str], tuple[int, int]] = {}
        for sample in values:
            key = sample.trade_date, sample.industry
            rows, labelled = counts.get(key, (0, 0))
            counts[key] = rows + 1, labelled + (sample.d25_class is not None)
        statistics: list[tuple[int, str, str, int]] = []
        for (day, industry), (rows, labelled) in sorted(counts.items()):
            encoded_day = EncodeDate(day)
            statistics.append((encoded_day, industry, "rows", rows))
            if labelled:
                statistics.append((encoded_day, industry, D25_CLASS_COLUMN, labelled))
        if statistics:
            self._connection.run_many(
                "INSERT INTO sample_statistics VALUES (?, ?, ?, ?) "
                "ON CONFLICT(trade_date,industry,target) DO UPDATE SET "
                "sample_count=sample_count+excluded.sample_count",
                statistics,
            )

    def record_day(self, day: date, candidates: int, missing: tuple[int, ...]) -> None:
        if self._prepared_split_hash is not None:
            raise RuntimeError("training samples are sealed")
        if len(missing) != 4:
            raise ValueError("sample diagnostics require four horizons")
        self._connection.run(
            "INSERT INTO sample_day_diagnostics VALUES (?, ?, ?, ?, ?, ?)", (EncodeDate(day), candidates, *missing)
        )

    def prepare_for_model_fitting(self, split: TrainingDateSplit | ProductionDiagnosticDatePlan) -> None:
        if self._prepared_split_hash is not None:
            raise RuntimeError("training sample split is already prepared")
        self._industry_counts = None
        partitions = TrainingSampleDatePartitions(split)
        split_dates = (
            *((EncodeDate(day), "training") for day in partitions.training),
            *((EncodeDate(day), "early_stopping") for day in partitions.early_stopping),
            *((EncodeDate(day), "calibration") for day in partitions.calibration),
            *((EncodeDate(day), "validation") for day in partitions.validation),
            *((EncodeDate(day), "holdout") for day in partitions.holdout),
        )
        self._connection.run_many("INSERT INTO sample_split_dates VALUES (?, ?)", split_dates)
        if self._sequence_writer is not None:
            self._sequence_writer.finish()
        self._connection.run("CREATE INDEX samples_industry_date ON samples(industry, trade_date, code)")
        self._connection.run("UPDATE sample_contract SET split_hash=? WHERE singleton=1", (EncodeHash(split.content_hash),))
        self._transaction.commit()
        self._prepared_split_hash = split.content_hash

    def require_split(self, split: TrainingDateSplit | ProductionDiagnosticDatePlan) -> None:
        self.require_split_hash(split.content_hash)

    def require_split_hash(self, split_hash: str) -> None:
        if self._prepared_split_hash != split_hash:
            raise RuntimeError("training sample split identity is inconsistent")

    def industry_counts(
        self, contract: TrainedHeadContract,
    ) -> tuple[TrainingIndustryCounts, ...]:
        if contract.strategy is not Strategy.D25:
            raise ValueError("d25_probability_requires_d25_features")
        _require_target_column(contract.target_column)
        if self._industry_counts is None:
            self._industry_counts = self._read_industry_counts()
        return self._industry_counts

    def d25_validation_counts(self) -> tuple[int, int]:
        row = self._connection.run(
            "SELECT COALESCE(SUM(CASE WHEN s.target='rows' THEN s.sample_count END),0), "
            "COALESCE(SUM(CASE WHEN s.target=? THEN s.sample_count END),0) FROM sample_statistics s "
            "JOIN sample_split_dates d ON d.trade_date=s.trade_date WHERE d.split_name='validation' "
            "AND s.target IN ('rows',?)", (D25_CLASS_COLUMN, D25_CLASS_COLUMN),
        ).require_one()
        return int(row[0]), int(row[1])

    @contextmanager
    def d25_market_data(
        self,
        contract: TrainedHeadContract,
        partition: TrainingSplitName,
        dates: tuple[date, ...],
        check: Callable[[], None],
        *,
        industries: frozenset[str] | None = None,
    ) -> Iterator[tuple[TrainingSampleMatrix, tuple[int, ...]]]:
        """Read the event rows in date/code order, spanning industry and fetch boundaries."""
        if partition == "holdout":
            raise ValueError("training_holdout_is_sealed")
        if not dates or tuple(sorted(set(dates))) != dates:
            raise ValueError("d25_probability_market_dates_invalid")
        counts = self.industry_counts(contract)
        eligible = (item for item in counts if industries is None or item.industry in industries)
        if partition == "training":
            rows = sum(item.training for item in eligible)
        elif partition == "early_stopping":
            rows = sum(item.early_stopping for item in eligible)
        elif partition == "calibration":
            rows = sum(item.calibration for item in eligible)
        else:
            rows = sum(item.validation for item in eligible)
        width = len(contract.feature_positions)
        with ExitStack() as resources:
            directory = None
            if rows * (width + 1) * 8 > self.sample_settings.matrix_memory_bytes:
                directory = Path(resources.enter_context(TemporaryDirectory(prefix="sample-fit-", dir=self.workspace)))
            matrix = _empty_matrix(rows, width, partition, directory, resources)
            groups = dict.fromkeys(dates, 0)
            position = 0
            batches = self._iter_batches(contract, partition, industry=None, batch_size=256)
            resources.callback(batches.close)
            for batch in batches:
                check()
                selected = (
                    [i for i, industry in enumerate(batch.industries) if industry in industries]
                    if industries is not None else slice(None)
                )
                labels = batch.labels[selected]
                end = position + len(labels)
                if end > rows:
                    raise ValueError("d25_probability_market_counts_changed")
                matrix.features[position:end] = batch.features[selected]
                matrix.labels[position:end] = labels
                for day, industry in zip(batch.trade_dates, batch.industries, strict=True):
                    if industries is None or industry in industries:
                        if day not in groups:
                            raise ValueError("d25_probability_market_dates_invalid")
                        groups[day] += 1
                position = end
            if position != rows or (partition != "validation" and not all(groups.values())):
                raise ValueError("d25_probability_market_counts_changed")
            yield matrix, tuple(groups.values())

    @contextmanager
    def d25_probability_training_data(
        self, counts: TrainingIndustryCounts, contract: TrainedHeadContract, check: Callable[[], None],
    ) -> Iterator[tuple[TrainingSampleMatrix, frozenset[date]]]:
        """Fill one bounded matrix from exact sealed event counts, without retaining batches."""
        width = len(contract.feature_positions)
        with ExitStack() as resources:
            directory = (
                Path(resources.enter_context(TemporaryDirectory(prefix="sample-fit-", dir=self.workspace)))
                if counts.training * (width + 1) * 8 > self.sample_settings.matrix_memory_bytes else None
            )
            matrix = _empty_matrix(counts.training, width, "training", directory, resources)
            batches = self.iter_batches(counts.industry, contract, "training")
            resources.callback(batches.close)
            position = 0
            observed: set[date] = set()
            for batch in batches:
                check()
                end = position + len(batch.labels)
                if end > counts.training:
                    raise ValueError("d25_probability_training_counts_changed")
                matrix.features[position:end] = batch.features
                matrix.labels[position:end] = batch.labels
                observed.update(batch.trade_dates)
                position = end
            if position != counts.training:
                raise ValueError("d25_probability_training_counts_changed")
            yield matrix, frozenset(observed)

    def iter_batches(
        self,
        industry: str,
        contract: TrainedHeadContract,
        split_name: TrainingSplitName,
        *,
        batch_size: int = 256,
    ) -> Generator[TrainingSampleBatch, None, None]:
        """Stream one industry's ordered partition without allocating its full matrix."""
        yield from self._iter_batches(
            contract, split_name, industry=industry, batch_size=batch_size,
        )

    def iter_validation_batches(
        self, contract: TrainedHeadContract, *, batch_size: int = 256
    ) -> Iterator[TrainingSampleBatch]:
        """Read only the diagnostic confirmation proxy, in complete same-day population order."""
        yield from self._iter_batches(contract, "validation", industry=None, batch_size=batch_size)

    def _iter_batches(
        self,
        contract: TrainedHeadContract,
        split_name: TrainingSplitName,
        *,
        industry: str | None,
        batch_size: int,
    ) -> Generator[TrainingSampleBatch, None, None]:
        if not 1 <= batch_size <= 256:
            raise ValueError("training batch size must be within 1..256")
        if split_name == "holdout":
            raise ValueError("training_holdout_is_sealed")
        if contract.strategy is not Strategy.D25:
            raise ValueError("d25_probability_requires_d25_features")
        target = _require_target_column(contract.target_column)
        self._feature_columns(contract)
        if self._sequence_layout is not None:
            columns = ",".join(f's."{name}"' for name in self._feature_names[:self._column_features]) + ",s.sequence_start"
        else:
            columns = ",".join(f's."{name}"' for name in self._feature_columns(contract))
        selected = "AND s.industry=? " if industry is not None else ""
        rows = self._connection.run(
            f"SELECT s.trade_date,s.code,s.industry,s.board,{columns},s.{target} FROM samples s "
            "JOIN sample_split_dates d ON d.trade_date=s.trade_date "
            f"WHERE d.split_name=? {selected}AND s.{target} IS NOT NULL ORDER BY s.trade_date,s.code",
            (split_name, industry) if industry is not None else (split_name,),
        )
        yield from self._decode_sample_batches(rows, contract, batch_size=batch_size)

    def _decode_sample_batches(
        self, rows: SQLiteResult, contract: TrainedHeadContract, *, batch_size: int,
    ) -> Iterator[TrainingSampleBatch]:
        decoder = (
            SampleSequenceReader(self._connection, self._sequence_layout, cache_bytes=self.sample_settings.sequence_cache_bytes)
            if self._sequence_layout else None
        )
        positions = contract.feature_positions
        feature_selection: slice | tuple[int, ...] = positions
        if (
            decoder is not None
            and positions
            and 0 <= positions[0] <= positions[-1] < self._feature_count
            and positions == tuple(range(positions[0], positions[-1] + 1))
        ):
            feature_selection = slice(positions[0], positions[-1] + 1)
        try:
            while batch := rows.fetch_values(batch_size):
                codes = tuple(str(row[1]) for row in batch)
                if decoder is None:
                    matrix = np.asarray([row[4:] for row in batch], dtype=np.float64)
                    features, labels = matrix[:, :-1], matrix[:, -1]
                else:
                    features = np.empty((len(batch), self._feature_count), dtype=np.float64)
                    features[:, :self._column_features] = [row[4 : 4 + self._column_features] for row in batch]
                    decoder.read(
                        cast(tuple[tuple[str, int], ...], tuple((str(row[1]), row[-2]) for row in batch)),
                        output=features[:, self._column_features:],
                    )
                    features = features[:, feature_selection]
                    labels = np.asarray([row[-1] for row in batch], dtype=np.float64)
                yield TrainingSampleBatch(
                    features,
                    labels,
                    self._decode_dates(cast(tuple[int, ...], tuple(row[0] for row in batch))),
                    codes,
                    tuple(str(row[2]) for row in batch),
                    tuple(str(row[3]) for row in batch),
                )
        finally:
            rows.close()

    def _decode_dates(self, values: tuple[int, ...]) -> tuple[date, ...]:
        missing = set(values).difference(self._date_values)
        self._date_values.update((value, DecodeDate(value)) for value in missing)
        return tuple(self._date_values[value] for value in values)

    def _read_industry_counts(self) -> tuple[TrainingIndustryCounts, ...]:
        # One statistic per day and industry for the return class, independent of unlabelled rows.
        rows = self._connection.run(
            "SELECT industry, "
            "SUM(CASE WHEN split_name='training' THEN sample_count ELSE 0 END), "
            "SUM(CASE WHEN split_name='early_stopping' THEN sample_count ELSE 0 END), "
            "SUM(CASE WHEN split_name='calibration' THEN sample_count ELSE 0 END), "
            "SUM(CASE WHEN split_name='validation' THEN sample_count ELSE 0 END), "
            "SUM(CASE WHEN split_name='calibration' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN split_name='holdout' THEN sample_count ELSE 0 END) "
            "FROM sample_statistics JOIN sample_split_dates USING (trade_date) "
            "WHERE target=? AND sample_count>0 GROUP BY industry ORDER BY industry",
            (D25_CLASS_COLUMN,),
        )
        return tuple(
            TrainingIndustryCounts(
                str(industry), int(training), int(stopping), int(calibration),
                int(validation), int(calibration_dates), int(holdout),
            )
            for industry, training, stopping, calibration, validation, calibration_dates, holdout in rows
        )

    def split_count(self, split_name: TrainingSplitName, contract: TrainedHeadContract) -> int:
        target = _require_target_column(contract.target_column)
        row = self._connection.run(
            "SELECT COALESCE(SUM(samples.sample_count),0) FROM sample_statistics samples JOIN sample_split_dates AS splits "
            "ON splits.trade_date=samples.trade_date WHERE splits.split_name=? AND samples.target=?",
            (split_name, target),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def split_distinct_date_count(self, split_name: TrainingSplitName, contract: TrainedHeadContract) -> int:
        target = _require_target_column(contract.target_column)
        row = self._connection.run(
            "SELECT COUNT(DISTINCT samples.trade_date) FROM sample_statistics samples "
            "JOIN sample_split_dates AS splits "
            "ON splits.trade_date=samples.trade_date WHERE splits.split_name=? AND samples.target=? AND samples.sample_count>0",
            (split_name, target),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def count(self) -> int:
        row = self._connection.run("SELECT COALESCE(SUM(sample_count),0) FROM sample_statistics WHERE target='rows'").fetchone()
        return int(row[0]) if row is not None else 0

    def coverage(self, contract: TrainedHeadContract) -> tuple[SampleCoverage, ...]:
        result: list[SampleCoverage] = []
        for partition in ("training", "early_stopping", "calibration", "validation", "holdout"):
            rows = self._connection.run(
                "SELECT d.trade_date,COALESCE(SUM(CASE WHEN s.target='rows' THEN s.sample_count END),0),"
                "COALESCE(SUM(CASE WHEN s.target=? THEN s.sample_count END),0),"
                "COALESCE(g.candidate_count,0),g.missing_t2,g.missing_t3,g.missing_t4,g.missing_t5 "
                "FROM sample_split_dates d LEFT JOIN sample_statistics s ON s.trade_date=d.trade_date "
                "LEFT JOIN sample_day_diagnostics g ON g.trade_date=d.trade_date "
                "WHERE d.split_name=? GROUP BY d.trade_date ORDER BY d.trade_date",
                (_require_target_column(contract.target_column), partition),
            ).fetchall()
            gaps = tuple(
                SampleDateGap(
                    DecodeDate(row[0]),
                    int(row[1]),
                    int(row[3]),
                    tuple(int(value or 0) for value in row[4:]),
                )
                for row in rows
                if not row[2]
            )
            result.append(
                SampleCoverage(
                    contract.target_column,
                    partition,
                    len(rows),
                    len(rows) - len(gaps),
                    sum(int(row[1]) for row in rows),
                    sum(int(row[2]) for row in rows),
                    gaps,
                )
            )
        return tuple(result)

    @property
    def database_size_bytes(self) -> int:
        return self._path.stat().st_size

    @property
    def workspace(self) -> Path:
        return self._path.parent

    def _encode(self, sample: TrainingSample) -> tuple[object, ...]:
        if len(sample.features) != self._feature_count:
            raise ValueError("training sample feature width is invalid")
        encoded_features: tuple[float | int, ...] = sample.features
        if self._sequence_writer is not None:
            start = self._sequence_writer.append(sample.code, sample.features[self._column_features :])
            encoded_features = (*sample.features[: self._column_features], start)
        return (
            EncodeDate(sample.trade_date),
            sample.code,
            sample.board,
            sample.industry,
            sample.average_amount_20d,
            *encoded_features,
            sample.d25_class,
        )


def _require_target_column(value: str) -> str:
    if value != D25_CLASS_COLUMN:
        raise ValueError("training target column is invalid")
    return value


def _empty_matrix(
    row_count: int, width: int, name: str, directory: Path | None, resources: ExitStack,
) -> TrainingSampleMatrix:
    if directory is None or row_count == 0:
        return TrainingSampleMatrix(np.empty((row_count, width), dtype=np.float64), np.empty(row_count, dtype=np.float64))
    arrays = []
    for suffix, shape in (("features", (row_count, width)), ("labels", (row_count,))):
        size = math.prod(shape) * 8
        with (directory / f"{name}-{suffix}.bin").open("w+b") as handle:
            handle.truncate(size)
            buffer = mmap.mmap(handle.fileno(), size)
        resources.callback(buffer.close)
        arrays.append(np.ndarray(shape, dtype=np.float64, buffer=buffer))
    return TrainingSampleMatrix(arrays[0], arrays[1])


__all__ = [
    "SQLiteTrainingSampleIndex",
    "TrainingIndustryCounts",
    "TrainingSample",
    "TrainingSampleMatrix",
    "TrainingSampleBatch",
]
