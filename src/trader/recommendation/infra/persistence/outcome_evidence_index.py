"""Recommendation-owned outcome settlement and immutable market benchmarks."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from trader.infra.serialization.fields import IsNonEmptyText, IsTextSequence
from trader.infra.sqlite_codec import DecodeDate, DecodeTime, EncodeDate, EncodeTime
from trader.infra.sqlite_connection import (
    EnsureSQLiteSchema,
    SQLiteConnectionOptions,
    SQLiteSchema,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    OutcomeTierSummary,
    RequireOutcomeTarget,
    TargetOutcomeAudit,
    TargetOutcomeView,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordPort
from trader.recommendation.application.ports.outcomes import (
    OutcomeCalendarConflictError,
    OutcomeEvidenceConflictError,
    OutcomeScanConflictError,
)
from trader.recommendation.application.ports.runtime import SettlementUnavailableError
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.outcomes.models import (
    BenchmarkReturn,
    D25CloseEvidence,
    D25RecommendationOutcome,
    OutcomeHorizons,
    OutcomeTarget,
    RecommendationOutcome,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.infra.persistence.freeze_records import LoadSettlementRecord


@dataclass(frozen=True)
class OutcomeEvidenceStatus:
    initialized: bool
    benchmark_returns: int
    recommendation_outcomes: int
    complete_outcomes: int
    latest_benchmark_date: str | None
    error_code: str


@dataclass(frozen=True, slots=True)
class _SettlementCursor:
    after: date | None = None
    pass_conflict: bool = False
    previous_pass_conflict: bool = False


class SQLiteOutcomeEvidenceIndex:
    def __init__(
        self,
        runtime_root: Path,
        freezes: FreezeRecordPort, *, sqlite_policy: SQLiteIoPolicy, tomorrow_database: Path | None = None,
        tomorrow_settlement_records: Callable[[date], tuple[CommittedFreezeRecord, ...]] | None = None,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self._database = runtime_root / "outcomes.sqlite3"
        self._tomorrow_database = tomorrow_database if tomorrow_database is not None else self._database
        self._freezes = freezes
        self._tomorrow_settlement_records = tomorrow_settlement_records or self._profile_tomorrow_records
        self._lock = threading.RLock()
        self._summary_lock = threading.Lock()
        self._sample_windows: dict[Strategy, _SummarySamples] = {}
        self._initialized = False
        self._tomorrow_initialized = False
        self._tomorrow_cursor = _SettlementCursor()
        self._d25_cursor = _SettlementCursor()

    @classmethod
    def inspect_status(cls, runtime_root: Path, *, sqlite_policy: SQLiteIoPolicy) -> OutcomeEvidenceStatus:
        database = runtime_root / "outcomes.sqlite3"
        if not database.is_file():
            return OutcomeEvidenceStatus(False, 0, 0, 0, None, "")
        try:
            with SQLiteSession(database, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
                EnsureSQLiteSchema(connection, _SCHEMA)
                benchmark = connection.run("SELECT COUNT(*), MAX(trade_date) FROM benchmark_returns").require_one()
                outcomes = connection.run(
                    "SELECT COUNT(*), COALESCE(SUM(status = 'complete'), 0) FROM recommendation_outcomes"
                ).require_one()
        except sqlite3.Error as exc:
            return OutcomeEvidenceStatus(True, 0, 0, 0, None, type(exc).__name__)
        return OutcomeEvidenceStatus(
            True,
            int(benchmark[0]),
            int(outcomes[0]),
            int(outcomes[1]),
            DecodeDate(benchmark[1]).isoformat() if benchmark[1] is not None else None,
            "",
        )

    def summaries(self, strategy: Strategy, *, limit: int = 31) -> tuple[OutcomeTierSummary, ...]:
        """Read a bounded, tier-separated forward outcome summary without writing state."""

        if limit < 1:
            raise ValueError("summary limit must be positive")
        with self._summary_lock:
            hashes = self._freezes.recent_history_hashes(strategy, limit=limit)
            samples = self._sample_windows.get(strategy)
            if samples is None or samples.hashes != hashes:
                samples = _summary_samples(self._freezes, strategy, hashes)
                self._sample_windows[strategy] = samples
        identities, sample_counts = samples.identities, samples.counts
        if strategy is Strategy.TOMORROW and self._tomorrow_database != self._database:
            completed = {
                **_summary_returns(
                    self._database, strategy, {key: value for key, value in identities.items() if value.target is None},
                    sqlite_policy=self._sqlite_policy,
                ),
                **_summary_returns(
                    self._tomorrow_database, strategy, {key: value for key, value in identities.items() if value.target is not None},
                    sqlite_policy=self._sqlite_policy,
                ),
            }
        else:
            completed = _summary_returns(self._database, strategy, identities, sqlite_policy=self._sqlite_policy)
        summaries: list[OutcomeTierSummary] = []
        for target, freeze_dates in samples.windows:
            for tier in _TOMORROW_TIERS if target is not None else _SUMMARY_TIERS:
                for horizon in _summary_horizons(strategy, target):
                    key = (tier, horizon, target)
                    values = completed.get(key, [])
                    sample_count = sample_counts.get(key, 0)
                    if target is not None:
                        settled = tuple(value for value in values if isinstance(value, _SettledTarget))
                        by_date: dict[date, list[_SettledTarget]] = {}
                        for value in settled:
                            by_date.setdefault(value.freeze_date, []).append(value)
                        daily = tuple(
                            _target_summary(
                                tier, horizon, target, (day,), samples.daily_counts.get((day, tier), 0), by_date.get(day, ()),
                            )
                            for day in freeze_dates
                        )
                        summaries.append(_target_summary(tier, horizon, target, freeze_dates, sample_count, settled, daily))
                        continue
                    returns = tuple(value for value in values if isinstance(value, float))
                    summaries.append(
                        OutcomeTierSummary(
                            tier, horizon, sample_count, len(returns), sum(value > 0 for value in returns),
                            sum(returns) / len(returns) if returns else None,
                            freeze_dates=freeze_dates,
                        )
                    )
        return tuple(summaries)

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            self._database.parent.mkdir(parents=True, exist_ok=True)
            with SQLiteSession(
                self._database, SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=self._sqlite_policy
            ) as connection:
                EnsureSQLiteSchema(connection, _SCHEMA, allow_create=True)
            self._initialized = True

    def target_outcomes(
        self, record: HistoricalFreezeRecord | CommittedFreezeRecord,
    ) -> tuple[TargetOutcomeView, ...]:
        return self._target_outcomes(record, evaluation_at=None).outcomes

    def audit_target_outcomes(self, record: HistoricalFreezeRecord, *, evaluation_at: datetime) -> TargetOutcomeAudit:
        """An as-of audit isolates individual date conflicts without exposing their returns."""
        return self._target_outcomes(record, evaluation_at=evaluation_at)

    def _target_outcomes(
        self, record: HistoricalFreezeRecord | CommittedFreezeRecord, *, evaluation_at: datetime | None,
    ) -> TargetOutcomeAudit:
        """Bind every settlement to the selected seats and raw prices of the same freeze."""
        strategy = record.strategy
        target = dict(record.freeze.input_versions).get("prediction_target")
        RequireOutcomeTarget(strategy, target)
        anchors = _frozen_prices(record)
        database = self._tomorrow_database if strategy is Strategy.TOMORROW else self._database
        results = []
        calendar_conflicts: set[str] = set()
        for row in _outcome_rows(database, (record.version,), sqlite_policy=self._sqlite_policy, evaluation_at=evaluation_at):
            if row["code"] not in anchors:
                raise OutcomeEvidenceConflictError("settlement is not for a frozen seat")
            try:
                value = _verified_value(row, strategy, target, anchors[row["code"]], _prediction_dates(record))
            except OutcomeCalendarConflictError:
                if evaluation_at is None:
                    raise
                calendar_conflicts.add(row["code"])
                continue
            if not isinstance(value, TargetOutcomeView):
                raise OutcomeEvidenceConflictError("prediction outcome is invalid")
            results.append(value)
        return TargetOutcomeAudit(tuple(results), frozenset(calendar_conflicts))

    def pending_outcome_targets(self, *, limit: int) -> Sequence[OutcomeTarget]:
        if limit < 1:
            raise ValueError("outcome target limit must be positive")
        self.initialize()
        targets: list[OutcomeTarget] = []
        conflict: OutcomeEvidenceConflictError | None = None
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            for trade_date in reversed(self._freezes.list_dates(strategy, limit=31)):
                record = LoadSettlementRecord(self._freezes, strategy, trade_date)
                if record is None:
                    continue
                if ParsePredictionTargetIdentity(dict(record.freeze.input_versions).get("prediction_target")) is not None:
                    continue
                try:
                    settled = self._settled_horizons(record, None, self._database)
                except OutcomeEvidenceConflictError as exc:
                    conflict = exc
                    continue
                for item in sorted(record.freeze.items, key=lambda value: value.code):
                    if not item.selected or item.quote is None:
                        continue
                    pending_horizons = tuple(h for h in OutcomeHorizons(strategy) if (item.code, h) not in settled)
                    if not pending_horizons:
                        continue
                    targets.append(
                        OutcomeTarget(
                            record.version,
                            strategy,
                            trade_date.isoformat(),
                            item.code,
                            item.quote.price,
                            item.downside.atr20_pct
                            if item.downside is not None and item.downside.atr20_pct is not None
                            else None,
                            pending_horizons,
                            entry_at=item.quote.source_time,
                        )
                    )
                    if len(targets) >= limit:
                        if conflict is not None:
                            raise OutcomeScanConflictError(tuple(targets)) from conflict
                        return tuple(targets)
        if conflict is not None:
            raise OutcomeScanConflictError(tuple(targets)) from conflict
        return tuple(targets)

    def pending_tomorrow_targets(self, *, limit: int) -> Sequence[OutcomeTarget]:
        return self._pending_prediction_targets(Strategy.TOMORROW, limit=limit)

    def pending_d25_targets(self, *, limit: int) -> Sequence[OutcomeTarget]:
        return self._pending_prediction_targets(Strategy.D25, limit=limit)

    def settlement_scan_at_start(self, strategy: Strategy) -> bool:
        """A page with no pending targets can still have older or newer pages left to check."""
        with self._lock:
            cursor = self._tomorrow_cursor if strategy is Strategy.TOMORROW else self._d25_cursor
            return cursor.after is None

    def _pending_prediction_targets(self, strategy: Strategy, *, limit: int) -> Sequence[OutcomeTarget]:
        if limit < 1:
            raise ValueError("outcome target limit must be positive")
        targets: list[OutcomeTarget] = []
        conflict: OutcomeEvidenceConflictError | None = None
        calendar_conflicts: list[OutcomeCalendarConflictError] = []
        with self._lock:
            tomorrow = strategy is Strategy.TOMORROW
            cursor = self._tomorrow_cursor if tomorrow else self._d25_cursor
            after = cursor.after
            days = self._freezes.list_settlement_dates(strategy, after=after, limit=64)
            for trade_date in days:
                records = self._tomorrow_settlement_records(trade_date) if tomorrow else self._profile_records(strategy, trade_date)
                day_targets: list[OutcomeTarget] = []
                try:
                    for record in records:
                        day_targets.extend(self._unsettled_prediction_targets(record, calendar_conflicts))
                except OutcomeEvidenceConflictError as exc:
                    conflict = exc
                else:
                    targets.extend(day_targets)
                after = trade_date
                if len(targets) >= limit:
                    break
            else:
                if len(days) < 64:
                    after = None
            if calendar_conflicts and conflict is None:
                conflict = calendar_conflicts[0]
            # A clean page does not resolve a conflict until a full clean pass.
            pass_conflict = cursor.pass_conflict or conflict is not None
            cursor = (
                _SettlementCursor(previous_pass_conflict=pass_conflict)
                if after is None else _SettlementCursor(after, pass_conflict, cursor.previous_pass_conflict)
            )
            if tomorrow:
                self._tomorrow_cursor = cursor
            else:
                self._d25_cursor = cursor
        batch = tuple(targets[:limit])
        if cursor.pass_conflict or cursor.previous_pass_conflict:
            raise OutcomeScanConflictError(batch) from conflict
        return batch

    def _profile_tomorrow_records(self, trade_date: date) -> tuple[CommittedFreezeRecord, ...]:
        return self._profile_records(Strategy.TOMORROW, trade_date)

    def _profile_records(self, strategy: Strategy, trade_date: date) -> tuple[CommittedFreezeRecord, ...]:
        record = LoadSettlementRecord(self._freezes, strategy, trade_date)
        return () if record is None else (record,)

    def _unsettled_prediction_targets(
        self, record: CommittedFreezeRecord, calendar_conflicts: list[OutcomeCalendarConflictError],
    ) -> tuple[OutcomeTarget, ...]:
        strategy = record.strategy
        identity = dict(record.freeze.input_versions).get("prediction_target")
        if identity is None or ParsePredictionTargetIdentity(identity) is None:
            return ()
        database = self._tomorrow_database if strategy is Strategy.TOMORROW else self._database
        horizons = _summary_horizons(strategy, identity)
        settled = self._settled_horizons(record, identity, database, calendar_conflicts=calendar_conflicts)
        targets = []
        for item in record.freeze.items:
            if (
                item.selected and item.quote is not None
                and (item.code, horizons[0]) not in settled
            ):
                targets.append(OutcomeTarget(
                    record.version, strategy, record.trade_date.isoformat(), item.code,
                    item.quote.price, None, horizons, entry_at=item.quote.source_time, prediction_target=identity,
                    prediction_dates=_prediction_dates(record),
                ))
        return tuple(targets)

    def record_benchmark_return(self, benchmark: BenchmarkReturn, *, observed_at: datetime) -> None:
        payload = _benchmark_bytes(benchmark)
        self.initialize()
        with (
            self._lock,
            SQLiteSession(self._database, _CONNECTION_OPTIONS, sqlite_policy=self._sqlite_policy) as connection,
            SQLiteTransaction(connection, immediate=True),
        ):
            existing = connection.run(
                "SELECT record_hash, record_bytes FROM benchmark_returns WHERE trade_date = ?",
                (EncodeDate(date.fromisoformat(benchmark.trade_date)),),
            ).fetchone()
            _raise_on_conflict(existing, payload, "benchmark return")
            if existing is None:
                connection.run(
                    "INSERT INTO benchmark_returns(trade_date, return_pct, observed_at, record_hash, record_bytes) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        EncodeDate(date.fromisoformat(benchmark.trade_date)),
                        benchmark.return_pct,
                        EncodeTime(observed_at),
                        _sha256(payload),
                        payload,
                    ),
                )

    def benchmark_return(self, trade_date: str) -> BenchmarkReturn | None:
        if not self._database.is_file():
            return None
        with self._lock, SQLiteSession(self._database, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, _SCHEMA)
            row = connection.run(
                "SELECT trade_date, return_pct, record_hash, record_bytes FROM benchmark_returns WHERE trade_date=?",
                (EncodeDate(date.fromisoformat(trade_date)),),
            ).fetchone()
        if row is None:
            return None
        return _read_benchmark(row)

    def benchmark_returns_after(self, recommend_date: str, *, limit: int) -> Sequence[BenchmarkReturn]:
        if limit < 1:
            raise ValueError("benchmark return limit must be positive")
        if not self._database.is_file():
            return ()
        with self._lock, SQLiteSession(self._database, SQLiteConnectionOptions(read_only=True), sqlite_policy=self._sqlite_policy) as connection:
            EnsureSQLiteSchema(connection, _SCHEMA)
            rows = connection.run(
                """
                SELECT trade_date, return_pct, record_hash, record_bytes
                FROM benchmark_returns
                WHERE trade_date > ?
                ORDER BY trade_date
                LIMIT ?
                """,
                (EncodeDate(date.fromisoformat(recommend_date)), limit),
            ).fetchall()
        return tuple(_read_benchmark(row) for row in rows)

    def save_recommendation_outcomes(self, outcomes: Sequence[RecommendationOutcome]) -> None:
        if any(outcome.is_retryable for outcome in outcomes):
            raise ValueError("retryable recommendation outcomes cannot be persisted")
        self._save_outcomes(outcomes)

    def save_tomorrow_outcomes(self, outcomes: Sequence[TomorrowRecommendationOutcome]) -> None:
        self._save_outcomes(outcomes, database=self._tomorrow_database)

    def save_d25_outcomes(self, outcomes: Sequence[D25RecommendationOutcome]) -> None:
        self._save_outcomes(outcomes)

    def _save_outcomes(
        self, outcomes: Sequence[RecommendationOutcome | TomorrowRecommendationOutcome | D25RecommendationOutcome],
        *, database: Path | None = None,
    ) -> None:
        target_database = self._database if database is None else database
        conflict: OutcomeCalendarConflictError | None = None
        if target_database == self._database:
            self.initialize()
        else:
            with self._lock:
                if not self._tomorrow_initialized:
                    target_database.parent.mkdir(parents=True, exist_ok=True)
                    with SQLiteSession(
                        target_database, SQLiteConnectionOptions(journal_mode="WAL"), sqlite_policy=self._sqlite_policy
                    ) as connection:
                        EnsureSQLiteSchema(connection, _TOMORROW_SCHEMA, allow_create=True, exact=True)
                    self._tomorrow_initialized = True
        with (
            self._lock,
            SQLiteSession(target_database, _CONNECTION_OPTIONS, sqlite_policy=self._sqlite_policy) as connection,
            SQLiteTransaction(connection, immediate=True),
        ):
            for outcome in outcomes:
                maturity = None
                if isinstance(outcome, TomorrowRecommendationOutcome):
                    target = outcome.target
                    maturity = outcome.evidence.next_date
                    payload = _tomorrow_outcome_bytes(outcome)
                    key = (target.snapshot_id, target.strategy.value, target.stock_code, 1)
                    recommend_date, status = target.recommend_date, "complete"
                elif isinstance(outcome, D25RecommendationOutcome):
                    target = outcome.target
                    maturity = outcome.evidence.dates[-1]
                    payload = _d25_outcome_bytes(outcome)
                    key = (target.snapshot_id, target.strategy.value, target.stock_code, 5)
                    recommend_date, status = target.recommend_date, "complete"
                else:
                    payload = _outcome_bytes(outcome)
                    key = (outcome.snapshot_id, outcome.strategy.value, outcome.stock_code, outcome.horizon)
                    recommend_date, status = outcome.recommend_date, outcome.status
                existing = connection.run(
                    "SELECT record_hash, record_bytes, settled_at FROM recommendation_outcomes "
                    "WHERE snapshot_id = ? AND strategy = ? AND code = ? AND horizon = ?",
                    key,
                ).fetchone()
                _raise_on_conflict(existing, payload, "recommendation outcome")
                settled_at = EncodeTime(outcome.settled_at)
                if maturity is not None:
                    try:
                        _require_close(outcome.settled_at, maturity)
                        # The immutable payload deliberately excludes the time of a later retry.
                        if existing is not None:
                            _require_close(_settlement_time(existing), maturity)
                    except OutcomeCalendarConflictError as exc:
                        conflict = exc
                        continue
                if existing is None:
                    connection.run(
                        """
                        INSERT INTO recommendation_outcomes(
                            snapshot_id, strategy, freeze_date, code, horizon,
                            status, settled_at, record_hash, record_bytes
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            *key[:2],
                            EncodeDate(date.fromisoformat(recommend_date)),
                            key[2],
                            key[3],
                            status,
                            settled_at,
                            _sha256(payload),
                            payload,
                        ),
                    )

        if conflict is not None:
            raise conflict

    def _settled_horizons(
        self, record: CommittedFreezeRecord, target: str | None, database: Path,
        *, calendar_conflicts: list[OutcomeCalendarConflictError] | None = None,
    ) -> set[tuple[str, int]]:
        anchors = _frozen_prices(record)
        settled: set[tuple[str, int]] = set()
        with self._lock:
            rows = _outcome_rows(database, (record.version,), sqlite_policy=self._sqlite_policy)
        for row in rows:
            if row["code"] not in anchors:
                raise OutcomeEvidenceConflictError("settlement is not for a frozen seat")
            try:
                _verified_value(row, record.strategy, target, anchors[row["code"]], _prediction_dates(record))
            except OutcomeCalendarConflictError as exc:
                if calendar_conflicts is None:
                    raise
                # The immutable key remains occupied. Keep other seats on this date eligible for settlement.
                calendar_conflicts.append(exc)
            settled.add((row["code"], row["horizon"]))
        return settled


_CONNECTION_OPTIONS = SQLiteConnectionOptions()
_SummaryTier = Literal["recommend", "watch", "selected"]
_SummaryKey = tuple[_SummaryTier, int, str | None]
_SUMMARY_TIERS: tuple[_SummaryTier, ...] = ("recommend", "watch")
_TOMORROW_TIERS: tuple[_SummaryTier, ...] = ("recommend", "selected")


@dataclass(frozen=True, slots=True)
class _SummarySeat:
    tiers: tuple[_SummaryTier, ...]
    target: str | None
    anchor: float
    prediction_dates: tuple[date, ...]


_SummaryIdentities = dict[tuple[str, str], _SummarySeat]


@dataclass(frozen=True, slots=True)
class _SummarySamples:
    hashes: tuple[tuple[date, bytes], ...]
    identities: _SummaryIdentities
    counts: dict[_SummaryKey, int]
    daily_counts: dict[tuple[date, _SummaryTier], int]
    windows: tuple[tuple[str | None, tuple[date, ...]], ...]


def _frozen_prices(record: CommittedFreezeRecord | HistoricalFreezeRecord) -> dict[str, float]:
    return {item.code: item.quote.price for item in record.freeze.items if item.selected and item.quote is not None}


def _prediction_dates(record: CommittedFreezeRecord | HistoricalFreezeRecord) -> tuple[date, ...]:
    use = record.freeze.model_use
    return use.prediction_dates if use is not None else ()


def _summary_horizons(strategy: Strategy, target: str | None) -> tuple[int, ...]:
    return (5,) if strategy is Strategy.D25 and target is not None else OutcomeHorizons(strategy)


def _summary_samples(
    freezes: FreezeRecordPort, strategy: Strategy, hashes: tuple[tuple[date, bytes], ...],
) -> _SummarySamples:
    identities: _SummaryIdentities = {}
    sample_counts: dict[_SummaryKey, int] = {}
    daily_counts: dict[tuple[date, _SummaryTier], int] = {}
    dates_by_target: dict[str | None, list[date]] = {}
    for trade_date, digest in hashes:
        record = freezes.load_history(strategy, trade_date)
        if record is None or _sha256(record.record_bytes) != digest:
            raise OutcomeEvidenceConflictError("freeze history changed during summary read")
        target = dict(record.freeze.input_versions).get("prediction_target")
        if target is not None:
            RequireOutcomeTarget(strategy, target)
        dates_by_target.setdefault(target, []).append(trade_date)
        for item in record.freeze.items:
            if not item.selected or item.quote is None:
                continue
            recommended = item.action is RecommendationAction.EXECUTABLE
            tiers: tuple[_SummaryTier, ...]
            if target is None:
                tiers = ("recommend",) if recommended else ("watch",)
            else:
                tiers = ("recommend", "selected") if recommended else ("selected",)
            identities[(record.version, item.code)] = _SummarySeat(tiers, target, item.quote.price, _prediction_dates(record))
            for tier in tiers:
                if target is not None:
                    daily_counts[trade_date, tier] = daily_counts.get((trade_date, tier), 0) + 1
                for horizon in _summary_horizons(strategy, target):
                    key = (tier, horizon, target)
                    sample_counts[key] = sample_counts.get(key, 0) + 1
    windows = tuple((target, tuple(days)) for target, days in dates_by_target.items())
    return _SummarySamples(hashes, identities, sample_counts, daily_counts, windows or ((None, ()),))


@dataclass(frozen=True, slots=True)
class _SettledTarget:
    freeze_date: date
    hit: bool
    return_pct: float | None


def _target_summary(
    tier: _SummaryTier, horizon: int, target: str, freeze_dates: tuple[date, ...],
    sample_count: int, settled: Sequence[_SettledTarget], daily: tuple[OutcomeTierSummary, ...] = (),
) -> OutcomeTierSummary:
    priced = tuple(value.return_pct for value in settled if value.return_pct is not None)
    days = {value.freeze_date for value in settled}
    return OutcomeTierSummary(
        tier, horizon, sample_count, len(settled), None, None,
        prediction_target=target, hit_count=sum(value.hit for value in settled),
        freeze_dates=freeze_dates, settled_dates=tuple(day for day in freeze_dates if day in days),
        priced_count=len(priced),
        rise_count=sum(change > 0 for change in priced),
        decline_count=sum(change < 0 for change in priced),
        drop_5_count=sum(change <= -5 for change in priced),
        mean_return_pct=math.fsum(priced) / len(priced) if priced else None,
        worst_return_pct=min(priced, default=None),
        daily=daily,
    )


def _summary_returns(
    database: Path, strategy: Strategy,
    identities: _SummaryIdentities, *,
    sqlite_policy: SQLiteIoPolicy,
) -> dict[_SummaryKey, list[float | _SettledTarget]]:
    completed: dict[_SummaryKey, list[float | _SettledTarget]] = {}
    snapshot_ids = tuple(sorted({snapshot_id for snapshot_id, _code in identities}))
    for row in _outcome_rows(database, snapshot_ids, sqlite_policy=sqlite_policy):
        identity = identities.get((row["snapshot_id"], row["code"]))
        if identity is None:
            raise OutcomeEvidenceConflictError("settlement is not for a frozen seat")
        value = _verified_value(row, strategy, identity.target, identity.anchor, identity.prediction_dates)
        if value is not None:
            # A confirmed suspension can finalize the target without a comparable closing price.
            settled = (
                _SettledTarget(DecodeDate(row["freeze_date"]), value.label is TargetOutcome.HIT, value.actual_return_pct)
                if isinstance(value, TargetOutcomeView) else value
            )
            for tier in identity.tiers:
                completed.setdefault((tier, row["horizon"], identity.target), []).append(settled)
    return completed


def _outcome_rows(
    database: Path, snapshot_ids: tuple[str, ...], *, sqlite_policy: SQLiteIoPolicy, evaluation_at: datetime | None = None,
) -> Sequence[sqlite3.Row]:
    # Only an as-of audit bounds visibility. Filtering strategy/horizon/code here would hide a damaged row.
    if not snapshot_ids or not database.is_file():
        return ()
    placeholders = ",".join("?" for _snapshot_id in snapshot_ids)
    cutoff = "" if evaluation_at is None else " AND (typeof(settled_at) != 'integer' OR settled_at <= ?)"
    parameters = snapshot_ids if evaluation_at is None else (*snapshot_ids, EncodeTime(evaluation_at))
    try:
        with SQLiteSession(database, SQLiteConnectionOptions(read_only=True), sqlite_policy=sqlite_policy) as connection:
            return connection.run(
                "SELECT snapshot_id, strategy, freeze_date, code, horizon, status, settled_at, record_hash, record_bytes "
                f"FROM recommendation_outcomes WHERE snapshot_id IN ({placeholders}){cutoff} ORDER BY snapshot_id, code, horizon",
                parameters,
            ).fetchall()
    except sqlite3.Error as exc:
        # A database outage affects the whole page. Do not retry it once per freeze or advance the cursor.
        raise SettlementUnavailableError("settlement_unavailable") from exc


def _outcome_document(payload: bytes, record_hash: bytes, target: str | None) -> dict[str, object]:
    if _sha256(payload) != record_hash:
        raise OutcomeEvidenceConflictError("outcome summary payload hash mismatch")
    try:
        value = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        raise OutcomeEvidenceConflictError("outcome summary payload is invalid") from exc
    if not isinstance(value, dict) or value.get("prediction_target") != target:
        raise OutcomeEvidenceConflictError("outcome summary target is invalid")
    return value


def _outcome_label(document: dict[str, object]) -> TargetOutcome:
    try:
        label = TargetOutcome(document["label"])
    except (KeyError, TypeError, ValueError) as exc:
        raise OutcomeEvidenceConflictError("outcome summary label is invalid") from exc
    if label is TargetOutcome.PENDING:
        raise OutcomeEvidenceConflictError("outcome summary must contain mature evidence")
    return label


def _settlement_time(row: sqlite3.Row) -> datetime:
    try:
        return DecodeTime(row["settled_at"])
    except ValueError as exc:
        raise OutcomeEvidenceConflictError("invalid settlement timestamp") from exc


def _require_close(settled_at: datetime, last_session: date) -> None:
    if settled_at < datetime.combine(last_session, time(15), SHANGHAI):
        raise OutcomeCalendarConflictError("settlement precedes the required close")


def _d25_view(
    row: sqlite3.Row, record_version: str, target: str, document: dict[str, object], label: TargetOutcome,
) -> TargetOutcomeView:
    """Recheck the persisted row against the settlement contract before exposing its four gains."""
    code = row["code"]
    dates, closes = document.get("sample_dates"), document.get("future_closes")
    raw, signal = document.get("signal_raw_close"), document.get("signal_close")
    publication = document.get("publication_hash")
    if (
        not IsTextSequence(dates) or len(dates) != 4 or not IsTextSequence(closes) or len(closes) != 4
        or not IsNonEmptyText(raw) or not IsNonEmptyText(signal) or not IsNonEmptyText(publication)
    ):
        raise OutcomeEvidenceConflictError("settled D25 evidence is incomplete")
    try:
        day = DecodeDate(row["freeze_date"])
        d2, d3, d4, d5 = map(date.fromisoformat, dates)
        settled_at = _settlement_time(row)
        if (d2 - day).days < 2:
            raise ValueError("settled D25 dates do not match the freeze")
        # Reject impossible stored price exponents before converting exact decimals to fractions.
        prices = tuple(map(Decimal, (raw, signal, *closes)))
        if any(not 0.0 < float(price) < math.inf for price in prices):
            raise ValueError("settled D25 prices are out of range")
        raw_close, signal_close, p2, p3, p4, p5 = prices
        evidence = D25CloseEvidence(
            code, day, (d2, d3, d4, d5), publication, raw_close, signal_close, (p2, p3, p4, p5),
        )
        identity = OutcomeTarget(
            record_version, Strategy.D25, day.isoformat(), code, float(evidence.signal_raw_close), None,
            prediction_target=target,
        )
        outcome = D25RecommendationOutcome(identity, evidence, label, settled_at)
        # The canonical writer also binds the snapshot, code, target, horizon and exact unrounded mean.
        _raise_on_conflict(row, _d25_outcome_bytes(outcome), "D25 settlement")
        _require_close(settled_at, d5)
        return TargetOutcomeView(code, label, outcome.actual_return_pct, evidence.dates, outcome.period_returns_pct)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise OutcomeEvidenceConflictError("settled D25 evidence is invalid") from exc


def _settled_price(value: object) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise OutcomeEvidenceConflictError("settled price is invalid")
    try:
        price = Decimal(value)
        if not 0.0 < float(price) < math.inf:
            raise ValueError("price is outside representable bounds")
        return price
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise OutcomeEvidenceConflictError("settled price is invalid") from exc


def _tomorrow_view(
    row: sqlite3.Row,
    target: str,
    document: dict[str, object],
    label: TargetOutcome,
    raw: Decimal,
) -> TargetOutcomeView:
    prediction = ParsePredictionTargetIdentity(target)
    suspended = document.get("confirmed_suspended")
    next_date = document.get("next_date")
    publication = document.get("publication_hash")
    if (
        prediction is None or prediction.strategy is not Strategy.TOMORROW
        or not isinstance(suspended, bool) or not IsNonEmptyText(publication)
        or not isinstance(next_date, str)
    ):
        raise OutcomeEvidenceConflictError("settled Tomorrow evidence is incomplete")
    try:
        day = DecodeDate(row["freeze_date"])
        following = date.fromisoformat(next_date)
        settled_at = _settlement_time(row)
        if following <= day:
            raise ValueError("invalid next session")
    except ValueError as exc:
        raise OutcomeEvidenceConflictError("settled Tomorrow dates are invalid") from exc
    evidence = TomorrowCloseEvidence(
        row["code"],
        day,
        following,
        publication,
        raw,
        _settled_price(document.get("signal_close")),
        _settled_price(document.get("next_close")),
        suspended,
        _settled_price(document.get("next_raw_reference")),
        _settled_price(document.get("next_raw_close")),
    )
    identity = OutcomeTarget(
        row["snapshot_id"], Strategy.TOMORROW, day.isoformat(), evidence.code, float(raw), None, prediction_target=target,
    )
    actual = EvaluatePredictionTarget(
        prediction,
        evidence.signal_close,
        (evidence.next_close,),
        confirmed_suspended=suspended,
        next_raw_reference=evidence.next_raw_reference,
        next_raw_close=evidence.next_raw_close,
    )
    if actual is not label:
        raise OutcomeEvidenceConflictError("settled Tomorrow label conflicts with closing prices")
    outcome = TomorrowRecommendationOutcome(identity, evidence, label, settled_at)
    _raise_on_conflict(row, _tomorrow_outcome_bytes(outcome), "Tomorrow settlement")
    _require_close(settled_at, following)
    gain = None if suspended else ComparableCloseReturn(evidence.signal_close, (evidence.next_close,), sessions=1)
    try:
        return TargetOutcomeView(row["code"], label, float(gain * 100) if gain is not None else None, (following,))
    except OverflowError as exc:
        raise OutcomeEvidenceConflictError("settled Tomorrow return is invalid") from exc


def _verified_value(
    row: sqlite3.Row, strategy: Strategy, target: str | None, anchor: float,
    prediction_dates: tuple[date, ...],
) -> float | TargetOutcomeView | None:
    if not isinstance(row["record_bytes"], bytes) or not isinstance(row["record_hash"], bytes):
        raise OutcomeEvidenceConflictError("prediction outcome bytes are invalid")
    value = _outcome_document(row["record_bytes"], row["record_hash"], target)
    try:
        day = DecodeDate(row["freeze_date"]).isoformat()
    except ValueError as exc:
        raise OutcomeEvidenceConflictError("settlement date is invalid") from exc
    version, code, horizon = row["snapshot_id"], row["code"], row["horizon"]
    if (
        not isinstance(version, str) or not version.startswith(f"record:{strategy.value}:{day}:")
        or not IsNonEmptyText(code) or len(code) != 6 or not code.isascii() or not code.isdigit()
        or row["strategy"] != strategy.value or type(horizon) is not int or horizon not in _summary_horizons(strategy, target)
        or value.get("snapshot_id") != version or value.get("strategy") != strategy.value
        or value.get("recommend_date") != day or value.get("stock_code") != code
        or type(value.get("horizon")) is not int or value["horizon"] != horizon or value.get("status") != row["status"]
    ):
        raise OutcomeEvidenceConflictError("settlement identity does not match the frozen seat")
    if target is not None:
        raw = _settled_price(value.get("signal_raw_close"))
        if raw is None or raw != Decimal(str(anchor)) or row["status"] != "complete":
            raise OutcomeEvidenceConflictError("settlement does not match the frozen price")
        label = _outcome_label(value)
        if strategy is Strategy.D25:
            view = _d25_view(row, version, target, value, label)
        else:
            view = _tomorrow_view(row, target, value, label, raw)
        if prediction_dates and view.evidence_dates != prediction_dates:
            raise OutcomeCalendarConflictError("settlement does not match the frozen prediction dates")
        return view
    net = value.get("net_excess_return_pct")
    if value.get("status") == "insufficient_data":
        return None
    if value.get("status") != "complete" or isinstance(net, bool) or not isinstance(net, (int, float)):
        raise OutcomeEvidenceConflictError("outcome summary net excess is invalid")
    try:
        result = float(net)
    except OverflowError as exc:
        raise OutcomeEvidenceConflictError("outcome summary net excess is out of range") from exc
    if not math.isfinite(result):
        raise OutcomeEvidenceConflictError("outcome summary net excess is invalid")
    return result


def _tomorrow_outcome_bytes(outcome: TomorrowRecommendationOutcome) -> bytes:
    evidence = outcome.evidence
    return _canonical_bytes({
        "snapshot_id": outcome.target.snapshot_id,
        "strategy": Strategy.TOMORROW.value,
        "recommend_date": outcome.target.recommend_date,
        "stock_code": outcome.target.stock_code,
        "horizon": 1,
        "status": "complete",
        "prediction_target": outcome.target.prediction_target,
        "label": outcome.label.value,
        "publication_hash": evidence.publication_hash,
        "next_date": evidence.next_date.isoformat(),
        "signal_raw_close": str(evidence.signal_raw_close) if evidence.signal_raw_close is not None else None,
        "signal_close": str(evidence.signal_close) if evidence.signal_close is not None else None,
        "next_close": str(evidence.next_close) if evidence.next_close is not None else None,
        "next_raw_reference": str(evidence.next_raw_reference) if evidence.next_raw_reference is not None else None,
        "next_raw_close": str(evidence.next_raw_close) if evidence.next_raw_close is not None else None,
        "confirmed_suspended": evidence.confirmed_suspended,
    })


def _d25_outcome_bytes(outcome: D25RecommendationOutcome) -> bytes:
    evidence = outcome.evidence
    return _canonical_bytes({
        "snapshot_id": outcome.target.snapshot_id,
        "strategy": Strategy.D25.value,
        "recommend_date": outcome.target.recommend_date,
        "stock_code": outcome.target.stock_code,
        "horizon": 5,
        "status": "complete",
        "prediction_target": outcome.target.prediction_target,
        "label": outcome.label.value,
        "actual_return_pct": outcome.actual_return_pct,
        "publication_hash": evidence.publication_hash,
        "sample_dates": [trade_date.isoformat() for trade_date in evidence.dates],
        "signal_raw_close": str(evidence.signal_raw_close),
        "signal_close": str(evidence.signal_close),
        "future_closes": [str(close) for close in evidence.closes],
    })


def _outcome_bytes(outcome: RecommendationOutcome) -> bytes:
    return _canonical_bytes(
        {

            "snapshot_id": outcome.snapshot_id,
            "strategy": outcome.strategy.value,
            "recommend_date": outcome.recommend_date,
            "stock_code": outcome.stock_code,
            "horizon": outcome.horizon,
            "status": outcome.status,
            "anchor_raw_price": outcome.anchor_raw_price,
            "anchor_qfq_price": outcome.anchor_qfq_price,
            "atr20_pct": outcome.atr20_pct,
            "minimum_qfq_low": outcome.minimum_qfq_low,
            "end_qfq_close": outcome.end_qfq_close,
            "exit_status": outcome.exit_status.value if outcome.exit_status is not None else None,
            "exit_untradable": outcome.exit_untradable,
            "untradable_dates": list(outcome.untradable_dates),
            "gross_return_pct": outcome.gross_return_pct,
            "benchmark_return_pct": outcome.benchmark_return_pct,
            "net_excess_return_pct": outcome.net_excess_return_pct,
            "mae_pct": outcome.mae_pct,
            "mae_atr": outcome.mae_atr,
            "severe_drawdown": outcome.severe_drawdown,
            "quality_reason": outcome.quality_reason,
        }
    )


def _benchmark_bytes(benchmark: BenchmarkReturn) -> bytes:
    return _canonical_bytes(
        {

            "trade_date": benchmark.trade_date,
            "return_pct": benchmark.return_pct,
        }
    )


def _read_benchmark(row: sqlite3.Row) -> BenchmarkReturn:
    if not isinstance(row["record_hash"], bytes) or not isinstance(row["record_bytes"], bytes):
        raise OutcomeEvidenceConflictError("invalid immutable benchmark return")
    try:
        benchmark = BenchmarkReturn(DecodeDate(row["trade_date"]).isoformat(), float(row["return_pct"]))
        _raise_on_conflict(row, _benchmark_bytes(benchmark), "benchmark return")
    except (TypeError, ValueError, OverflowError) as exc:
        raise OutcomeEvidenceConflictError("invalid immutable benchmark return") from exc
    return benchmark


def _canonical_bytes(payload: dict[str, object]) -> bytes:
    return json.dumps(payload, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _sha256(payload: bytes) -> bytes:
    return hashlib.sha256(payload).digest()


def _raise_on_conflict(existing: sqlite3.Row | None, payload: bytes, label: str) -> None:
    if existing is None:
        return
    if bytes(existing["record_hash"]) != _sha256(payload) or bytes(existing["record_bytes"]) != payload:
        raise OutcomeEvidenceConflictError(f"immutable {label} conflict")


_SCHEMA = SQLiteSchema(
    (
        """
        CREATE TABLE benchmark_returns(
            trade_date INTEGER NOT NULL PRIMARY KEY,
            return_pct REAL NOT NULL,
            observed_at INTEGER NOT NULL,
            record_hash BLOB NOT NULL CHECK(length(record_hash)=32),
            record_bytes BLOB NOT NULL
        )
        """,
        """
        CREATE TABLE recommendation_outcomes(
            snapshot_id TEXT NOT NULL,
            strategy TEXT NOT NULL,
            freeze_date INTEGER NOT NULL,
            code TEXT NOT NULL,
            horizon INTEGER NOT NULL,
            status TEXT NOT NULL,
            settled_at INTEGER NOT NULL,
            record_hash BLOB NOT NULL CHECK(length(record_hash)=32),
            record_bytes BLOB NOT NULL,
            PRIMARY KEY(snapshot_id, strategy, code, horizon)
        )
        """,
        """
        CREATE INDEX recommendation_outcomes_date_idx
        ON recommendation_outcomes(freeze_date, strategy)
        """,
    ),
)
_TOMORROW_SCHEMA = SQLiteSchema(_SCHEMA.statements[1:])


__all__ = [
    "OutcomeEvidenceStatus",
    "SQLiteOutcomeEvidenceIndex",
]
