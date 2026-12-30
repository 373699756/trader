"""One bounded history scan into disposable, typed learned-rank sample matrices."""

from __future__ import annotations

import math
import mmap
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import date
from itertools import repeat
from pathlib import Path
from typing import Literal, Protocol, cast

import numpy as np

from trader.download.domain.history_revision import HistoryTrainingRow
from trader.infra.sqlite_codec import DecodeDate, EncodeDate
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    OpenSQLiteConnection,
    SQLiteConnection,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.market.v1.features import (
    LEARNED_RANK_FEATURE_IDS,
    LEARNED_RANK_HISTORY_SESSIONS,
    CalculateLearnedRankFeatures,
    LearnedRankDailyPoint,
    LearnedRankWindow,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.application.resources import TrainingSampleSettings
from trader.training.application.training_progress import TrainingProgressPort, TrainingSampleDiagnostics
from trader.training.domain.v1.learned_rank import IsLearnedRankIndustryIdentity, LearnedRankDateSplit
from trader.training.domain.v1.training_plan import LearnedRankPartitionCoverage, LearnedRankSampleCounts
from trader.training.infra.d25.labels import D25ReturnClass, VerifiedD25Close
from trader.training.infra.history.aligned_training_rows import AlignmentReadDates, AlignTrainingRows
from trader.training.infra.history.history_training_input import HistoryTrainingInputSnapshot
from trader.training.infra.sample_progress import TrainingSampleProgressTracker
from trader.training.infra.sample_schema import SampleFeatureHash

LEARNED_RANK_SAMPLE_COLUMNS = (
    "return_1d", "return_3d", "return_5d", "return_20d", "return_60d",
    "return_120d", "return_250d", "volatility_20d", "drawdown_60d", "log_avg_amount_20d",
)
_SAMPLE_SCHEMA = SQLiteSchema(
    (
        "CREATE TABLE sample_contract (singleton INTEGER PRIMARY KEY CHECK(singleton=1),"
        "feature_hash BLOB NOT NULL CHECK(length(feature_hash)=32))",
        "CREATE TABLE samples (trade_date INTEGER NOT NULL,code TEXT NOT NULL,industry TEXT NOT NULL,"
        + ",".join(f"{name} REAL NOT NULL" for name in LEARNED_RANK_SAMPLE_COLUMNS)
        + ",zero_signs INTEGER NOT NULL CHECK(zero_signs BETWEEN 0 AND 1023),"
        "target_d25_class INTEGER CHECK(target_d25_class IN (0,1,2)),"
        "PRIMARY KEY(trade_date,code)) WITHOUT ROWID",
    ),
)


def CheckV1Cancellation(cancel_requested: Callable[[], bool] | None) -> None:
    if cancel_requested is not None and cancel_requested():
        raise InterruptedError("learned_rank_training_cancelled")


class LearnedRankInputPort(Protocol):
    @property
    def snapshot(self) -> HistoryTrainingInputSnapshot: ...

    def training_row_upper_bound(self, allowed_dates: frozenset[date]) -> int: ...

    def iter_training_rows(self, allowed_dates: frozenset[date]) -> Iterator[HistoryTrainingRow]: ...


@dataclass(frozen=True)
class LearnedRankMatrix:
    features: np.ndarray
    targets: np.ndarray
    codes: tuple[str, ...]
    dates: tuple[date, ...]
    industries: tuple[str, ...]
    groups: tuple[int, ...]


@dataclass(frozen=True)
class LearnedRankMatrixRequest:
    dates: tuple[date, ...]

    def __post_init__(self) -> None:
        if not self.dates or self.dates != tuple(sorted(set(self.dates))):
            raise ValueError("learned-rank matrix requires one date partition")


@dataclass
class _MatrixOutput:
    features: np.ndarray
    targets: np.ndarray
    codes: list[str] = field(default_factory=list)
    dates: list[date] = field(default_factory=list)
    industries: list[str] = field(default_factory=list)
    groups: list[int] = field(default_factory=list)


def _empty_output(rows: int, directory: Path, resources: ExitStack) -> _MatrixOutput:
    directory.mkdir(parents=True, exist_ok=True)
    arrays = []
    for name, shape in (("features", (rows, len(LEARNED_RANK_SAMPLE_COLUMNS))), ("targets", (rows,))):
        with (directory / f"{name}.bin").open("w+b") as handle:
            handle.truncate(math.prod(shape) * 8)
            buffer = mmap.mmap(handle.fileno(), math.prod(shape) * 8)
        resources.callback(buffer.close)
        arrays.append(np.ndarray(shape, dtype=np.float64, buffer=buffer))
    return _MatrixOutput(arrays[0], arrays[1])


@dataclass
class LearnedRankCandidate:
    code: str
    industry: str
    features: tuple[float, ...]
    signal_d25_close: float | None = None
    future_d25_closes: list[float | None] = field(default_factory=lambda: [None] * 4)


@dataclass
class LearnedRankPendingDay:
    trade_date: date
    position: int
    candidates: dict[str, LearnedRankCandidate] = field(default_factory=dict)


@dataclass
class _RollingCode:
    points: deque[LearnedRankDailyPoint] | LearnedRankWindow
    last_position: int = -1

    def features(self) -> tuple[float, ...] | None:
        if isinstance(self.points, LearnedRankWindow):
            return self.points.features()
        return CalculateLearnedRankFeatures(tuple(self.points))


class LearnedRankSampleIndex:
    """Own a disposable sample database; no production/history writes occur here."""

    def __init__(self, path: Path, *, sample_settings: TrainingSampleSettings, read_only: bool = False, sqlite_policy: SQLiteIoPolicy) -> None:
        self._sqlite_policy = sqlite_policy
        self.sample_settings = sample_settings
        self._connection = OpenSQLiteConnection(
            path,
            SQLiteConnectionOptions(
                read_only=read_only,
                journal_mode=None if read_only else "OFF",
                durability="durable" if read_only else "rebuildable",
                cache_kib=sample_settings.v1_sqlite_cache_bytes // 1024,
            ), sqlite_policy=self._sqlite_policy,
        )
        try:
            EnsureSQLiteSchema(
                self._connection,
                _SAMPLE_SCHEMA,
                allow_create=not read_only,
                initialize=self._initialize_contract,
                validate=self._validate_contract,
            )
        except BaseException:
            self._connection.close()
            raise

    @staticmethod
    def _initialize_contract(connection: SQLiteConnection) -> None:
        connection.run("INSERT INTO sample_contract VALUES(1,?)", (SampleFeatureHash(LEARNED_RANK_FEATURE_IDS, None),))

    @staticmethod
    def _validate_contract(connection: SQLiteConnection) -> None:
        row = connection.run("SELECT feature_hash FROM sample_contract WHERE singleton=1").require_one()
        if row[0] != SampleFeatureHash(LEARNED_RANK_FEATURE_IDS, None):
            raise ValueError("learned_rank_sample_feature_contract_mismatch")

    def close(self) -> None:
        self._connection.close()

    def d25_validation_counts(self, dates: tuple[date, ...]) -> tuple[int, int]:
        placeholders = ",".join("?" for _ in dates)
        row = self._connection.run(
            f"SELECT COUNT(*), COUNT(target_d25_class) FROM samples WHERE trade_date IN ({placeholders})",
            tuple(EncodeDate(day) for day in dates),
        ).require_one()
        return int(row[0]), int(row[1])

    def add_day(
        self, pending: LearnedRankPendingDay, *, d25_target: PredictionTarget,
    ) -> tuple[int, int]:
        missing_d25 = 0
        rows: list[tuple[object, ...]] = []
        trade_date = EncodeDate(pending.trade_date)
        with SQLiteTransaction(self._connection):
            for item in pending.candidates.values():
                if len(item.features) != len(LEARNED_RANK_SAMPLE_COLUMNS) or not all(map(math.isfinite, item.features)):
                    raise ValueError("learned_rank_sample_features_invalid")
                flags = sum(
                    1 << position for position, value in enumerate(item.features)
                    if value == 0.0 and math.copysign(1.0, value) < 0
                )
                label = D25ReturnClass(d25_target, item.signal_d25_close, item.future_d25_closes)
                missing_d25 += label is None
                rows.append((trade_date, item.code, item.industry, *item.features, flags, label))
            self._connection.run_many(
                "INSERT INTO samples VALUES (" + ",".join("?" for _ in range(15)) + ")", rows
            )
        return len(rows), missing_d25

    def coverage(self, splits: tuple[LearnedRankDateSplit, ...]) -> tuple[LearnedRankPartitionCoverage, ...]:
        counts = {
            DecodeDate(day): int(total)
            for day, total in self._connection.run(
                "SELECT trade_date, COUNT(target_d25_class) FROM samples GROUP BY trade_date"
            )
        }
        result: list[LearnedRankPartitionCoverage] = []
        for split in splits:
            partitions: tuple[tuple[Literal["fitting", "calibration", "validation"], tuple[date, ...]], ...] = (
                ("fitting", split.fitting), ("calibration", split.calibration), ("validation", split.validation),
            )
            for name, days in partitions:
                rows = tuple(counts.get(day, 0) for day in days)
                result.append(
                    LearnedRankPartitionCoverage(
                        Strategy.D25, name, len(days), sum(value > 0 for value in rows), sum(rows),
                        tuple(day for day, count in zip(days, rows, strict=True) if not count),
                    )
                )
        return tuple(result)

    def read_matrices(
        self,
        requests: tuple[LearnedRankMatrixRequest, ...],
        directory: Path,
        resources: ExitStack,
        *,
        cancel_requested: Callable[[], bool] | None = None,
    ) -> tuple[LearnedRankMatrix, ...]:
        """Decode one ordered SQLite stream into independent partition matrices."""
        if not requests or len(requests) > 2:
            raise ValueError("learned_rank_matrix_requests_invalid")
        dates_by_request = tuple(frozenset(request.dates) for request in requests)
        date_values = {EncodeDate(day): day for request in requests for day in request.dates}
        start, end = min(date_values), max(date_values)
        counts = tuple(
            (DecodeDate(row[0]), int(row[1])) for row in self._connection.run(
                "SELECT trade_date,COUNT(target_d25_class) FROM samples "
                "WHERE trade_date BETWEEN ? AND ? GROUP BY trade_date", (start, end),
            )
        )
        outputs = []
        for number, request in enumerate(requests):
            if any(request.dates[0] <= row[0] <= request.dates[-1]
                   and row[0] not in dates_by_request[number] and row[1] > 0 for row in counts):
                raise ValueError("learned-rank sample crossed a date partition")
            rows = sum(row[1] for row in counts if row[0] in dates_by_request[number])
            if rows == 0:
                raise ValueError("learned_rank_sample_partition_empty")
            outputs.append(_empty_output(rows, directory / str(number), resources))
        code_values: dict[str, str] = {}
        industry_values: dict[str, str] = {}
        width = len(LEARNED_RANK_SAMPLE_COLUMNS)
        with closing(self._connection.run(
            f"SELECT trade_date,code,industry,{','.join(LEARNED_RANK_SAMPLE_COLUMNS)},"
            "zero_signs,target_d25_class FROM samples WHERE trade_date BETWEEN ? AND ? "
            "ORDER BY trade_date,code", (start, end),
        )) as cursor:
            while batch := cursor.fetch_values(self.sample_settings.v1_batch_rows):
                CheckV1Cancellation(cancel_requested)
                columns = tuple(zip(*batch, strict=True))
                values = np.asarray(columns[3:], dtype=np.float64).T
                flags = values[:, width].astype(np.int64)
                if (
                    not np.isfinite(values[:, :width + 1]).all()
                    or np.isinf(values[:, width + 1:]).any()
                    or np.any((flags < 0) | (flags > 1023) | (flags != values[:, width]))
                ):
                    raise ValueError("learned_rank_sample_features_invalid")
                for position in range(width):
                    negative = (flags & (1 << position)) != 0
                    if np.any(values[negative, position] != 0.0):
                        raise ValueError("learned_rank_sample_zero_signs_invalid")
                    values[negative, position] = -0.0
                day_numbers = np.asarray(columns[0], dtype=np.int64)
                batch_codes = cast(tuple[str, ...], columns[1])
                batch_industries = cast(tuple[str, ...], columns[2])
                codes = np.asarray(tuple(map(code_values.setdefault, batch_codes, batch_codes)), dtype=object)
                industries = np.asarray(tuple(map(industry_values.setdefault, batch_industries, batch_industries)), dtype=object)
                for request, output in zip(requests, outputs, strict=True):
                    target = width + 1
                    selected = np.flatnonzero(
                        (day_numbers >= EncodeDate(request.dates[0]))
                        & (day_numbers <= EncodeDate(request.dates[-1]))
                        & ~np.isnan(values[:, target])
                    )
                    if not len(selected):
                        continue
                    first = len(output.codes)
                    last = first + len(selected)
                    output.features[first:last] = values[selected, :width]
                    output.targets[first:last] = values[selected, target]
                    output.codes.extend(codes[selected].tolist())
                    output.industries.extend(industries[selected].tolist())
                    days, group_counts = np.unique(day_numbers[selected], return_counts=True)
                    for day_number, group_count in zip(days, group_counts, strict=True):
                        day = date_values[int(day_number)]
                        count = int(group_count)
                        if not output.dates or output.dates[-1] != day:
                            output.groups.append(0)
                        output.groups[-1] += count
                        output.dates.extend(repeat(day, count))
        if any(len(output.codes) != len(output.targets) for output in outputs):
            raise RuntimeError("learned_rank_sample_count_changed")
        return tuple(
            LearnedRankMatrix(
                output.features, output.targets, tuple(output.codes), tuple(output.dates),
                tuple(output.industries), tuple(output.groups),
            ) for output in outputs
        )


@dataclass(frozen=True)
class LearnedRankSampleStream:
    progress: TrainingProgressPort | None = None
    cancel_requested: Callable[[], bool] | None = None
    aligned_rows: Iterator[HistoryTrainingRow] | None = None
    aligned_dates: frozenset[date] | None = None

    def __post_init__(self) -> None:
        if (self.aligned_rows is None) != (self.aligned_dates is None):
            raise ValueError("training_sample_aligned_dates_required")


_STANDALONE_STREAM = LearnedRankSampleStream()


def BuildLearnedRankSamples(
    source: LearnedRankInputPort,
    splits: tuple[LearnedRankDateSplit, ...],
    index: LearnedRankSampleIndex,
    *,
    history_sessions: int,
    stream: LearnedRankSampleStream = _STANDALONE_STREAM,
    d25_target: PredictionTarget,
) -> LearnedRankSampleCounts:
    progress, cancel_requested, aligned_rows = stream.progress, stream.cancel_requested, stream.aligned_rows
    calendar = source.snapshot.calendar.open_dates
    positions = {day: position for position, day in enumerate(calendar)}
    selected = frozenset(day for split in splits for day in split.sample_dates)
    if d25_target.strategy is not Strategy.D25:
        raise ValueError("d25_prediction_target_required")
    if history_sessions < 1:
        raise ValueError("learned-rank history sessions must be positive")
    first_position = min(positions[day] for day in selected) - history_sessions
    required = frozenset(day for day in calendar[first_position:] if day <= source.snapshot.source_cutoff)
    readable = AlignmentReadDates(calendar, required)
    if stream.aligned_dates is not None:
        if not required <= stream.aligned_dates <= readable:
            raise ValueError("learned_rank_aligned_window_invalid")
        readable = stream.aligned_dates
    tracker = TrainingSampleProgressTracker(readable, min(selected), progress, interval_rows=512)
    rolling: dict[str, _RollingCode] = {}
    reuse_window = index.sample_settings.reuse_window_state and history_sessions == LEARNED_RANK_HISTORY_SESSIONS
    pending: deque[LearnedRankPendingDay] = deque()
    label_days: tuple[tuple[int, dict[str, LearnedRankCandidate]], ...] = ()
    current: date | None = None
    position = -1
    signal_day = False
    source_rows = converted = missing_prices = missing_industry = short_window = missing_d25 = 0
    suspended_sessions = estimated_sessions = 0

    def report(*, completed: bool = False, started: bool = False) -> None:
        tracker.publish(
            converted,
            TrainingSampleDiagnostics(missing_industry, missing_prices, short_window, 0, 0,
                                      suspended_sessions, estimated_sessions, missing_d25=missing_d25),
            state="completed" if completed else "started" if started else "running",
            pending_samples=sum(len(day.candidates) for day in pending),
        )

    report(started=True)
    last_code = ""
    rows = (
        aligned_rows
        if aligned_rows is not None
        else AlignTrainingRows(
            source.iter_training_rows(readable), tuple(sorted(readable)), source.snapshot.listing_intervals
        )
    )
    for row in rows:
        emit = tracker.observe(row.trade_date)
        source_rows += 1
        if source_rows % 512 == 0:
            CheckV1Cancellation(cancel_requested)
        if current is not None and (
            row.trade_date < current or (row.trade_date == current and row.code <= last_code)
        ):
            raise ValueError("learned-rank history must be unique and ordered by date/code")
        last_code = row.code
        if row.trade_date != current:
            position = positions[row.trade_date]
            while pending and position - pending[0].position > 5:
                added, absent_d25 = index.add_day(
                    pending.popleft(), d25_target=d25_target,
                )
                converted += added
                missing_d25 += absent_d25
            current = row.trade_date
            label_days = tuple(
                (position - day.position - 2, day.candidates) for day in pending
                if 2 <= position - day.position <= 5
            )
            signal_day = row.trade_date in selected
            if signal_day:
                pending.append(LearnedRankPendingDay(row.trade_date, position))
        state = rolling.get(row.code)
        if state is None:
            state = _RollingCode(LearnedRankWindow() if reuse_window else deque(maxlen=history_sessions))
            rolling[row.code] = state
        elif state.last_position != position - 1:
            state.points.clear()
        point = _complete_point(row)
        if point is not None:
            suspended_sessions += row.cell_status == "supplier_marked_suspended"
            estimated_sessions += row.cell_status in {"unknown_missing", "tencent_inferred_suspended"}
        if point is None:
            missing_prices += 1
            state.points.clear()
            state.last_position = position
            if emit:
                report()
            continue
        close = VerifiedD25Close(row) if signal_day or label_days else None
        for offset, candidates in label_days:
            if (candidate := candidates.get(row.code)) is not None:
                candidate.future_d25_closes[offset] = close
        if signal_day and row.cell_status in {None, "complete"} and point.amount > 0.0:
            if row.industry is None:
                missing_industry += 1
            elif not IsLearnedRankIndustryIdentity(row.industry):
                raise ValueError("learned_rank_industry_classification_invalid")
            elif (features := state.features()) is None:
                short_window += 1
            else:
                pending[-1].candidates[row.code] = LearnedRankCandidate(
                    row.code, row.industry, features,
                    signal_d25_close=close,
                )
        state.points.append(point)
        state.last_position = position
        if emit:
            report()
    while pending:
        added, absent_d25 = index.add_day(pending.popleft(), d25_target=d25_target)
        converted += added
        missing_d25 += absent_d25
    CheckV1Cancellation(cancel_requested)
    report(completed=True)
    return LearnedRankSampleCounts(
        source_rows,
        converted,
        missing_prices,
        missing_industry,
        short_window,
        missing_d25,
        suspended_sessions,
        estimated_sessions,
    )


def _complete_point(row: HistoryTrainingRow) -> LearnedRankDailyPoint | None:
    point = row.point
    if (
        point is None
        or point.qfq_close_price is None
        or point.qfq_amount is None
        or point.qfq_close_price <= 0.0
        or point.qfq_amount < 0.0
    ):
        return None
    return LearnedRankDailyPoint(row.trade_date, point.qfq_close_price, point.qfq_amount)


__all__ = [
    "LEARNED_RANK_SAMPLE_COLUMNS",
    "BuildLearnedRankSamples",
    "LearnedRankMatrix",
    "LearnedRankMatrixRequest",
    "LearnedRankInputPort",
    "LearnedRankSampleIndex",
    "LearnedRankSampleStream",
    "LearnedRankCandidate",
    "LearnedRankPendingDay",
]
