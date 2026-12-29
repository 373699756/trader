"""Price a previously blinded population from a single isolated History publication."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime, time
from pathlib import Path
from stat import S_ISREG
from zoneinfo import ZoneInfo

from trader.download.domain.published_history import PublishedHistoryCell, ValidatePublishedHistoryCodes
from trader.download.infra.history_control_index import HistoryControlError, HistoryControlIndex
from trader.download.infra.history_prices import HistoryPricePartition, HistoryPricePartitionError
from trader.download.infra.history_snapshot_inspection import (
    HistorySnapshotInspectionError,
    LoadPublishedHistorySnapshot,
)
from trader.download.infra.history_snapshot_reader import HistorySnapshotReader, HistorySnapshotReadError
from trader.download.infra.history_sqlite_activity import HistorySQLiteActivity
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.infra.sqlite_publication import SQLiteFileStamp, SqlitePublicationError
from trader.recommendation.domain.outcomes.models import OutcomeHorizons, OutcomeTradingStatus
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.infra.market_data.published_history_bars import OutcomeBars

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_HISTORY_ERRORS = (
    HistoryControlError,
    HistorySnapshotInspectionError,
    HistorySnapshotReadError,
    HistoryPricePartitionError,
    SqlitePublicationError,
)


def _file_stamp(path: Path) -> SQLiteFileStamp | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not S_ISREG(info.st_mode):
        raise ValueError("replay_history_unsafe_file")
    if path.name.endswith("-wal") and info.st_size == 0:
        # A read-only SQLite connection may create an empty WAL on the copy.
        return None
    return SQLiteFileStamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def ReplayDatabaseStamp(path: Path) -> tuple[SQLiteFileStamp | None, ...]:
    """Observe an isolated database generation without opening or initializing it."""
    if path.resolve() != path or Path(f"{path}-journal").exists():
        raise ValueError("replay_history_unsafe_file")
    _file_stamp(Path(f"{path}-shm"))
    return _file_stamp(path), _file_stamp(Path(f"{path}-wal")), _file_stamp(Path(f"{path}.sha256"))


class ReplayHistory:
    """Pin the local catalog, its original reference and only the price years used by this replay."""

    def __init__(self, root: Path, *, sqlite_policy: SQLiteIoPolicy, check: Callable[[], None]) -> None:
        check()
        paths = DataPaths(root)
        self._root = paths.history
        self._check = check
        self._policy = sqlite_policy
        catalog = self._root / "catalog.sqlite3"
        reference = paths.reference_database
        self._stamps = {path: ReplayDatabaseStamp(path) for path in (catalog, reference)}
        self._control = HistoryControlIndex(catalog, reference_path=reference, sqlite_policy=sqlite_policy)
        try:
            # Check the catalog path before following a reference outside the isolated copy.
            self._control.reference_path()
            self._history = LoadPublishedHistorySnapshot(self._root, sqlite_policy=sqlite_policy)
        except _HISTORY_ERRORS as exc:
            raise ValueError("replay_history_unavailable") from exc
        self._reader = HistorySnapshotReader(self._root, sqlite_policy=sqlite_policy)
        self.verify()

    def verify(self) -> None:
        """Fail closed if any used file or the publication pointer changed before export."""
        self._check()
        if any(ReplayDatabaseStamp(path) != stamp for path, stamp in self._stamps.items()):
            raise ValueError("replay_history_changed")
        try:
            current = self._control.publication_identity()
        except HistoryControlError as exc:
            raise ValueError("replay_history_unavailable") from exc
        if current != self._history.snapshot.content_hash:
            raise ValueError("replay_history_changed")

    def _pin_year(self, year: int) -> None:
        references = tuple(part for part in self._history.snapshot.partitions if part.calendar_year == year)
        if not references:
            raise ValueError("replay_history_year_missing")
        first = references[0]
        path = self._root / first.relative_path
        if path in self._stamps:
            return
        self._check()
        stamp = ReplayDatabaseStamp(path)
        # A valid file receipt alone could come from a different catalog of the same year.
        partition = HistoryPricePartition(
            path, year, first.calendar_month, sqlite_policy=self._policy,
            activity=HistorySQLiteActivity(progress=self._check, cancel_requested=lambda: False),
        )
        partition.verify_published_year(references, pending_sequence=None)
        self._stamps[path] = stamp

    @property
    def source_identity(self) -> str:
        return self._history.snapshot.content_hash

    @property
    def data_cutoff(self) -> date:
        return self._history.snapshot.data_cutoff

    def published_dates(self, evaluation_at: datetime) -> tuple[date, ...]:
        """Expose only the session calendar of a publication visible by the audit time."""
        if (
            evaluation_at.utcoffset() is None or self._history.source.observed_at > evaluation_at
            or datetime.combine(self.data_cutoff, time(15), _SHANGHAI) > evaluation_at
        ):
            raise ValueError("replay_history_not_mature")
        return self._history.calendar.open_dates

    def frozen_raw_close(self, trade_date: date, code: str) -> float | None:
        """Check one formal seat's signal day only, including issuers that later left the universe."""
        self._check()
        if trade_date > self.data_cutoff or trade_date not in self._history.calendar.open_dates:
            return None
        try:
            self._pin_year(trade_date.year)
            rows = self._reader.read_published_code_window(
                code, (trade_date,), self._history.snapshot, frozen_outcomes=True, check=self._check,
            )
        except _HISTORY_ERRORS as exc:
            self._check()
            raise ValueError("replay_history_prices_unavailable") from exc
        if not rows:
            return None
        if len(rows) != 1 or rows[0].code != code or rows[0].trade_date != trade_date:
            raise ValueError("replay_history_invalid_cell")
        raw = rows[0].unadjusted
        return _positive(raw.close_price) if raw is not None and raw.trading_status == "trading" else None

    def settlement(
        self,
        trade_date: date,
        horizons: tuple[date, ...],
        codes: tuple[str, ...],
        target: PredictionTarget,
        signal_identity: str,
        settled_at: datetime,
    ) -> dict[str, object]:
        """Build the entry and every intervening observation, keeping missing cells in place."""
        self.verify()
        dates = (trade_date, *horizons)
        calendar = self.published_dates(settled_at)
        members = frozenset(codes)
        ValidatePublishedHistoryCodes(members)
        if not members or len(members) > 12_000 or len(members) != len(codes) or not signal_identity.strip():
            raise ValueError("replay_history_invalid_population")
        if trade_date not in calendar or len(horizons) != OutcomeHorizons(target.strategy)[-1]:
            raise ValueError("replay_history_calendar_mismatch")
        position = calendar.index(trade_date)
        if calendar[position:position + len(dates)] != dates:
            raise ValueError("replay_history_calendar_mismatch")
        snapshot = self._history.snapshot
        if snapshot.data_cutoff < dates[-1]:
            raise ValueError("replay_history_not_mature")
        prices: dict[tuple[str, date], PublishedHistoryCell] = {}
        try:
            for year in sorted({day.year for day in dates}):
                self._pin_year(year)
            stream = self._reader.iter_published_range_by_code(
                trade_date, dates[-1], snapshot, codes=members, check=self._check,
            )
            with closing(stream):
                for cell in stream:
                    key = cell.code, cell.trade_date
                    if cell.code not in members or cell.trade_date not in dates or key in prices:
                        raise ValueError("replay_history_invalid_cell")
                    prices[key] = cell
        except _HISTORY_ERRORS as exc:
            self._check()
            raise ValueError("replay_history_prices_unavailable") from exc
        paths = []
        for code in codes:
            self._check()
            paths.append({
                "code": code,
                "entry": _observation(trade_date, prices.get((code, trade_date)), entry=True),
                "sessions": [_observation(day, prices.get((code, day)), entry=False) for day in horizons],
            })
        self.verify()
        return {
            "trade_date": trade_date.isoformat(),
            "signal_identity": signal_identity,
            "strategy": target.strategy.value,
            "prediction_target_bps": target.threshold_bps,
            "settled_at": settled_at.isoformat(),
            "maturity_date": dates[-1].isoformat(),
            "source_identity": snapshot.content_hash,
            "outcomes": paths,
        }


def _positive(value: float | None) -> float | None:
    return value if value is not None and value > 0 else None


def _observation(day: date, cell: PublishedHistoryCell | None, *, entry: bool) -> dict[str, object]:
    raw = cell.unadjusted if cell else None
    adjusted = cell.qfq if cell else None
    if adjusted is not None and adjusted.reconstructed_from is not None:
        adjusted = None
    suspended = blocked = None
    if cell is not None and raw is not None and cell.status == "supplier_marked_suspended":
        suspended = blocked = True
    elif cell is not None and raw is not None and cell.status == "complete":
        suspended = False
        if adjusted is not None:
            bar, = OutcomeBars((cell,))
            if bar.trading_status is OutcomeTradingStatus.SUSPENDED:
                # Zero volume blocks a trade, but by itself cannot prove a target-day suspension.
                suspended, blocked = None, True
            elif bar.trading_status is not OutcomeTradingStatus.UNKNOWN:
                if not entry:
                    blocked = bar.trading_status is OutcomeTradingStatus.ONE_PRICE_LIMIT_DOWN
                elif raw.high_price != raw.low_price:
                    # A one-price session alone does not establish buy-side execution.
                    blocked = False
    raw_close = _positive(raw.close_price) if raw else None
    # Explicit suspensions may include a stale price on only one side.
    qfq_close = _positive(adjusted.close_price) if adjusted and raw_close is not None else None
    row: dict[str, object] = {
        "trade_date": day.isoformat(),
        "raw_close": raw_close,
        "qfq_close": qfq_close,
        "suspended": suspended,
    }
    if entry:
        row["buy_blocked"] = blocked
    else:
        # A reported zero invalidates the Tomorrow cross-check. Only an absent reference can skip it.
        row["raw_reference"] = raw.preclose if raw else None
        row["qfq_low"] = _positive(adjusted.low_price) if adjusted and qfq_close is not None else None
        row["sell_blocked"] = blocked
    return row


__all__ = ["ReplayDatabaseStamp", "ReplayHistory"]
