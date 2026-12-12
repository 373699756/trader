"""Date-routed reader for an published set of monthly history partitions."""

from __future__ import annotations

from trader.infra.sqlite_policy import SQLiteIoPolicy

import calendar
import heapq
import re
import threading
from collections.abc import Callable, Collection, Generator, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from datetime import date
from itertools import groupby
from pathlib import Path
from typing import cast

from trader.download.domain.baostock_daily import BAOSTOCK_MAX_SESSIONS
from trader.download.domain.history_control import HistorySnapshot, HistorySnapshotPartition
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_revision import (
    MAX_HISTORY_TRAINING_WINDOW_SESSIONS,
    HistoryRevision,
    HistoryTrainingRow,
)
from trader.download.domain.published_history import PublishedHistoryCell, ValidatePublishedHistoryCodes
from trader.download.infra.history_control_index import HistoryControlError, HistoryControlIndex
from trader.download.infra.history_prices import (
    HistoryPartitionVerificationPhase,
    HistoryPricePartition,
    HistoryPricePartitionError,
)
from trader.download.infra.history_reference_index import (
    HistoryReferenceIndex,
    ReadBoundHistoryReference,
    ReferenceFileStamp,
)
from trader.infra.sqlite_publication import SqlitePublicationError, VerifiedSQLitePublication, VerifySQLiteFile
from trader.infra.sqlite_verification_cache import SQLiteVerificationCache

_CODE = re.compile(r"^[0-9]{6}$")


class HistorySnapshotReadError(RuntimeError):
    """The published monthly history view is incomplete or inconsistent."""


@dataclass(frozen=True, slots=True)
class _VerifiedPartition:
    reference: HistorySnapshotPartition
    identity: VerifiedSQLitePublication
    partition: HistoryPricePartition


@dataclass(frozen=True)
class HistoryPartitionRevisionComparison:
    """Compare two logical sequences through one trusted physical partition."""

    physical_reference: HistorySnapshotPartition
    before_sequence: int
    after_sequence: int

    def __post_init__(self) -> None:
        if self.before_sequence < 1 or self.after_sequence <= self.before_sequence:
            raise ValueError("history partition revision comparison sequences are invalid")


def _with_training_industry(row: HistoryTrainingRow, snapshot: CurrentIndustrySnapshot) -> HistoryTrainingRow:
    member = snapshot.member(row.code)
    return replace(row, industry=member.reference.industry_id if member is not None else None)


def _training_months(snapshot: HistorySnapshot, dates: tuple[date, ...]) -> tuple[tuple[int, int], ...]:
    if (
        not dates
        or len(dates) > BAOSTOCK_MAX_SESSIONS
        or dates != tuple(sorted(set(dates)))
        or dates[-1] > snapshot.data_cutoff
    ):
        raise ValueError("history training calendar is invalid")
    expected = RouteHistoryMonths(dates[0], dates[-1])
    available = tuple(_reference_month(item) for item in snapshot.partitions if _reference_month(item) in expected)
    if available != expected:
        raise HistorySnapshotReadError("history snapshot does not cover the published calendar")
    return expected


def RouteHistoryMonths(start: date, end: date) -> tuple[tuple[int, int], ...]:
    if start > end:
        raise ValueError("history month route is invalid")
    year = start.year
    month = start.month
    routed: list[tuple[int, int]] = []
    while (year, month) <= (end.year, end.month):
        routed.append((year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(routed)


@dataclass(frozen=True)
class _ReferenceVersion:
    index: HistoryReferenceIndex
    path: Path
    stamp: tuple[tuple[int, int, int, int, int] | None, ...]


class HistorySnapshotReader:
    def __init__(
        self, root: Path, *, sqlite_policy: SQLiteIoPolicy, verification_cache: SQLiteVerificationCache | None = None,
        prefetch_training_file: Callable[[Path], None] | None = None,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self._verification_cache = verification_cache
        self._prefetch_training_file = prefetch_training_file
        self._root = root
        self._verified: dict[tuple[str, int], _VerifiedPartition] = {}
        self._file_verifications: dict[str, VerifiedSQLitePublication] = {}
        self._verification_lock = threading.Lock()
        self._references: dict[str, _ReferenceVersion] = {}

    def reference_index(self, snapshot: HistorySnapshot) -> HistoryReferenceIndex:
        try:
            source = HistoryControlIndex(self._root / "catalog.sqlite3", sqlite_policy=self._sqlite_policy).read_source(snapshot.source_identity_hash)
        except HistoryControlError as exc:
            raise HistorySnapshotReadError("history_reference_unavailable") from exc
        if not source.supplier_contract.startswith("history_ref_"):
            raise HistorySnapshotReadError("history reference contract requires rebuilding history")
        digest = source.supplier_contract[len("history_ref_") : len("history_ref_") + 64]
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise HistorySnapshotReadError("history_reference_unavailable")
        try:
            cached = self._references.get(digest)
            catalog = self._root / "catalog.sqlite3"
            if cached is not None and cached.stamp == ReferenceFileStamp(catalog, cached.path):
                return cached.index
            path = HistoryControlIndex(catalog, sqlite_policy=self._sqlite_policy).reference_path()
            stamp = ReferenceFileStamp(catalog, path)
            reference = ReadBoundHistoryReference(self._root, source.supplier_contract, sqlite_policy=self._sqlite_policy)
            index = HistoryReferenceIndex(reference)
            if stamp == ReferenceFileStamp(catalog, path):
                self._references[digest] = _ReferenceVersion(index, path, stamp)
            return index
        except (HistoryControlError, OSError, ValueError) as exc:
            raise HistorySnapshotReadError("history_reference_unavailable") from exc

    def verify_snapshot(
        self,
        snapshot: HistorySnapshot,
        progress: Callable[[int, int, int, int, int, HistoryPartitionVerificationPhase], None] | None = None,
    ) -> None:
        """Verify each database file once; no business-row audit runs while loading."""
        self.reference_index(snapshot)
        files = {reference.relative_path: reference for reference in snapshot.partitions}
        total = len(files)
        for completed, reference in enumerate(files.values(), start=1):
            self._partition_with_trust(
                reference,
                None if progress is None else _partition_progress(progress, completed, total),
            )
            if progress is not None:
                fingerprint = self._file_verifications[reference.relative_path].fingerprint
                size = fingerprint.database_size + fingerprint.wal_size
                progress(completed, total, completed, size, size, "hash")

    def count_range(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
        *,
        codes: Collection[str],
    ) -> int:
        if start > end or end > snapshot.data_cutoff:
            raise ValueError("history range count is invalid")
        index = self.reference_index(snapshot)
        eligible_codes = tuple(code for code in codes if index.eligible(code))
        if not eligible_codes:
            return 0
        return sum(
            self._verified_partition(self._reference(snapshot, year, month)).count_range(
                start,
                end,
                snapshot_sequence=self._reference(snapshot, year, month).sequence,
                codes=eligible_codes,
            )
            for year, month in RouteHistoryMonths(start, end)
        )

    def row_count_upper_bound(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
    ) -> int:
        """Return the sealed row-count bound without opening partition files."""

        if start > end or end > snapshot.data_cutoff:
            raise ValueError("history range bound is invalid")
        return sum(self._reference(snapshot, year, month).row_count for year, month in RouteHistoryMonths(start, end))

    def read_day(
        self,
        trade_date: date,
        snapshot: HistorySnapshot,
        *,
        board: str | None = None,
    ) -> tuple[HistoryRevision, ...]:
        if trade_date > snapshot.data_cutoff:
            raise ValueError("history day exceeds the snapshot cutoff")
        reference = self._reference(snapshot, trade_date.year, trade_date.month)
        partition = self._verified_partition(reference)
        index = self.reference_index(snapshot)
        return tuple(
            index.apply(row)
            for row in partition.read_day(trade_date, snapshot_sequence=reference.sequence, board=board)
            if index.eligible(row.code)
        )

    def read_code_window(
        self,
        code: str,
        session_dates: tuple[date, ...],
        snapshot: HistorySnapshot,
    ) -> tuple[HistoryRevision, ...]:
        dates = tuple(session_dates)
        if _CODE.fullmatch(code) is None:
            raise ValueError("history code window identity is invalid")
        if (
            not dates
            or len(dates) > MAX_HISTORY_TRAINING_WINDOW_SESSIONS
            or dates != tuple(sorted(set(dates)))
            or dates[-1] > snapshot.data_cutoff
        ):
            raise ValueError("history code window dates are invalid")
        allowed = frozenset(dates)
        rows: list[HistoryRevision] = []
        for year, month in RouteHistoryMonths(dates[0], dates[-1]):
            reference = self._reference(snapshot, year, month)
            partition = self._verified_partition(reference)
            rows.extend(
                row
                for row in partition.read_code(
                    code,
                    dates[0],
                    dates[-1],
                    snapshot_sequence=reference.sequence,
                )
                if row.trade_date in allowed
            )
        index = self.reference_index(snapshot)
        return tuple(
            index.apply(row) for row in sorted(rows, key=lambda row: row.trade_date) if index.eligible(row.code)
        )

    def iter_snapshot_revisions(self, snapshot: HistorySnapshot) -> Iterator[HistoryRevision]:
        reference_index = self.reference_index(snapshot)
        for reference in snapshot.partitions:
            year, month = _reference_month(reference)
            partition = self._verified_partition(reference)
            end_day = calendar.monthrange(year, month)[1]
            yield from (
                reference_index.apply(row)
                for row in partition.iter_range(
                    date(year, month, 1),
                    date(year, month, end_day),
                    snapshot_sequence=reference.sequence,
                )
                if reference_index.eligible(row.code)
            )

    def iter_range(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
    ) -> Iterator[HistoryRevision]:
        """Stream only the months intersecting an inclusive date range."""

        if start > end or end > snapshot.data_cutoff:
            raise ValueError("history range scan is invalid")
        reference_index = self.reference_index(snapshot)
        yield from (
            reference_index.apply(row)
            for row in self._iter_price_revisions(start, end, snapshot)
            if reference_index.eligible(row.code)
        )

    def _iter_price_revisions(self, start: date, end: date, snapshot: HistorySnapshot) -> Iterator[HistoryRevision]:
        for year, month in RouteHistoryMonths(start, end):
            partition = self._verified_partition(self._reference(snapshot, year, month))
            yield from partition.iter_range(
                start, end, snapshot_sequence=self._reference(snapshot, year, month).sequence
            )

    def iter_range_by_code(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
    ) -> Iterator[HistoryRevision]:
        """Merge code/date ordered month streams without retaining a market-wide window."""

        if start > end or end > snapshot.data_cutoff:
            raise ValueError("history range scan is invalid")
        streams = tuple(
            self._verified_partition(self._reference(snapshot, year, month)).iter_range_by_code(
                start,
                end,
                snapshot_sequence=self._reference(snapshot, year, month).sequence,
            )
            for year, month in RouteHistoryMonths(start, end)
        )
        reference_index = self.reference_index(snapshot)
        yield from (
            reference_index.apply(row)
            for row in heapq.merge(*streams, key=lambda row: (row.code, row.trade_date))
            if reference_index.eligible(row.code)
        )

    def read_published_code_window(
        self,
        code: str,
        session_dates: tuple[date, ...],
        snapshot: HistorySnapshot,
        *,
        frozen_outcomes: bool = False,
        check: Callable[[], None] | None = None,
    ) -> tuple[PublishedHistoryCell, ...]:
        if _CODE.fullmatch(code) is None:
            raise ValueError("published history code is invalid")
        dates = session_dates
        if (
            not dates
            or len(dates) > BAOSTOCK_MAX_SESSIONS
            or dates != tuple(sorted(set(dates)))
            or dates[-1] > snapshot.data_cutoff
        ):
            raise ValueError("published history dates are invalid")
        allowed = frozenset(dates)
        # Frozen seats keep their original qualification. Committed price rows may
        # still exist when a later reference excludes the code from new decisions.
        if not frozen_outcomes and not self.reference_index(snapshot).eligible(code):
            return ()
        rows: list[PublishedHistoryCell] = []
        for year, month in RouteHistoryMonths(dates[0], dates[-1]):
            reference = self._reference(snapshot, year, month)
            if check is not None:
                check()
            partition = self._published_partition(reference, check=check)
            rows.extend(
                row
                for row in partition.iter_published_cells(
                    dates[0], dates[-1], snapshot_sequence=reference.sequence, code=code, check=check
                )
                if row.trade_date in allowed
            )
            if check is not None:
                check()
        return tuple(rows)

    def iter_published_range_by_code(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
        *,
        codes: frozenset[str] | None = None,
        check: Callable[[], None] | None = None,
    ) -> Generator[PublishedHistoryCell, None, None]:
        ValidatePublishedHistoryCodes(codes)
        if check is not None:
            check()
        if start > end or end > snapshot.data_cutoff:
            raise ValueError("published history range is invalid")
        if codes == frozenset():
            return
        references = tuple(self._reference(snapshot, year, month) for year, month in RouteHistoryMonths(start, end))
        with ExitStack() as stack:
            streams = []
            for _identity, group in groupby(
                references, key=lambda reference: (reference.relative_path, reference.sequence)
            ):
                annual = tuple(group)
                if check is not None:
                    check()
                reference = annual[-1]
                partition = self._published_partition(reference, check=check)
                first, last = annual[0], annual[-1]
                lower = max(start, date(first.calendar_year, first.calendar_month, 1))
                upper = min(
                    end,
                    date(
                        last.calendar_year,
                        last.calendar_month,
                        calendar.monthrange(last.calendar_year, last.calendar_month)[1],
                    ),
                )
                streams.append(
                    stack.enter_context(
                        closing(
                            partition.iter_published_cells(
                                lower,
                                upper,
                                snapshot_sequence=reference.sequence,
                                codes=codes,
                                check=check,
                                annual_range=len(annual) > 1,
                            )
                        )
                    )
                )
            index = self.reference_index(snapshot)
            yield from (
                row
                for row in heapq.merge(*streams, key=lambda row: (row.code, row.trade_date))
                if index.eligible(row.code)
            )
        if check is not None:
            check()

    def iter_shadow_facts(
        self,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
    ) -> Iterator[tuple[str, date, bool, bool]]:
        """Stream raw/qfq presence facts without materializing history revisions."""
        if start > end or end > snapshot.data_cutoff:
            raise ValueError("history shadow range is invalid")
        streams = tuple(
            self._published_partition(self._reference(snapshot, year, month)).iter_shadow_facts(
                start,
                end,
                snapshot_sequence=self._reference(snapshot, year, month).sequence,
            )
            for year, month in RouteHistoryMonths(start, end)
        )
        yield from heapq.merge(*streams, key=lambda row: (row[0], row[1]))

    def revised_dates(
        self,
        start: date,
        end: date,
        comparison: HistoryPartitionRevisionComparison,
    ) -> tuple[date, ...]:
        """Compare logical revision identities without trusting an obsolete file hash."""

        reference = comparison.physical_reference
        reference_month = _reference_month(reference)
        if start > end or (start.year, start.month) != reference_month or (end.year, end.month) != reference_month:
            raise ValueError("history partition revision comparison range is invalid")
        partition = self._verified_partition(reference)
        try:
            before = _revision_identities(
                partition.iter_range(start, end, snapshot_sequence=comparison.before_sequence)
            )
            after = _revision_identities(partition.iter_range(start, end, snapshot_sequence=comparison.after_sequence))
        except HistoryPricePartitionError as exc:
            raise HistorySnapshotReadError("history partition revision comparison failed") from exc
        return tuple(
            sorted(day for day, code in set(before) | set(after) if before.get((day, code)) != after.get((day, code)))
        )

    def iter_code(
        self,
        code: str,
        start: date,
        end: date,
        snapshot: HistorySnapshot,
    ) -> Iterator[HistoryRevision]:
        """Stream one code across only the months that cover its date range."""

        if _CODE.fullmatch(code) is None or start > end or end > snapshot.data_cutoff:
            raise ValueError("history code scan is invalid")
        index = self.reference_index(snapshot)
        if not index.eligible(code):
            return
        for year, month in RouteHistoryMonths(start, end):
            reference = self._reference(snapshot, year, month)
            partition = self._verified_partition(reference)
            yield from (
                index.apply(row) for row in partition.read_code(code, start, end, snapshot_sequence=reference.sequence)
            )

    def iter_training_rows(
        self,
        snapshot: HistorySnapshot,
        calendar_dates: tuple[date, ...],
        codes: Collection[str],
        progress: Callable[[int], None] | None = None,
        *,
        industry_snapshot: CurrentIndustrySnapshot | None,
    ) -> Generator[HistoryTrainingRow, None, None]:
        """Trust the published snapshot and stream its narrow training projection."""

        dates = tuple(calendar_dates)
        allowed_codes = _training_codes(codes)
        expected_months = _training_months(snapshot, dates)
        allowed_dates = frozenset(dates)
        reference_index = self.reference_index(snapshot)
        processed_rows = 0
        selected = tuple(item for item in snapshot.partitions if _reference_month(item) in expected_months)
        for position, reference in enumerate(selected):
            path = reference.relative_path
            previous = self._file_verifications.get(path)
            partition = self._published_partition(reference)
            completed_month = False
            try:
                # First verification already reads the file sequentially. A later
                # scan reuses that proof after the previous scan released its pages.
                if (
                    self._prefetch_training_file is not None
                    and previous is not None and self._file_verifications[path] is previous
                    and (position == 0 or selected[position - 1].relative_path != path)
                    and position + 1 < len(selected) and selected[position + 1].relative_path == path
                ):
                    self._prefetch_training_file(self._root / path)
                with closing(
                    cast(
                        Generator[HistoryTrainingRow, None, None],
                        partition.iter_training_rows(dates[0], dates[-1], snapshot_sequence=reference.sequence),
                    )
                ) as rows:
                    for row in rows:
                        if (row.code not in allowed_codes or not reference_index.eligible(row.code)
                                or not dates[0] <= row.trade_date <= dates[-1]):
                            continue
                        processed_rows += 1
                        if row.trade_date not in allowed_dates:
                            raise HistorySnapshotReadError("history training row is outside the published calendar")
                        yield row if industry_snapshot is None else _with_training_industry(row, industry_snapshot)
                        if progress is not None and processed_rows % 512 == 0:
                            progress(processed_rows)
                completed_month = True
            except InterruptedError:
                raise
            except (HistoryPricePartitionError, OSError, ValueError) as exc:
                raise HistorySnapshotReadError("history training partition read failed") from exc
            finally:
                # Several logical months share one annual file. Releasing its
                # pages after each month forces the next month to reload them.
                if (
                    not completed_month
                    or position + 1 == len(selected)
                    or selected[position + 1].relative_path != reference.relative_path
                ):
                    partition.release_read_pages()
        if progress is not None:
            progress(processed_rows)

    def _reference(
        self,
        snapshot: HistorySnapshot,
        year: int,
        month: int,
    ) -> HistorySnapshotPartition:
        matches = tuple(item for item in snapshot.partitions if _reference_month(item) == (year, month))
        if len(matches) != 1:
            raise HistorySnapshotReadError("history snapshot month is missing")
        return matches[0]

    def _verified_partition(
        self,
        reference: HistorySnapshotPartition,
        progress: Callable[[int, int, HistoryPartitionVerificationPhase], None] | None = None,
    ) -> HistoryPricePartition:
        return self._partition_with_trust(
            reference,
            progress,
        )

    def _partition_with_trust(
        self,
        reference: HistorySnapshotPartition,
        progress: Callable[[int, int, HistoryPartitionVerificationPhase], None] | None,
        *,
        check: Callable[[], None] | None = None,
    ) -> HistoryPricePartition:
        if check is not None:
            check()
        path = self._root / reference.relative_path
        with self._verification_lock:
            try:
                previous = self._file_verifications.get(reference.relative_path)
                identity = VerifySQLiteFile(
                    path,
                    sqlite_policy=self._sqlite_policy,
                    previous=previous,
                    check=check,
                    verification_cache=self._verification_cache,
                )
                self._file_verifications[reference.relative_path] = identity
                existing = self._verified.get((reference.relative_path, reference.calendar_month))
                if (
                    existing is not None
                    and existing.reference == reference
                    and existing.identity == identity
                ):
                    return existing.partition
                self._verified.pop((reference.relative_path, reference.calendar_month), None)
                if progress is not None and identity is not previous:
                    size = identity.fingerprint.database_size + identity.fingerprint.wal_size
                    progress(size, size, "hash")
            except (HistorySnapshotReadError, HistoryPricePartitionError, OSError, SqlitePublicationError) as exc:
                self._file_verifications.pop(reference.relative_path, None)
                self._verified.pop((reference.relative_path, reference.calendar_month), None)
                if isinstance(exc, HistorySnapshotReadError):
                    raise
                raise HistorySnapshotReadError("history snapshot partition verification failed") from exc
            year, month = _reference_month(reference)
            partition = HistoryPricePartition(path, year, month, sqlite_policy=self._sqlite_policy)
            self._verified[(reference.relative_path, reference.calendar_month)] = _VerifiedPartition(
                reference, identity, partition
            )
            return partition

    def _published_partition(
        self, reference: HistorySnapshotPartition, *, check: Callable[[], None] | None = None,
    ) -> HistoryPricePartition:
        """Use the same file-level boundary for published streaming consumers."""
        return self._partition_with_trust(reference, None, check=check)


def _training_codes(codes: Collection[str]) -> frozenset[str]:
    selected = frozenset(codes)
    if not selected or any(_CODE.fullmatch(code) is None for code in selected):
        raise ValueError("history training universe is invalid")
    return selected


def _reference_month(reference: HistorySnapshotPartition) -> tuple[int, int]:
    return reference.calendar_year, reference.calendar_month


def _revision_identities(revisions: Iterator[HistoryRevision]) -> dict[tuple[date, str], str]:
    identities: dict[tuple[date, str], str] = {}
    for revision in revisions:
        key = (revision.trade_date, revision.code)
        if key in identities:
            raise HistorySnapshotReadError("history partition revision comparison contains duplicate rows")
        identities[key] = revision.revision_id
    return identities


def _partition_progress(
    progress: Callable[[int, int, int, int, int, HistoryPartitionVerificationPhase], None],
    current_partition: int,
    total_partitions: int,
) -> Callable[[int, int, HistoryPartitionVerificationPhase], None]:
    def report(completed_bytes: int, total_bytes: int, phase: HistoryPartitionVerificationPhase) -> None:
        progress(
            current_partition - 1,
            total_partitions,
            current_partition,
            completed_bytes,
            total_bytes,
            phase,
        )

    return report


__all__ = [
    "HistorySnapshotReadError",
    "HistoryPartitionRevisionComparison",
    "HistorySnapshotReader",
    "RouteHistoryMonths",
]
