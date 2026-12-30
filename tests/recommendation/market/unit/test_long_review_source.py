"""The Long board only sees adopted in-memory facts at the requested time."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import Mock

from tests.helpers.recommendation.market_data import LONG_POLICY, NOW, BuildHistoryPriceBasis, BuildMarketQuote
from tests.helpers.shared.reference_fixtures import PreparedFixture
from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.security_master import ListedSecurity
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.domain.market.eligibility import IssuerEligibilityView
from trader.recommendation.domain.market.epochs import CompanyAdoption
from trader.recommendation.domain.market.models import ModelIndustryReference
from trader.recommendation.domain.market.price_basis import HistoryPriceAnchor
from trader.recommendation.domain.market.research import FinancialReport, ResearchObservation
from trader.recommendation.domain.publication.long_groups import LongFilingEvidence, LongWatchItemDefinition
from trader.recommendation.infra.market_data.company_eligibility import CompanyEligibility
from trader.recommendation.infra.market_data.long_review import LongReviewSource

_CODE = "600001"
_CLOSE = datetime(2026, 7, 16, 15, tzinfo=SHANGHAI)
_REPORT = FinancialReport(
    date(2026, 6, 30), NOW, basic_eps=0.5, book_value_per_share=5.0,
    revenue_growth_pct=12, net_profit_growth_pct=12, core_profit_growth_pct=12,
    parent_net_profit=20, core_net_profit=18,
)
_OBSERVATION = ResearchObservation(
    data_version="company", financial=_REPORT, financial_history=(_REPORT,), financial_history_complete=True,
    announcements_available=True, corporate_risk_window_complete=True,
    pledge_checked_on=NOW.date(), pledge_ratio_pct=0, unlock_ratio_pct=0,
)
_ITEM = LongWatchItemDefinition(
    _CODE, "测试股份", "原行业", date(2026, 7, 1), 7.5,
    LongFilingEvidence(
        _REPORT.report_date, NOW, NOW, "fixture", quarter_parent_profit=10, quarter_core_profit=9,
        cash_flow=20, debt_ratio_pct=50, positive_bases_confirmed=True,
    ),
)


def _market() -> Mock:
    market = Mock()
    market.references.reference.return_value = PreparedFixture(NOW)
    market.eligibility.cached_view.return_value = IssuerEligibilityView((), {}, frozenset(), frozenset())
    market.research.replay_adoption.return_value = CompanyAdoption("company", NOW, NOW)
    market.research.cached.return_value = {_CODE: _OBSERVATION}
    market.history.loaded_identity = "fixture:paired-history"
    market.history.price_bases.return_value = {_CODE: BuildHistoryPriceBasis(9.0, 27.0)}
    return market


def test_cold_eligibility_never_starts_a_read_and_unknown_is_nonblocking() -> None:
    market = _market()
    publication = Mock()
    publication.read.return_value = ()
    market.eligibility = CompanyEligibility(publication, read_only=True)
    market.references.reference.return_value = replace(
        PreparedFixture(NOW), st_evidence=(HistoryStEvidence(_CODE, NOW.date(), "unknown"),),
    )
    source = LongReviewSource(market, LONG_POLICY)
    assert source.review((_ITEM,), {}, NOW)[_CODE].status == "pending"
    publication.read.assert_not_called()
    market.eligibility.load_for_preload()
    review = source.review((_ITEM,), {_CODE: BuildMarketQuote()}, NOW)[_CODE]
    publication.read.assert_called_once()
    assert review.status == "pass" and any("曾 ST 未核实" in text for text in review.reasons)
    assert (review.close_date, review.close_price) == (date(2026, 7, 15), 9.0)
    assert _ITEM.selection_price == 7.5


def test_official_name_st_history_delisting_and_permanent_exclusion_override_missing_facts() -> None:
    market = _market()
    source = LongReviewSource(market, LONG_POLICY)
    market.research.replay_adoption.return_value = None
    reference = PreparedFixture(NOW, industry_version="capco")
    stock = reference.official_universe[0]
    for evidence in (
        replace(reference, official_universe=(replace(stock, name="*ST测试"),)),
        replace(reference, official_universe=(replace(stock, delisted_on=NOW.date()),)),
        replace(reference, st_evidence=(HistoryStEvidence(_CODE, NOW.date(), "ever_st"),)),
    ):
        market.references.reference.return_value = evidence
        assert source.review((_ITEM,), {}, NOW)[_CODE].status == "fail"
    market.references.reference.return_value = reference
    publication = Mock()
    publication.read.return_value = ()
    market.eligibility = CompanyEligibility(publication)
    market.eligibility.load_for_preload()
    market.eligibility.record_manual_blacklist((_CODE,), NOW, "a" * 64)
    assert source.review((_ITEM,), {}, NOW)[_CODE].status == "fail"
    publication.read.assert_called_once()
    market.research.cached.assert_not_called()
    market.references.model_industries.assert_not_called()


def test_after_close_rejects_stale_provisional_and_future_quotes_and_prefers_raw_history() -> None:
    market = _market()
    source = LongReviewSource(market, LONG_POLICY)
    now = _CLOSE + timedelta(minutes=1)
    close = replace(BuildMarketQuote(), source_time=_CLOSE, received_time=now)
    for quote in (
        BuildMarketQuote(),
        replace(close, received_time=_CLOSE),
        replace(close, received_time=now + timedelta(seconds=1)),
        replace(close, is_suspended=True),
    ):
        review = source.review((_ITEM,), {_CODE: quote}, now)[_CODE]
        assert review.close_price is None and review.status == "pending"
    assert source.review((_ITEM,), {_CODE: close}, now)[_CODE].close_price == 12.0
    market.history.price_bases.return_value = {
        _CODE: replace(BuildHistoryPriceBasis(9, 27), anchors=(HistoryPriceAnchor(now.date(), 11, 33),)),
    }
    assert source.review((_ITEM,), {_CODE: close}, now)[_CODE].close_price == 11.0


def test_weekend_reads_exact_friday_close_and_requires_calendar_coverage() -> None:
    market = _market()
    source = LongReviewSource(market, LONG_POLICY)
    saturday = NOW + timedelta(days=2)
    friday = _CLOSE + timedelta(days=1)
    market.history.price_bases.return_value = {
        _CODE: replace(
            BuildHistoryPriceBasis(9, 27), market_trade_date=friday.date(), previous_trade_date=NOW.date(),
            anchors=(HistoryPriceAnchor(friday.date(), 10.5, 31.5),),
        ),
    }
    review = source.review((_ITEM,), {}, saturday)[_CODE]
    market.history.price_bases.assert_called_once_with((_CODE,), friday)
    assert (review.close_date, review.close_price) == (friday.date(), 10.5)
    market.references.reference.return_value = PreparedFixture(NOW, open_dates=(NOW.date(), friday.date()))
    assert source.review((_ITEM,), {}, saturday)[_CODE].close_price is None


def test_preview_anchor_is_valid_on_exact_last_close_but_later_company_adoption_is_not() -> None:
    market = _market()
    source = LongReviewSource(market, LONG_POLICY)
    yesterday = NOW.date() - timedelta(days=1)
    market.history.price_bases.return_value = {
        _CODE: replace(
            BuildHistoryPriceBasis(9, 27), market_trade_date=yesterday,
            previous_trade_date=yesterday - timedelta(days=1),
        ),
    }
    market.research.replay_adoption.return_value = CompanyAdoption("company", NOW, NOW + timedelta(seconds=1))
    review = source.review((_ITEM,), {}, NOW)[_CODE]
    assert review.status == "pending" and review.report_date is None
    assert (review.close_date, review.close_price) == (yesterday, 9)
    market.research.cached.assert_not_called()


def test_industry_outage_keeps_the_verified_financial_conclusion() -> None:
    market = _market()
    market.references.reference.return_value = PreparedFixture(NOW, industry_version="capco")
    market.references.model_industries.side_effect = OSError("unavailable")
    review = LongReviewSource(market, LONG_POLICY).review((_ITEM,), {}, NOW)[_CODE]
    assert review.status == "pass" and review.peer_count == 0
    assert "估值低于同业" not in review.tags and "同业估值资料暂不可用" in review.reasons


def test_peer_comparison_batches_only_eligible_capco_peers_from_the_same_publications() -> None:
    market = _market()
    codes = tuple(f"60000{number}" for number in range(1, 9))
    stocks = tuple(ListedSecurity(code, "测试股份", "main", date(2000, 1, 1), None, "fixture") for code in codes)
    market.references.reference.return_value = PreparedFixture(NOW, stocks, industry_version="capco")
    industry = ModelIndustryReference(
        "capco:制造业", "中国上市公司协会上市公司行业分类标准", date(2025, 1, 1), "capco", "source",
    )
    industries = dict.fromkeys(codes, industry)
    industries[codes[6]] = replace(industry, industry_id="capco:其他")
    industries[codes[7]] = replace(industry, effective_date=NOW.date())
    market.references.model_industries.return_value = industries
    observations = dict.fromkeys(codes, _OBSERVATION)
    observations[codes[3]] = replace(_OBSERVATION, data_version="other")
    loss = replace(_REPORT, basic_eps=-1)
    observations[codes[4]] = replace(_OBSERVATION, financial=loss, financial_history=(loss,))
    bases = {code: BuildHistoryPriceBasis(9 + 2 * i, 3) for i, code in enumerate(codes)}
    bases[codes[5]] = replace(bases[codes[5]], source_identity="other")
    market.history.price_bases.side_effect = lambda requested, at: {code: bases[code] for code in requested}
    market.research.cached.side_effect = lambda requested, **kwargs: {code: observations[code] for code in requested}
    source = LongReviewSource(market, LONG_POLICY)
    reviews = source.review((_ITEM, replace(_ITEM, code=codes[1])), {}, NOW)
    first, second = reviews.values()
    assert (first.peer_industry, first.peer_count, first.peer_pe) == ("制造业", 2, 12)
    assert (second.peer_count, second.peer_pe) == (2, 11)
    assert "估值低于同业" in first.tags and "估值低于同业" not in second.tags
    market.references.model_industries.assert_called_once()
    assert market.history.price_bases.call_count == market.research.cached.call_count == 2
    market.research.cached.assert_called_with(codes[2:6], include_structured=True, as_of=NOW.astimezone(SHANGHAI))
