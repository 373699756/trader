from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.configuration import StrategySettingsFixture
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_source_records import (
    CompanyFinancialScoringObservation,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceRecordHash,
)
from trader.recommendation.domain.market.long_review import (
    EvaluateLongReview,
    LongPeerMultiples,
    LongReviewInput,
    WithPeerComparison,
)
from trader.recommendation.domain.market.research import FinancialReport, ResearchObservation
from trader.recommendation.domain.publication.long_groups import LongFilingEvidence, LongWatchItemDefinition

_AT = datetime(2026, 12, 30, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
_PERIOD = date(2026, 9, 30)
_PUBLISHED = _AT - timedelta(days=63)
_POLICY = StrategySettingsFixture().long_research
_REPORT = FinancialReport(_PERIOD, _PUBLISHED, 0.6, 7, 10, 10, 10, 12, 150, 120)
_FILING = LongFilingEvidence(
    _PERIOD, _PUBLISHED, _PUBLISHED, "issuer quarterly report", quarter_parent_profit=12,
    quarter_core_profit=8, cash_flow=5, debt_ratio_pct=70, previous_cash_flow=3, previous_debt_ratio_pct=72,
    quarter_revenue_growth_pct=3, quarter_core_growth_pct=5, prior_quarter_revenue_growth_pct=8,
    prior_quarter_core_growth_pct=10, positive_bases_confirmed=True,
)
_ITEM = LongWatchItemDefinition("600001", "甲", "材料", date(2026, 12, 27), 8.5, _FILING)
_OBSERVATION = ResearchObservation(
    financial=_REPORT, financial_history=(_REPORT,), financial_history_complete=True,
    announcements_available=True, corporate_risk_window_complete=True, snapshot_at=_AT,
    pledge_ratio_pct=9.99, pledge_checked_on=_AT.date(), unlock_ratio_pct=0.99,
)
_INPUT = LongReviewInput(_ITEM, _AT, _OBSERVATION, date(2026, 12, 29), 20.0, True, True, False, None)


def test_inclusive_boundaries_and_overlapping_tags_without_changing_anchors() -> None:
    review = EvaluateLongReview(_INPUT, _POLICY)
    assert review.status == "pass" and review.pe == 25 and review.pb == pytest.approx(20 / 7)
    assert review.tags == ("增长延续", "经营现金流改善", "负债率下降")
    assert any("曾 ST 未核实" in reason for reason in review.reasons)
    compared = WithPeerComparison(review, "材料", ((28, 2), (26, 4), (30, 5)))
    assert compared.tags == (*review.tags, "估值低于同业")
    assert (compared.peer_pe, compared.peer_pb, compared.peer_count) == (28, 4, 3)
    assert WithPeerComparison(review, "材料", ((25, 4),)).tags == review.tags
    assert _ITEM.selection_price == 8.5
    assert LongPeerMultiples("600001", _OBSERVATION, _AT, _PERIOD, 20, _POLICY) == (25, 20 / 7)
    assert LongPeerMultiples("600001", _OBSERVATION, _AT, date(2026, 6, 30), 20, _POLICY) is None


@pytest.mark.parametrize("inputs", [
    replace(_INPUT, excluded=True),
    replace(_INPUT, close_price=20.01),
    replace(_INPUT, observation=replace(_OBSERVATION, pledge_ratio_pct=10, unlock_ratio_pct=None)),
    replace(_INPUT, observation=replace(_OBSERVATION, unlock_ratio_pct=1, announcements_available=False)),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, cash_flow=0))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, debt_ratio_pct=70.01))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, quarter_core_profit=-1))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, quarter_parent_profit=0))),
])
def test_confirmed_failure_wins_even_if_another_source_is_pending(inputs: LongReviewInput) -> None:
    result = EvaluateLongReview(inputs, _POLICY)
    assert result.status == "fail" and result.tags == ()


@pytest.mark.parametrize("report", [
    replace(_REPORT, basic_eps=0.599), replace(_REPORT, book_value_per_share=6.6),
    replace(_REPORT, parent_net_profit=-1), replace(_REPORT, core_net_profit=0),
    replace(_REPORT, core_profit_growth_pct=9.99), replace(_REPORT, net_profit_growth_pct=-1),
    replace(_REPORT, revenue_growth_pct=9.99),
])
def test_loss_or_growth_or_valuation_failure(report: FinancialReport) -> None:
    observation = replace(_OBSERVATION, financial=report, financial_history=(report,))
    assert EvaluateLongReview(replace(_INPUT, observation=observation), _POLICY).status == "fail"


@pytest.mark.parametrize("filing", [None, replace(_FILING, positive_bases_confirmed=False)])
def test_growth_requires_verified_positive_bases_even_with_reported_rates(filing: LongFilingEvidence | None) -> None:
    report = replace(_REPORT, revenue_growth_pct=9, net_profit_growth_pct=-3, core_profit_growth_pct=0)
    observation = replace(_OBSERVATION, financial=report, financial_history=(report,))
    inputs = replace(_INPUT, observation=observation, item=replace(_ITEM, filing=filing))
    review = EvaluateLongReview(inputs, _POLICY)
    assert review.status == "pending" and not review.tags
    assert any("正基数待核" in reason for reason in review.reasons)
    assert not any("低于 10%" in reason for reason in review.reasons)
    assert EvaluateLongReview(replace(inputs, excluded=True), _POLICY).status == "fail"


@pytest.mark.parametrize(
    "report,filing",
    [
        (replace(_REPORT, revenue_growth_pct=9), replace(_FILING, revenue_growth_pct=10)),
        (replace(_REPORT, book_value_per_share=6.5), replace(_FILING, book_value_per_share=7)),
        (_REPORT, replace(_FILING, book_value_per_share=6.5)),
    ],
)
def test_conflicting_filing_only_suspends_affected_checks(report: FinancialReport, filing: LongFilingEvidence) -> None:
    observation = replace(_OBSERVATION, financial=report, financial_history=(report,))
    inputs = replace(_INPUT, observation=observation, item=replace(_ITEM, filing=filing))
    review = EvaluateLongReview(inputs, _POLICY)
    assert review.status == "pending" and not review.tags
    assert any("不一致" in reason for reason in review.reasons)
    assert (review.pb is None) == (filing.book_value_per_share is not None)
    failed = replace(report, core_profit_growth_pct=9)
    observation = replace(observation, financial=failed, financial_history=(failed,))
    assert EvaluateLongReview(replace(inputs, observation=observation), _POLICY).status == "fail"


@pytest.mark.parametrize("inputs", [
    replace(_INPUT, close_price=None),
    replace(_INPUT, issuer_checked=False),
    replace(_INPUT, observation=None),
    replace(_INPUT, observation=replace(_OBSERVATION, pledge_ratio_pct=None)),
    replace(_INPUT, observation=replace(_OBSERVATION, pledge_ratio_pct=float("nan"))),
    replace(_INPUT, observation=replace(_OBSERVATION, unlock_ratio_pct=-1)),
    replace(_INPUT, observation=replace(_OBSERVATION, financial_history_complete=False)),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, revenue_growth_pct=15))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, disclosed_at=_PUBLISHED - timedelta(days=1)))),
    replace(_INPUT, observation=replace(_OBSERVATION, unlock_ratio_pct=None)),
    replace(_INPUT, observation=replace(_OBSERVATION, snapshot_at=_AT + timedelta(seconds=1))),
    replace(_INPUT, observation=replace(_OBSERVATION, corporate_risk_window_complete=False)),
    replace(_INPUT, item=replace(_ITEM, filing=None)),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, positive_bases_confirmed=False))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, report_date=date(2026, 6, 30)))),
    replace(_INPUT, item=replace(_ITEM, filing=replace(_FILING, verified_at=_AT + timedelta(seconds=1)))),
])
def test_missing_future_or_cross_period_evidence_is_pending(inputs: LongReviewInput) -> None:
    result = EvaluateLongReview(inputs, _POLICY)
    assert result.status == "pending" and not result.tags and result.reasons


def test_supplier_can_only_fill_consistent_visible_same_period_gaps() -> None:
    financial = CompanyFinancial("600001", _PERIOD, _PUBLISHED, 0.6, 7, 10, 10, 10, 12, 150, 120)
    digest = CompanyFinancialSourceRecordHash(financial, "600001.SH", _PUBLISHED, None, "CNY")
    source = CompanyFinancialSourceObservation(financial, "600001.SH", _PUBLISHED, None, _AT, "CNY", digest, ())
    formal = replace(_REPORT, revenue_growth_pct=None, book_value_per_share=None)
    observation = replace(
        _OBSERVATION, financial=formal, financial_history=(formal,),
        financial_scoring_observation=CompanyFinancialScoringObservation(source, _AT),
    )
    assert EvaluateLongReview(replace(_INPUT, observation=observation), _POLICY).status == "pass"
    future = replace(observation, financial_scoring_adopted_at=_AT + timedelta(seconds=1))
    assert EvaluateLongReview(replace(_INPUT, observation=future), _POLICY).status == "pending"
    conflict = replace(formal, basic_eps=1.0)
    mismatch = replace(observation, financial=conflict, financial_history=(conflict,))
    assert EvaluateLongReview(replace(_INPUT, observation=mismatch), _POLICY).status == "pending"
