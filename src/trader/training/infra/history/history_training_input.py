"""Training input adapter for the stable-path monthly history archive."""

from __future__ import annotations

from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Literal

from trader.download.domain.baostock_daily import (
    BAOSTOCK_RESEARCH_IDENTITY,
    BaoStockCalendar,
)
from trader.download.domain.current_industry import CurrentIndustrySnapshot
from trader.download.domain.history_control import (
    HistorySecurityIdentity,
    HistorySnapshot,
)
from trader.download.domain.history_revision import HistoryTrainingRow
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.history_snapshot_inspection import (
    HistorySnapshotInspectionError,
    LoadPublishedHistorySnapshot,
    PublishedHistoryLoaderPort,
)
from trader.download.infra.history_snapshot_reader import (
    HistorySnapshotReader,
    HistorySnapshotReadError,
)
from trader.download.infra.price_columns import PublishedTrainingFields
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.daily_training_input import DailyFieldFailures, FrozenDailyInputDescriptor
from trader.training.domain.training_date_coverage import (
    PossibleTrainingSignalDates,
    TrainingDateCoverage,
    TrainingDateRequirement,
)
from trader.training.domain.training_input_identity import BuildTrainingInputHash


@dataclass(frozen=True)
class HistoryTrainingInputSnapshot:
    input_scope: Literal["complete_manifest"]
    snapshot_hash: str
    source_identity_hash: str
    calendar_hash: str
    source_cutoff: date
    label_cutoff: date
    calendar: BaoStockCalendar
    training_codes: tuple[str, ...]
    input_descriptor_hash: str
    listing_intervals: tuple[tuple[str, date, date | None], ...] = ()
    industry_snapshot: CurrentIndustrySnapshot = field(kw_only=True)

    def __post_init__(self) -> None:
        hashes = (
            self.snapshot_hash,
            self.source_identity_hash,
            self.calendar_hash,
            self.input_descriptor_hash,
        )
        dates = self.calendar.open_dates
        if (
            any(len(value) != 64 or any(character not in "0123456789abcdef" for character in value) for value in hashes)
            or not dates
            or self.source_cutoff != dates[-1]
            or self.label_cutoff not in dates
            or self.label_cutoff > self.source_cutoff
            or not self.training_codes
            or self.training_codes != tuple(sorted(set(self.training_codes)))
            or any(len(code) != 6 or not code.isdigit() for code in self.training_codes)
            or len({code for code, _, _ in self.listing_intervals}) != len(self.listing_intervals)
            or any(
                code not in self.training_codes or (end is not None and end < start)
                for code, start, end in self.listing_intervals
            )
        ):
            raise ValueError("history training input snapshot is invalid")
        if self.industry_snapshot.project(self.training_codes) != self.industry_snapshot:
            raise ValueError("training_industry_population_mismatch")

    @property
    def training_input_hash(self) -> str:
        return BuildTrainingInputHash(self.snapshot_hash, self.industry_snapshot.content_hash)

    def possible_signal_dates(
        self, *, history_sessions: int, history_excludes_signal: bool, maturity_sessions: int,
    ) -> tuple[date, ...]:
        return PossibleTrainingSignalDates(
            self.calendar.open_dates, self.source_cutoff,
            tuple(member.code for member in self.industry_snapshot.members), self.listing_intervals,
            history_sessions=history_sessions, history_excludes_signal=history_excludes_signal,
            maturity_sessions=maturity_sessions,
        )

    def date_upper_bounds(
        self, requirements: tuple[TrainingDateRequirement, ...], *, history_sessions: int, history_excludes_signal: bool,
    ) -> tuple[TrainingDateCoverage, ...]:
        return tuple(
            requirement.observe(possible, "metadata_upper_bound")
            for strategy, maturity in ((Strategy.TOMORROW, 1), (Strategy.D25, 5))
            for possible in (self.possible_signal_dates(
                history_sessions=history_sessions, history_excludes_signal=history_excludes_signal, maturity_sessions=maturity,
            ),)
            for requirement in requirements if requirement.strategy is strategy
        )

    @property
    def universe_count(self) -> int:
        return len(self.training_codes)


class HistoryTrainingInputError(RuntimeError):
    """The published history snapshot cannot be used as a complete input."""


class SQLiteHistoryTrainingInputSnapshot:
    """Provide the verified historical input shared by all four D25 training profiles."""

    def __init__(
        self,
        root: Path,
        current_snapshot: HistorySnapshot,
        calendar: BaoStockCalendar,
        universe: tuple[ListedSecurity, ...],
        descriptor: FrozenDailyInputDescriptor, *, industry_snapshot: CurrentIndustrySnapshot, sqlite_policy: SQLiteIoPolicy,
    ) -> None:
        self._sqlite_policy = sqlite_policy
        self._root = root
        self._published_snapshot = current_snapshot
        self._calendar = calendar
        self._universe = universe
        self._history = HistorySnapshotReader(root, sqlite_policy=self._sqlite_policy)
        self._codes = frozenset(item.code for item in universe)
        self._descriptor = descriptor
        self.snapshot = replace(
            _snapshot_for_training(current_snapshot, calendar, self._codes, descriptor, industry_snapshot.project(tuple(sorted(self._codes)))),
            listing_intervals=tuple((item.code, item.listed_on, item.delisted_on) for item in universe),
        )

    @classmethod
    def open(
        cls,
        root: Path,
        *,
        industry_snapshot: CurrentIndustrySnapshot,
        sqlite_policy: SQLiteIoPolicy,
        load_snapshot: PublishedHistoryLoaderPort = LoadPublishedHistorySnapshot,
    ) -> SQLiteHistoryTrainingInputSnapshot:
        try:
            state = load_snapshot(root, sqlite_policy=sqlite_policy)
        except HistorySnapshotInspectionError as exc:
            raise HistoryTrainingInputError("history_manifest_unavailable") from exc
        current_snapshot = state.snapshot
        calendar_identity = state.calendar
        universe_identity = state.universe
        calendar = BaoStockCalendar(calendar_identity.open_dates)
        universe = tuple(_security(item) for item in universe_identity.securities)
        descriptor = FrozenDailyInputDescriptor(
            manifest_hash=current_snapshot.content_hash,
            source_identity=BAOSTOCK_RESEARCH_IDENTITY,
            source_cutoff=current_snapshot.data_cutoff,
            requested_sessions=len(calendar.open_dates),
            primary_key=("code", "trade_date"),
            fields=PublishedTrainingFields(),
            raw_qfq_layout="same_row",
            row_hash_algorithm="sha256",
            frozen=True,
            production_authority=False,
        )
        failures = DailyFieldFailures(descriptor.fields)
        if failures:
            raise HistoryTrainingInputError(failures[0])
        return cls(root, current_snapshot, calendar, universe, descriptor,
                   industry_snapshot=industry_snapshot, sqlite_policy=sqlite_policy)

    @property
    def published_snapshot(self) -> HistorySnapshot:
        return self._published_snapshot

    @property
    def history_root(self) -> Path:
        return self._root

    def describe_frozen_daily_input(self) -> FrozenDailyInputDescriptor:
        return self._descriptor

    def training_row_upper_bound(self, allowed_dates: frozenset[date]) -> int:
        if not allowed_dates:
            return 0
        try:
            return self._history.row_count_upper_bound(
                min(allowed_dates),
                max(allowed_dates),
                self._published_snapshot,
            )
        except (HistorySnapshotReadError, OSError, ValueError) as exc:
            raise HistoryTrainingInputError("history_snapshot_unavailable") from exc

    def industry_sample_upper_bounds(
        self, allowed_dates: frozenset[date], required_sessions: int, anchors: frozenset[date]
    ) -> tuple[tuple[str, int], ...]:
        dates = tuple(day for day in self._calendar.open_dates if day in allowed_dates)
        if frozenset(dates) != allowed_dates or required_sessions < 1:
            raise HistoryTrainingInputError("history_training_dates_invalid")
        counts: dict[str, int] = {}
        for security in self._universe:
            member = self.snapshot.industry_snapshot.member(security.code)
            if member is None:
                continue
            possible = tuple(day for day in dates if day >= security.listed_on and (
                security.delisted_on is None or day < security.delisted_on
            ))
            industry = member.reference.industry_id
            counts[industry] = counts.get(industry, 0) + sum(day in anchors for day in possible[required_sessions - 1:])
        return tuple(sorted(counts.items()))

    def has_industry_window(
        self, allowed_dates: frozenset[date], required_sessions: int, *, anchor_dates: frozenset[date] | None = None
    ) -> bool:
        dates = tuple(day for day in self._calendar.open_dates if day in allowed_dates)
        if not dates or frozenset(dates) != allowed_dates:
            raise HistoryTrainingInputError("history_training_dates_invalid")
        anchors = allowed_dates if anchor_dates is None else anchor_dates
        return any(count > 0 for _industry, count in self.industry_sample_upper_bounds(
            allowed_dates, required_sessions, anchors,
        ))

    def iter_training_rows(
        self,
        allowed_dates: frozenset[date],
        progress: Callable[[int], None] | None = None,
    ) -> Generator[HistoryTrainingRow, None, None]:
        dates = tuple(day for day in self._calendar.open_dates if day in allowed_dates)
        if not dates or frozenset(dates) != allowed_dates:
            raise HistoryTrainingInputError("history_training_dates_invalid")
        try:
            yield from self._history.iter_training_rows(
                self._published_snapshot,
                dates,
                self._codes,
                progress,
                industry_snapshot=self.snapshot.industry_snapshot,
            )
        except (HistorySnapshotReadError, OSError, ValueError) as exc:
            raise HistoryTrainingInputError("history_snapshot_unavailable") from exc


def _security(value: HistorySecurityIdentity) -> ListedSecurity:
    return ListedSecurity(
        value.code,
        value.name,
        value.board,
        value.listed_on,
        value.delisted_on,
        "history-control",
    )


def _snapshot_for_training(
    current_snapshot: HistorySnapshot,
    calendar: BaoStockCalendar,
    codes: frozenset[str],
    descriptor: FrozenDailyInputDescriptor,
    industry_snapshot: CurrentIndustrySnapshot,
) -> HistoryTrainingInputSnapshot:
    return HistoryTrainingInputSnapshot(
        "complete_manifest",
        current_snapshot.content_hash,
        current_snapshot.source_identity_hash,
        calendar.content_hash,
        current_snapshot.data_cutoff,
        current_snapshot.label_cutoff,
        calendar,
        tuple(sorted(codes)),
        descriptor.content_hash,
        industry_snapshot=industry_snapshot,
    )


__all__ = [
    "HistoryTrainingInputError",
    "HistoryTrainingInputSnapshot",
    "SQLiteHistoryTrainingInputSnapshot",
]
