"""A changed calendar must not substitute another close for a frozen prediction date."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.recommendation.runtime.published_input_preloader import BuildPublishedInputCache
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord
from tests.helpers.training.research.baseline_training import BaselineModelIdentity
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_codec import EncodeTime
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.ports.outcomes import OutcomeCalendarConflictError, OutcomeScanConflictError
from trader.recommendation.application.tomorrow_outcome_settlement import TomorrowOutcomeSettlementService
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    D25RecommendationOutcome,
    OutcomeTarget,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.research.company_replay_settlements import SettlementAuditReader

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_DAY = date(2026, 12, 31)
_NEXT = date(2027, 1, 4)
_D25 = (date(2027, 1, 5), date(2027, 1, 6), date(2027, 1, 7), date(2027, 1, 8))
_SETTLED = datetime(2027, 1, 8, 15, tzinfo=_SHANGHAI)
_QUALITY = ModelQuality(
    datetime(2026, 12, 15, 15, tzinfo=_SHANGHAI), date(2026, 12, 14), date(2026, 12, 11),
    ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
    date(2026, 11, 10), date(2026, 12, 10), 200, 0.14, 0.16, True,
)


def _published_closes(
    root: Path, codes: tuple[str, ...], sessions: tuple[date, ...], prices: tuple[float, ...],
) -> PublishedHistoryCache:
    context = HistorySupplierContext(
        BaoStockCalendar(sessions),
        tuple(ListedSecurity(
            code, "测试", "star" if code.startswith("688") else "main", date(2020, 1, 1), None, "fixture",
        ) for code in codes),
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, sessions[0], "unknown") for code in codes),
    )
    cells = []
    previous = 100.0
    for day, price in zip(sessions, prices, strict=True):
        for code in codes:
            cell = DailyPriceCell(code, day, price=price)
            assert cell.unadjusted is not None
            cells.append(replace(cell, unadjusted=replace(cell.unadjusted, preclose=previous)))
        previous = price
    at = datetime.combine(sessions[-1], _SETTLED.timetz())
    PublishHistoryFixture(root, context, tuple(cells), at)
    source = SQLitePublishedHistorySnapshot(root, sqlite_policy=SQLitePolicyFixture())
    return BuildPublishedInputCache(source, outcomes=source)


@pytest.mark.parametrize("profile", SCORING_PROFILE_IDS)
@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
def test_frozen_prediction_settles_once_from_two_published_year_partitions(
    tmp_path: Path, profile: ScoringProfileId, strategy: Strategy,
) -> None:
    policy = SQLitePolicyFixture()
    tomorrow = strategy is Strategy.TOMORROW
    target = PredictionTarget(strategy, 500 if tomorrow else 100)
    days = (_DAY, _NEXT, *_D25)
    record = BuildBaselineRecord(profile, target, _DAY, "a" * 64, (0.8,), _QUALITY)
    use = record.freeze.model_use
    assert use is not None
    dates = PredictionDates(strategy, _DAY, days)
    assert dates == ((_NEXT,) if tomorrow else _D25)
    record = replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=dates)))
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    freezes.commit(record)
    mature = datetime.combine(dates[-1], record.committed_at.timetz())
    sessions = days[:2] if tomorrow else days
    prices = (100.0, 95.0, 101.0, 101.0, 102.0, 100.0)
    market = _published_closes(tmp_path / "history", ("600001",), sessions, prices[:len(sessions)])
    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    service = TomorrowOutcomeSettlementService(market, index) if tomorrow else D25OutcomeSettlementService(market, index)
    assert service.settle(mature - timedelta(microseconds=1)).settled == 0
    assert service.settle(mature).settled == 1 and service.settle(mature).settled == 0
    history = freezes.load_history(strategy, _DAY)
    assert history is not None and history.record_bytes == CommittedRecordBytes(record)
    result, = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy).target_outcomes(history)
    assert result.label is (TargetOutcome.MISS if tomorrow else TargetOutcome.HIT)
    assert result.actual_return_pct == (-5.0 if tomorrow else 1.0)
    assert result.d25_returns_pct == (None if tomorrow else (1.0, 1.0, 2.0, 0.0))


def test_short_d25_calendar_preserves_both_due_lists_and_never_refills_frozen_dates(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    paths = DataPaths(tmp_path)
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    december = tuple(date(2026, 12, n) for n in (21, 22, 23, 24, 25, 28, 29, 30, 31))
    sessions = (*december, _NEXT, _D25[0])
    signal = december[5]
    codes = ("600001", "600002", "600003", "600004", "688005", "688006")
    prices = (100., 95., 102., 106., 100., 100., 105., 101., 99., 97., 95.)
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    # All four lists contain the same securities. Only the first two mature on December 28.
    windows = (
        (d25, december[0], december[2:6]), (tomorrow, december[4], (signal,)),
        (tomorrow, signal, (december[6],)), (d25, signal, ()),
    )
    originals = {}
    for profile in SCORING_PROFILE_IDS:
        freezes = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=policy)
        freezes.initialize()
        for strategy, day, expected in windows:
            record = BuildBaselineRecord(
                profile, targets.for_profile(profile, strategy), day, BaselineModelIdentity(profile, strategy),
                (0.9, 0.8, 0.7, 0.6, 0.5, 0.4), _QUALITY,
            )
            use = record.freeze.model_use
            dates = PredictionDates(strategy, day, december)
            assert use is not None and dates == expected
            record = replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=dates)))
            freezes.commit(record)
            originals[profile, strategy, day] = CommittedRecordBytes(record)

    for count, root, due in (
        (6, tmp_path / "dec28", (6, 6)), (7, tmp_path / "dec29", (6, 0)), (11, tmp_path, (0, 6)),
    ):
        market = _published_closes(root / "history", codes, sessions[:count], prices[:count])
        at = datetime.combine(sessions[count-1], _SETTLED.timetz())
        for profile in SCORING_PROFILE_IDS:
            freezes = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=policy)
            index = SQLiteOutcomeEvidenceIndex(
                paths.research(profile), freezes, sqlite_policy=policy,
                tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
            )
            services: tuple[TomorrowOutcomeSettlementService | D25OutcomeSettlementService, ...] = (
                TomorrowOutcomeSettlementService(market, index), D25OutcomeSettlementService(market, index),
            )
            for service, expected_count in zip(services, due, strict=True):
                assert service.settle(at - timedelta(microseconds=1)).settled == 0
                assert service.settle(at).settled == expected_count
                assert service.settle(at).settled == 0
            for strategy, day, expected in windows:
                frozen = freezes.load_history(strategy, day)
                assert frozen is not None and frozen.record_bytes == originals[profile, strategy, day]
                results = index.target_outcomes(frozen)
                actual_dates = expected or sessions[7:]
                assert len(results) == (6 if at.date() >= actual_dates[-1] else 0)
                assert all(row.evidence_dates == actual_dates for row in results)

    reader = SettlementAuditReader(tmp_path, sqlite_policy=policy, cancel_requested=lambda: False)
    audit = reader.read((december[0], december[4], signal), targets, evaluation_at=at)
    assert audit.checked_freezes == 16 and len(audit.seats) == 96
    for (strategy, day, expected), gain in zip(windows, (2., 0., 5., -2.), strict=True):
        seats = [seat for seat in audit.seats if seat.strategy == strategy and seat.trade_date == day]
        assert len(seats) == 24 and all(row.reason == "settled" and row.close_return_pct == gain for row in seats)
        assert all(row.prediction_dates == expected and row.calendar_dates == (expected or sessions[7:]) for row in seats)
        assert all(row.maturity_date == (expected[-1] if expected else None) for row in seats)


class _PublishedCloses:
    conflict = True

    def read_tomorrow_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime,
    ) -> tuple[TomorrowCloseEvidence, ...]:
        return tuple(TomorrowCloseEvidence(
            target.stock_code, _DAY, _D25[0] if self.conflict and target.stock_code == "600001" else _NEXT,
            "published", Decimal(100), Decimal(100), Decimal(106), False, Decimal(100), Decimal(106),
        ) for target in targets)

    def read_d25_close_evidence(
        self, targets: Sequence[OutcomeTarget], observed_at: datetime,
    ) -> tuple[D25CloseEvidence, ...]:
        # The last session still matches. A check of maturity alone must not admit the wrong D+2.
        wrong = (_NEXT, _D25[1], _D25[2], _D25[3])
        return tuple(D25CloseEvidence(
            target.stock_code, _DAY, wrong if self.conflict and target.stock_code == "600001" else _D25,
            "published", Decimal(100), Decimal(100), (Decimal(106),) * 4,
        ) for target in targets)


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("utc", (False, True))
def test_target_settlement_requires_last_close_on_write_read_and_retry(
    tmp_path: Path, strategy: Strategy, utc: bool,
) -> None:
    policy = SQLitePolicyFixture()
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    tomorrow = strategy is Strategy.TOMORROW
    target = PredictionTarget(strategy, 500 if tomorrow else 100)
    record = BuildBaselineRecord("v2", target, _DAY, "a" * 64, (0.8, 0.7, 0.6), _QUALITY)
    freezes.commit(record)
    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    market = _PublishedCloses()
    market.conflict = False
    close = _SETTLED.replace(day=4) if tomorrow else _SETTLED
    if utc:
        close = close.astimezone(timezone.utc)
    early = close - timedelta(microseconds=1)
    later = close + timedelta(minutes=5)

    def save(at: datetime, *, include_valid: bool = False) -> None:
        targets = tuple(OutcomeTarget(
            record.version, strategy, _DAY.isoformat(), code, 100, None, prediction_target=target.identity,
        ) for code in ("600001", "600002"))
        if tomorrow:
            inputs = market.read_tomorrow_close_evidence(targets, close)
            first = TomorrowRecommendationOutcome(targets[0], inputs[0], TargetOutcome.HIT, at)
            other = TomorrowRecommendationOutcome(targets[1], inputs[1], TargetOutcome.HIT, close)
            index.save_tomorrow_outcomes((first, other) if include_valid else (first,))
        else:
            prices = market.read_d25_close_evidence(targets, close)
            d25 = D25RecommendationOutcome(targets[0], prices[0], TargetOutcome.HIT, at)
            valid = D25RecommendationOutcome(targets[1], prices[1], TargetOutcome.HIT, close)
            index.save_d25_outcomes((d25, valid) if include_valid else (d25,))

    with pytest.raises(OutcomeCalendarConflictError):
        save(early, include_valid=True)
    assert [row.code for row in index.target_outcomes(record)] == ["600002"]
    save(close)
    save(later)
    assert len(index.target_outcomes(record)) == 2
    # Reproduce a pre-existing invalid time without changing the original price payload or digest.
    database = tmp_path / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        original = connection.run("SELECT settled_at FROM recommendation_outcomes WHERE code='600001'").require_one()
        assert original[0] == EncodeTime(close)
        connection.run("UPDATE recommendation_outcomes SET settled_at=? WHERE code='600001'", (EncodeTime(early),))
    with pytest.raises(OutcomeCalendarConflictError):
        save(later)
    with pytest.raises(OutcomeCalendarConflictError):
        index.target_outcomes(record)
    with pytest.raises(OutcomeCalendarConflictError):
        index.summaries(strategy)
    service = TomorrowOutcomeSettlementService(market, index) if tomorrow else D25OutcomeSettlementService(market, index)
    with pytest.raises(OutcomeScanConflictError):
        service.settle(later)
    with SQLiteSession(database, sqlite_policy=policy) as connection:
        rows = connection.run("SELECT code, settled_at FROM recommendation_outcomes ORDER BY code").fetchall()
        assert [tuple(row) for row in rows] == [
            ("600001", EncodeTime(early)), ("600002", EncodeTime(close)), ("600003", EncodeTime(later)),
        ]


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("scenario", ("new", "persisted", "empty_window"))
def test_settlement_calendar_conflict_isolated_from_other_seats(
    tmp_path: Path, strategy: Strategy, scenario: str,
) -> None:
    policy = SQLitePolicyFixture()
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    record = BuildBaselineRecord("v2", target, _DAY, "a" * 64, (0.8, 0.7), _QUALITY)
    use = record.freeze.model_use
    assert use is not None
    if scenario != "empty_window":
        dates = (_NEXT,) if strategy is Strategy.TOMORROW else _D25
        record = replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=dates)))
    freezes.commit(record)
    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    market = _PublishedCloses()
    service = (
        TomorrowOutcomeSettlementService(market, index)
        if strategy is Strategy.TOMORROW else D25OutcomeSettlementService(market, index)
    )
    if scenario == "persisted":
        # Recreate independently valid evidence that was written without checking the frozen window.
        old = OutcomeTarget(record.version, strategy, _DAY.isoformat(), "600001", 100, None, prediction_target=target.identity)
        if strategy is Strategy.TOMORROW:
            tomorrow, = market.read_tomorrow_close_evidence((old,), _SETTLED)
            index.save_tomorrow_outcomes((TomorrowRecommendationOutcome(old, tomorrow, TargetOutcome.HIT, _SETTLED),))
        else:
            d25, = market.read_d25_close_evidence((old,), _SETTLED)
            index.save_d25_outcomes((D25RecommendationOutcome(old, d25, TargetOutcome.HIT, _SETTLED),))
        with pytest.raises(OutcomeScanConflictError):
            service.settle(_SETTLED)
        assert index.inspect_status(tmp_path, sqlite_policy=policy).complete_outcomes == 2
        history = freezes.load_history(strategy, _DAY)
        assert history is not None and history.record_bytes == CommittedRecordBytes(record)
        with pytest.raises(OutcomeCalendarConflictError):
            index.target_outcomes(history)
        with pytest.raises(OutcomeCalendarConflictError):
            index.summaries(strategy)
        return
    if scenario == "new":
        with pytest.raises(OutcomeCalendarConflictError):
            service.settle(_SETTLED)
        assert [item.code for item in index.target_outcomes(record)] == ["600002"]
        market.conflict = False
    assert service.settle(_SETTLED).settled == (1 if scenario == "new" else 2)
    assert {item.code for item in index.target_outcomes(record)} == {"600001", "600002"}
    history = freezes.load_history(strategy, _DAY)
    assert history is not None and history.record_bytes == CommittedRecordBytes(record)
