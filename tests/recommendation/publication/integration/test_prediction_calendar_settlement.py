"""A changed calendar must not substitute another close for a frozen prediction date."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.recommendation.runtime.published_input_preloader import BuildPublishedInputCache
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.published_history_snapshot import SQLitePublishedHistorySnapshot
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.ports.outcomes import OutcomeCalendarConflictError, OutcomeScanConflictError
from trader.recommendation.application.tomorrow_outcome_settlement import TomorrowOutcomeSettlementService
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence, D25RecommendationOutcome, OutcomeTarget, TomorrowCloseEvidence, TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.model_use import PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration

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
    context = HistorySupplierContext(
        BaoStockCalendar(sessions), (ListedSecurity("600001", "测试", "main", date(2020, 1, 1), None, "fixture"),),
        BaoStockSourceVersions("1", "3.10", ()), st_evidence=(HistoryStEvidence("600001", _DAY, "unknown"),),
    )
    cells = []
    previous = 100.0
    prices = (100.0, 95.0, 101.0, 101.0, 102.0, 100.0)
    for day, price in zip(sessions, prices[:len(sessions)], strict=True):
        cell = DailyPriceCell("600001", day, price=price)
        assert cell.unadjusted is not None
        cells.append(replace(cell, unadjusted=replace(cell.unadjusted, preclose=previous)))
        previous = price
    root = tmp_path / "history"
    PublishHistoryFixture(root, context, tuple(cells), mature)
    source = SQLitePublishedHistorySnapshot(root, sqlite_policy=policy)
    market = BuildPublishedInputCache(source, outcomes=source)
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
