"""Write current profile freezes and project immutable Tomorrow history."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from trader.recommendation.application.ports.freeze_records import (
    FreezeRecordConflictError,
    FreezeRecordRecoverySummary,
    FreezeRecordUnavailableError,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.persistence.freeze_records import (
    LoadSettlementRecord,
    OwnedFreeze,
    RequireFreezeOwner,
    SQLiteFreezeRecords,
)


@dataclass(frozen=True, slots=True)
class StrategyFreezeRecords:
    profile_records: SQLiteFreezeRecords
    shared_history: SQLiteFreezeRecords
    grouped_tomorrow: SQLiteFreezeRecords
    profile: ScoringProfileId
    target: PredictionTarget
    owns_legacy_settlement: bool = False

    def __post_init__(self) -> None:
        if self.target.strategy is not Strategy.TOMORROW or self.profile not in SCORING_PROFILE_IDS:
            raise ValueError("Tomorrow profile target is invalid")

    def initialize(self) -> None:
        self.profile_records.initialize()

    def commit(self, record: CommittedFreezeRecord) -> None:
        RequireFreezeOwner(record, self.profile)
        if record.strategy is Strategy.TOMORROW:
            if ("prediction_target", self.target.identity) not in record.freeze.input_versions:
                raise FreezeRecordUnavailableError("Tomorrow record does not belong to this profile")
            if (
                OwnedFreeze(self.shared_history.load_history(Strategy.TOMORROW, record.trade_date), "shared") is not None
                or self.grouped_tomorrow.load_tomorrow_history(self.profile, record.trade_date) is not None
            ):
                raise FreezeRecordConflictError("a historical Tomorrow result is already frozen for that day")
        self.profile_records.commit(record)

    def load(self, strategy: Strategy, trade_date: date) -> CommittedFreezeRecord | None:
        if strategy is Strategy.TOMORROW:
            shared = OwnedFreeze(self.shared_history.load(strategy, trade_date), "shared")
            if shared is not None:
                return shared
        profile = OwnedFreeze(self.profile_records.load(strategy, trade_date), self.profile)
        if strategy is Strategy.TOMORROW and profile is None:
            return self.grouped_tomorrow.load_tomorrow_profile(self.profile, trade_date)
        return profile

    def load_history(self, strategy: Strategy, trade_date: date) -> HistoricalFreezeRecord | None:
        if strategy is Strategy.TOMORROW:
            shared = OwnedFreeze(self.shared_history.load_history(strategy, trade_date), "shared")
            if shared is not None:
                return shared
        profile = OwnedFreeze(self.profile_records.load_history(strategy, trade_date), self.profile)
        if strategy is Strategy.TOMORROW and profile is None:
            return self.grouped_tomorrow.load_tomorrow_history(self.profile, trade_date)
        return profile

    def list_dates(
        self, strategy: Strategy, *, limit: int = 31, year: int | None = None, month: int | None = None
    ) -> tuple[date, ...]:
        dates = self.profile_records.list_dates(
            strategy, limit=limit, year=year, month=month, owner_profile=self.profile,
        )
        if strategy is not Strategy.TOMORROW:
            return dates
        shared = self.shared_history.list_dates(strategy, limit=limit, year=year, month=month, owner_profile="shared")
        grouped = self.grouped_tomorrow.list_tomorrow_profile_dates(self.profile, limit=limit, year=year, month=month)
        combined = tuple(sorted({*dates, *shared, *grouped}, reverse=True))
        return combined if year is not None else combined[:limit]

    def list_settlement_dates(
        self, strategy: Strategy, *, after: date | None, limit: int
    ) -> tuple[date, ...]:
        profile = self.profile_records.list_settlement_dates(strategy, after=after, limit=limit, owner_profile=self.profile)
        if strategy is not Strategy.TOMORROW or not self.owns_legacy_settlement:
            return profile
        grouped = self.grouped_tomorrow.list_settlement_dates(strategy, after=after, limit=limit, owner_profile="shared")
        shared = self.shared_history.list_settlement_dates(strategy, after=after, limit=limit, owner_profile="shared")
        return tuple(sorted({*profile, *grouped, *shared}))[:limit]

    def recent_history_hashes(self, strategy: Strategy, *, limit: int) -> tuple[tuple[date, bytes], ...]:
        profile = self.profile_records.recent_history_hashes(strategy, limit=limit, owner_profile=self.profile)
        if strategy is not Strategy.TOMORROW:
            return profile
        grouped = self.grouped_tomorrow.recent_history_hashes(strategy, limit=limit, grouped_profile=self.profile)
        shared = self.shared_history.recent_history_hashes(strategy, limit=limit, owner_profile="shared")
        # Preserve the same precedence as load_history when sources overlap.
        by_date = dict((*grouped, *profile, *shared))
        return tuple(sorted(by_date.items(), reverse=True)[:limit])

    def tomorrow_settlement_records(self, trade_date: date) -> tuple[CommittedFreezeRecord, ...]:
        record = LoadSettlementRecord(self.profile_records, Strategy.TOMORROW, trade_date, owner_profile=self.profile)
        records = () if record is None else (record,)
        if not self.owns_legacy_settlement:
            return records
        shared = LoadSettlementRecord(self.shared_history, Strategy.TOMORROW, trade_date, owner_profile="shared")
        return records + (() if shared is None else (shared,)) + self.grouped_tomorrow.tomorrow_records(trade_date)

    def recover(self) -> FreezeRecordRecoverySummary:
        return self.profile_records.recover()
