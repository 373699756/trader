"""Isolated published daily bars for return forecasts and deferred settlement."""

from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.helpers.download.published_history import PublishHistoryFixture
from tests.helpers.download.qfq import DailyPriceCell
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.baostock_daily import BaoStockCalendar, BaoStockDailyCell, BaoStockSourceVersions
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import HistorySupplierContext
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.return_study import SignalCutoff
from trader.training.domain.evaluation.study_schedule import StudySplit
from trader.training.infra.research.return_history import PublishedReturnHistory
from trader.training.infra.research.study_history import StudyHistory
from trader.training.infra.research_settings import LoadResearchPlan

_ROOT = Path(__file__).resolve().parents[5]
_DATES = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(250))
_SPLIT = StudySplit(_DATES[22:23], _DATES[28:29], _DATES[34:35], _DATES[40:41])
_STOCKS = tuple(
    ListedSecurity(code, "样例", "main", date(2005, 1, 1), None, "fixture")
    for code in ("600001", "600002", "600003", "600004")
)


def _cell(code: str, index: int) -> BaoStockDailyCell:
    price = {41: 105.0, 42: 98.0, 44: 102.0, 45: 104.0}.get(index, 100.0)
    cell = DailyPriceCell(code, _DATES[index], price=price)
    assert cell.unadjusted is not None and cell.qfq is not None
    if index == 41 and code == "600002":
        return replace(
            cell, status="supplier_marked_suspended",
            unadjusted=replace(cell.unadjusted, volume=0, amount=0, trading_status="suspended"),
            qfq=replace(cell.qfq, volume=0, amount=0, trading_status="suspended"),
        )
    preclose = 101.0 if index == 41 and code == "600003" else 100.0
    if index == 23 and code == "600003":
        preclose = 94.0
    return replace(cell, unadjusted=replace(cell.unadjusted, preclose=preclose))


@pytest.fixture
def plan() -> ResearchExecutionPlan:
    return LoadResearchPlan(_ROOT / "config", _ROOT / "config" / "strategy.json")


@pytest.fixture
def source(tmp_path: Path) -> StudyHistory:
    context = HistorySupplierContext(
        BaoStockCalendar(_DATES), _STOCKS, BaoStockSourceVersions("1", "3.10", ()),
        st_evidence=tuple(HistoryStEvidence(stock.code, _DATES[0], "clear") for stock in _STOCKS),
    )
    # The fourth listed stock has no prices. The original ST checks predate all model signals.
    cells = tuple(_cell(stock.code, index) for index in range(47) for stock in _STOCKS[:3])
    PublishHistoryFixture(tmp_path / "history", context, cells, SignalCutoff(_DATES[-1]))
    return StudyHistory(tmp_path, sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False)


@pytest.mark.parametrize(("strategy", "horizon"), ((Strategy.TOMORROW, 1), (Strategy.D25, 5)))
def test_daily_proxy_reads_only_signal_bars_until_settlement(
    source: StudyHistory, plan: ResearchExecutionPlan, strategy: Strategy, horizon: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prices = Mock(wraps=source._read_prices)
    monkeypatch.setattr(source, "_read_prices", prices)
    target = PredictionTarget(strategy, 500 if strategy is Strategy.TOMORROW else 100)
    with PublishedReturnHistory(source, plan, target, _SPLIT, lookback=21) as history:
        with pytest.raises(ValueError, match="return_history_order_invalid"):
            history.snapshot(_DATES[40])
        for index in (22, 28, 34):
            training = history.snapshot(_DATES[index])
            assert training.daily_label_maturity == _DATES[index + horizon]
            assert training.labels_received_at is None
            assert training.day.rows[0].realized(strategy) == 0
            assert prices.call_args.args[0] == _DATES[index + horizon]
        with pytest.raises(ValueError, match="return_evaluation_not_ready"):
            history.evaluation_labels(target)
        blind = history.snapshot(_DATES[40])
        assert max(call.args[0] for call in prices.call_args_list) == _DATES[40]
        assert blind.daily_label_maturity is blind.labels_received_at is blind.quotes is None
        assert blind.st == blind.actions == blind.intraday_eligibility == blind.references == ()
        assert blind.day.qualification.reference_hash is None and blind.day.qualification.coverage.st_unknown == 4
        assert len(blind.day.rows) == 4 and not blind.day.rows[-1].eligible
        assert all(row.industry is None and not row.confirmed_suspended for row in blind.day.rows)
        assert all(row.tomorrow_return_pct is row.d25_return_pct is None for row in blind.day.rows)
        assert history.qualifications[-1].coverage.tomorrow_priced == 0
        assert history.tomorrow_raw_qfq_conflicts is None
        with pytest.raises(ValueError, match="return_evaluation_target_mismatch"):
            history.evaluation_labels(replace(target, threshold_bps=700))
        (day, outcomes), = history.evaluation_labels(target)
        assert day == _DATES[40] and len(outcomes) == 4
        assert max(call.args[0] for call in prices.call_args_list) == _DATES[40 + horizon]
        actual = tuple((row.hit, row.return_pct) for row in outcomes)
        if strategy is Strategy.TOMORROW:
            assert actual == ((True, 5.0), (False, None), (None, None), (None, None))
            # One conflict in fitting (raw hit only) and one in evaluation (adjusted hit only).
            assert history.tomorrow_raw_qfq_conflicts == 2
        else:
            assert actual == ((True, 1.0), (True, 1.0), (True, 1.0), (None, None))
            assert history.tomorrow_raw_qfq_conflicts is None
        assert history.qualifications[-1].coverage.tomorrow_priced == 2
        with pytest.raises(ValueError, match="return_evaluation_not_ready"):
            history.evaluation_labels(target)


def test_history_rejects_holdout_and_partition_overlap_before_opening_prices(
    source: StudyHistory, plan: ResearchExecutionPlan, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prices = Mock(wraps=source._read_prices)
    monkeypatch.setattr(source, "_read_prices", prices)
    target = PredictionTarget(Strategy.D25, 100)
    with pytest.raises(ValueError, match="outside_development_period"):
        PublishedReturnHistory(source, plan, target, replace(_SPLIT, evaluation=(_DATES[45],)), lookback=21)
    with pytest.raises(ValueError, match="return_split_invalid"):
        PublishedReturnHistory(source, plan, target, replace(_SPLIT, early=(_DATES[27],)), lookback=21)
    monkeypatch.setattr(source, "label_cutoff", _DATES[39])
    with pytest.raises(ValueError, match="return_labels_not_mature"):
        PublishedReturnHistory(source, plan, target, _SPLIT, lookback=21)
    prices.assert_not_called()


def _publish_st(root: Path, day: date, *, late: bool = False) -> None:
    reference = SQLiteReferenceIndex(root / "metadata/company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    cutoff = SignalCutoff(day)
    observed = PreparedFixture(cutoff - timedelta(minutes=1), _STOCKS, open_dates=_DATES)
    evidence = (HistoryStEvidence(_STOCKS[0].code, day, "ever_st"), *observed.st_evidence[1:])
    reference.publish(
        replace(observed, st_evidence=evidence), evidence, completion_clock=lambda: cutoff + timedelta(seconds=int(late)),
    )


def test_same_day_st_requires_timely_completion_and_cannot_change_at_settlement(
    tmp_path: Path, source: StudyHistory, plan: ResearchExecutionPlan,
) -> None:
    _publish_st(tmp_path, _DATES[22])
    _publish_st(tmp_path, _DATES[28], late=True)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    with PublishedReturnHistory(source, plan, target, _SPLIT, lookback=21) as history:
        first = history.snapshot(_DATES[22])
        assert first.st[0].status == "ever_st" and not first.day.rows[0].eligible
        late = history.snapshot(_DATES[28])
        assert late.st == () and late.day.rows[0].eligible
        history.snapshot(_DATES[34])
        history.snapshot(_DATES[40])
        _publish_st(tmp_path, _DATES[40])
        with pytest.raises(ValueError, match="study_daily_evidence_changed"):
            history.evaluation_labels(target)
        assert history.qualifications[-1].reference_hash is None
        assert history.tomorrow_raw_qfq_conflicts is None


def test_conflicts_follow_the_locked_threshold_and_exclude_ineligible_rows(
    tmp_path: Path, source: StudyHistory, plan: ResearchExecutionPlan,
) -> None:
    target = PredictionTarget(Strategy.TOMORROW, 400)
    # At 4%, the evaluation raw return of 105/101 - 1 is still below the threshold.
    # Exclude that stock on the fitting date only, where 100/94 - 1 would also conflict.
    day = _SPLIT.fitting[0]
    cutoff = SignalCutoff(day)
    observed = PreparedFixture(cutoff, _STOCKS, open_dates=_DATES)
    evidence = tuple(
        replace(item, status="ever_st") if item.code == "600003" else item for item in observed.st_evidence
    )
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reference.publish(replace(observed, st_evidence=evidence), evidence, completion_clock=lambda: cutoff)
    with PublishedReturnHistory(source, plan, target, _SPLIT, lookback=21) as history:
        for date_ in _SPLIT.dates:
            history.snapshot(date_)
        history.evaluation_labels(target)
        assert history.tomorrow_raw_qfq_conflicts == 1
    lower = replace(target, threshold_bps=300)
    with PublishedReturnHistory(source, plan, lower, _SPLIT, lookback=21) as history:
        for date_ in _SPLIT.dates:
            history.snapshot(date_)
        history.evaluation_labels(lower)
        assert history.tomorrow_raw_qfq_conflicts == 0


@pytest.mark.parametrize("reason", ("ever_st", "name_st", "unknown", "clear", "identity", "unmatched"))
def test_only_verified_same_day_st_can_justify_an_official_only_member(
    tmp_path: Path, source: StudyHistory, plan: ResearchExecutionPlan, reason: str,
) -> None:
    day = _SPLIT.fitting[0]
    cutoff = SignalCutoff(day)
    extra = replace(_STOCKS[-1], code="600005", name="*ST样例" if reason == "name_st" else "样例")
    # An unlisted future member is outside this date's official denominator.
    future = replace(extra, code="600006", listed_on=_DATES[40], name="样例")
    listed = (*_STOCKS, extra, future)
    if reason == "identity":
        listed = (replace(_STOCKS[0], listed_on=_DATES[1]), *_STOCKS[1:], extra, future)
    if reason == "unmatched":
        listed = (*_STOCKS[:-1], extra, future)
    observed = PreparedFixture(cutoff, listed, open_dates=_DATES)
    evidence = list(observed.st_evidence)
    evidence[0] = replace(evidence[0], status="unknown")
    if reason in ("ever_st", "identity", "unmatched"):
        evidence[-2] = replace(evidence[-2], status="ever_st")
    elif reason in ("name_st", "unknown"):
        evidence[-2] = replace(evidence[-2], status="unknown")
    reference = SQLiteReferenceIndex(tmp_path / "metadata/company_st.sqlite3", sqlite_policy=SQLitePolicyFixture())
    reference.publish(replace(observed, st_evidence=tuple(evidence)), tuple(evidence), completion_clock=lambda: cutoff)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    with PublishedReturnHistory(source, plan, target, _SPLIT, lookback=21) as history:
        if reason not in ("ever_st", "name_st"):
            with pytest.raises(ValueError, match="return_roster_conflict"):
                history.snapshot(day)
            return
        snapshot = history.snapshot(day)
        coverage = snapshot.day.qualification.coverage
        assert (coverage.official, coverage.matched, coverage.listed) == (5, 4, 4)
        assert tuple(item.code for item in snapshot.st) == tuple(stock.code for stock in _STOCKS)
        assert snapshot.st[0].status == "unknown" and snapshot.day.rows[0].eligible
        assert coverage.st_unknown == 1
        with pytest.raises(ValueError, match="return_roster_conflict"):
            replace(snapshot, daily_reference=None)
