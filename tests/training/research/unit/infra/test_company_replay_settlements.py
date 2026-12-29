"""Only mature formal records contribute to a settlement audit of an isolated copy."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord, WriteBaselineFreeze
from tests.helpers.training.research.baseline_training import BaselineModelIdentity
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.sqlite_codec import EncodeTime
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.ports.outcomes import OutcomeCalendarConflictError
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    D25RecommendationOutcome,
    OutcomeTarget,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.entrypoints.research_evidence_projection import ProjectEvidenceResult
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader
from trader.training.infra.research.company_replay_settlements import SettlementAuditReader

_AT = datetime(2026, 12, 25, 15, tzinfo=ZoneInfo("Asia/Shanghai"))
_DAY = _AT.date()
_BEFORE = _DAY - timedelta(days=1)
_NEXT = date(2026, 12, 28)
_QUALITY = ModelQuality(
    _AT - timedelta(days=10), date(2026, 12, 14), date(2026, 12, 11),
    ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
    date(2026, 11, 10), date(2026, 12, 10), 200, 0.14, 0.16, True,
)


def _publish(root: Path, dates: tuple[date, ...] = (_BEFORE, _DAY)) -> str:
    codes = ("600001", "600002", "600003", "600004")
    context = HistorySupplierContext(
        BaoStockCalendar(dates),
        tuple(ListedSecurity(code, "测试", "main", date(2012, 1, 1), None, "fixture") for code in codes),
        BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(code, dates[0], "unknown") for code in codes),
    )
    cells = tuple(
        DailyPriceCell(code, day, price=99.99 if day == _BEFORE and code in codes[:2] else 100.0)
        for day in dates for code in codes if (code, day) != ("600003", _BEFORE)
    )
    return PublishHistoryFixture(root / "history", context, cells, datetime.combine(dates[-1], _AT.timetz())).content_hash


def _reader(root: Path) -> SettlementAuditReader:
    return SettlementAuditReader(root, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)


def test_mature_records_stay_settled_even_when_the_current_signal_price_differs(tmp_path: Path) -> None:
    identity = _publish(tmp_path)
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    WriteBaselineFreeze(
        tmp_path, "v1", Strategy.TOMORROW, _BEFORE, probabilities=(0.9, 0.8, 0.7, 0.6),
        outcomes=(TargetOutcome.HIT, TargetOutcome.PENDING, TargetOutcome.PENDING, TargetOutcome.PENDING),
        quality=_QUALITY,
    )
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}
    audit = _reader(tmp_path).read((_BEFORE,), targets, evaluation_at=_AT)
    assert audit.source_identity == identity and audit.data_cutoff == _DAY
    assert audit.checked_freezes == 1 and len(audit.rejected) == 7
    assert ("v1", Strategy.D25, _BEFORE, "freeze_missing") in audit.rejected
    assert [(seat.code, seat.reason) for seat in audit.seats] == [
        ("600001", "settled"), ("600002", "raw_close_conflict"),
        ("600003", "raw_close_missing"), ("600004", "outcome_missing"),
    ]
    assert audit.seats[1].frozen_price == 100 and audit.seats[1].raw_close == 99.99
    assert audit.seats[2].raw_close is None
    report, status = ProjectEvidenceResult(audit, include_details=False)
    assert status == 1 and report["pending"] == 3 and report["seat_count"] == 4
    assert audit.seats[0].hit is True and audit.seats[0].close_return_pct is not None
    assert audit.seats[0].rank == 1 and audit.seats[0].target_probability == 0.9
    assert all(item.hit is None and item.close_return_pct is None for item in audit.seats[1:])
    assert all(seat.prediction_dates == () and seat.maturity_date is None for seat in audit.seats)
    assert all(seat.calendar_dates == (_DAY,) for seat in audit.seats)
    assert originals == {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}


def test_extended_calendar_never_overwrites_a_freeze_or_opens_immature_outcomes(tmp_path: Path) -> None:
    _publish(tmp_path)
    policy = SQLitePolicyFixture()
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=policy)
    previous = reference.read()
    assert previous is not None
    reference.publish(replace(previous, open_dates=(_BEFORE, _DAY, _NEXT)), previous.st_evidence)
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        WriteBaselineFreeze(
            tmp_path, "v1", strategy, _DAY, probabilities=(0.9,), outcomes=(TargetOutcome.PENDING,), quality=_QUALITY,
        )
    # Another profile has a conflicting saved next session. Its date must remain visible.
    record = BuildBaselineRecord(
        "v2", targets.for_profile("v2", Strategy.TOMORROW), _DAY,
        BaselineModelIdentity("v2", Strategy.TOMORROW), (0.9,), _QUALITY,
    )
    use = record.freeze.model_use
    assert use is not None
    wrong = _NEXT + timedelta(days=1)
    database = SQLiteFreezeRecords(tmp_path / "recommendation/v2/freeze.sqlite3", sqlite_policy=policy)
    database.initialize()
    database.commit(replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=(wrong,)))))
    before_close = _AT + timedelta(days=3, microseconds=-1)
    with patch.object(BaselineFreezeReader, "read_outcomes", side_effect=AssertionError("opened an unproven outcome")):
        result = _reader(tmp_path).read((_DAY,), targets, evaluation_at=before_close)
    tomorrow, d25, mismatch = result.seats
    assert tomorrow.reason == "not_mature" and tomorrow.calendar_dates == (_NEXT,)
    assert all(seat.hit is None and seat.close_return_pct is None for seat in result.seats)
    assert tomorrow.prediction_dates == () and tomorrow.maturity_date is None
    assert d25.reason == "calendar_missing" and d25.calendar_dates == ()
    assert mismatch.reason == "calendar_mismatch" and mismatch.maturity_date == wrong
    assert mismatch.prediction_dates == (wrong,) and mismatch.calendar_dates == (_NEXT,)
    mature = _reader(tmp_path).read((_DAY,), targets, evaluation_at=before_close + timedelta(microseconds=1))
    assert mature.seats[0].reason == "history_not_published"
    assert mature.seats[0].maturity_date is None


@pytest.mark.parametrize("short_history", (False, True))
@pytest.mark.parametrize("change", ("signal", "next", "exits", "different_next", "short_tail", "outside_window"))
def test_calendar_overlap_includes_the_signal_and_the_skipped_d25_session(
    tmp_path: Path, short_history: bool, change: str,
) -> None:
    days = tuple(date(2026, 12, n) for n in (17, 18, 21, 23, 24, 25, 28, 29))
    altered = {
        "signal": (17, 21, 23, 24, 25, 28, 29),
        "next": (17, 18, 23, 24, 25, 28),
        "exits": (17, 18, 21, 25, 28, 29),
        "different_next": (17, 18, 22, 23, 24, 25, 28, 29),
        "short_tail": (17, 18, 21, 23, 24),
        "outside_window": (16, 18, 21, 23, 24, 25, 28, 30),
    }
    other = tuple(date(2026, 12, n) for n in altered[change])
    history, current = (other, days) if short_history else (days, other)
    _publish(tmp_path, history)
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    previous = reference.read()
    assert previous is not None
    # A later observation may change the calendar. The original History publication stays bound to its own.
    evidence = tuple(replace(item, checked_on=days[1]) for item in previous.st_evidence)
    reference.merge_st(evidence, previous.st_evidence)
    refreshed = replace(
        previous, open_dates=current, checked_at=datetime.combine(days[1], _AT.timetz()), st_evidence=evidence,
    )
    reference.publish(refreshed, evidence)
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    WriteBaselineFreeze(
        tmp_path, "v1", Strategy.D25, days[1], probabilities=(0.9,), outcomes=(TargetOutcome.PENDING,), quality=_QUALITY,
    )
    with patch.object(BaselineFreezeReader, "read_outcomes", autospec=True, side_effect=BaselineFreezeReader.read_outcomes) as read:
        audit = _reader(tmp_path).read((days[1],), targets, evaluation_at=_AT.replace(day=31))
    seat, = audit.seats
    if change in ("short_tail", "outside_window"):
        read.assert_called_once()
        assert seat.reason == ("history_not_published" if change == "short_tail" and short_history else "outcome_missing")
    else:
        read.assert_not_called()
        assert seat.reason == "calendar_mismatch"
    assert seat.hit is None and seat.close_return_pct is None


@pytest.mark.parametrize("strategy", (Strategy.TOMORROW, Strategy.D25))
@pytest.mark.parametrize("saved_window", (True, False))
def test_audit_checks_each_receipt_against_independent_sessions_and_cutoff(
    tmp_path: Path, strategy: Strategy, saved_window: bool,
) -> None:
    days = tuple(date(2026, 12, n) for n in (21, 22, 23, 24, 25, 28))
    shifted = date(2026, 12, 26)
    close = datetime.combine(_NEXT, _AT.timetz())
    codes = ("600001", "600002", "600003", "600004", "688005", "688006")
    tomorrow = strategy is Strategy.TOMORROW
    signal = _DAY if tomorrow else days[0]

    def publish(root: Path, sessions: tuple[date, ...]) -> str:
        context = HistorySupplierContext(
            BaoStockCalendar(sessions),
            tuple(ListedSecurity(
                code, "测试", "star" if code.startswith("688") else "main", date(2012, 1, 1), None, "fixture",
            ) for code in codes),
            BaoStockSourceVersions("1", "3.10", ()),
            st_evidence=tuple(HistoryStEvidence(code, signal, "unknown") for code in codes),
        )
        cells = tuple(
            DailyPriceCell(code, day, price=106.0 if day > signal else 100.0) for code in codes for day in sessions
        )
        return PublishHistoryFixture(root / "history", context, cells, close).content_hash

    current = publish(tmp_path, days)
    previous = publish(tmp_path / "other", (*days[:5], shifted) if tomorrow else (*days[:4], shifted, _NEXT))
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    target = targets.for_profile("v1", strategy)
    record = BuildBaselineRecord(
        "v1", target, signal, BaselineModelIdentity("v1", strategy), (0.9, 0.8, 0.7, 0.6, 0.5, 0.4), _QUALITY,
    )
    expected = (_NEXT,) if tomorrow else days[2:]
    if saved_window:
        use = record.freeze.model_use
        assert use is not None
        record = replace(record, freeze=replace(record.freeze, model_use=replace(use, prediction_dates=expected)))
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "recommendation/v1/freeze.sqlite3", sqlite_policy=policy)
    records.initialize()
    records.commit(record)
    index = SQLiteOutcomeEvidenceIndex(
        tmp_path / "research/v1", records, sqlite_policy=policy,
        tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
    )
    # Two mismatches, one timely result, one later receipt, one damaged timestamp and one missing result.
    for rank, code in enumerate(codes[:-1]):
        seat = OutcomeTarget(record.version, strategy, signal.isoformat(), code, 100, None, prediction_target=target.identity)
        publication = previous if rank == 1 else current
        at = close + timedelta(microseconds=int(rank == 3))
        if tomorrow:
            quote = TomorrowCloseEvidence(
                code, signal, shifted if rank < 2 else _NEXT, publication, Decimal(100), Decimal(100), Decimal(106), False,
            )
            index.save_tomorrow_outcomes((TomorrowRecommendationOutcome(seat, quote, TargetOutcome.HIT, at),))
        else:
            # The last exit is correct even in the two mismatched rows.
            dates = (days[2], days[3], shifted if rank < 2 else _DAY, _NEXT)
            prices = D25CloseEvidence(code, signal, dates, publication, Decimal(100), Decimal(100), (Decimal(106),) * 4)
            index.save_d25_outcomes((D25RecommendationOutcome(seat, prices, TargetOutcome.HIT, at),))
    database = tmp_path / "research" / ("tomorrow" if tomorrow else "v1") / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        connection.run(
            "UPDATE recommendation_outcomes SET settled_at=? WHERE code='688005'",
            (EncodeTime(close - timedelta(microseconds=1)),),
        )
    with pytest.raises(OutcomeCalendarConflictError):
        index.target_outcomes(record)
    originals = {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}
    reader = _reader(tmp_path)
    audit = reader.read((signal,), targets, evaluation_at=close.astimezone(timezone.utc))
    assert [seat.reason for seat in audit.seats] == [
        "calendar_mismatch", "calendar_mismatch", "settled", "outcome_missing", "calendar_mismatch", "outcome_missing",
    ]
    assert [(seat.hit, seat.close_return_pct) for seat in audit.seats] == [
        (None, None), (None, None), (True, 6.0), (None, None), (None, None), (None, None),
    ]
    assert all(seat.prediction_dates == (expected if saved_window else ()) for seat in audit.seats)
    assert all(seat.maturity_date == (_NEXT if saved_window else None) for seat in audit.seats)
    later = reader.read((signal,), targets, evaluation_at=close + timedelta(microseconds=1))
    assert later.seats[3].reason == "settled" and later.seats[3].hit
    assert later.seats[:3] == audit.seats[:3] and later.seats[4:] == audit.seats[4:]
    assert originals == {path: path.read_bytes() for path in tmp_path.rglob("*.sqlite3")}
    # A corrupt payload must not be excused by the timestamp defect on the same row.
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        connection.run("UPDATE recommendation_outcomes SET record_bytes=x'00' WHERE code='688005'")
    with pytest.raises(ValueError, match="settlement_audit_evidence_unavailable"):
        reader.read((signal,), targets, evaluation_at=close)


def test_cancelled_request_never_touches_the_copy(tmp_path: Path) -> None:
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    reader = SettlementAuditReader(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: True)
    with pytest.raises(ResearchCancelledError):
        reader.read((_DAY,), targets, evaluation_at=_AT)
    assert not tuple(tmp_path.iterdir())
