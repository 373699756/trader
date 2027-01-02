"""Keep review evidence observable without modifying Company facts or D25 observations."""

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.company_score_ledger import BuildCompanyFacts
from tests.helpers.download.company.normalized_round import FINANCIAL_CUTOFF, FinancialObservation
from tests.helpers.download.company_resources import SQLiteCompanyFactsIndexFixture
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_evidence import CompanyRatio
from trader.download.domain.company_source_records import CompanyFinancialSourceValues
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_financial_observations import (
    COMPANY_FINANCIAL_SCORING_POLICY_PREFIX,
    CompanyFinancialScoringSourceKey,
)
from trader.download.infra.company_review_projection import (
    CompanyReviewInputs,
    FinancialReview,
    NoticeReview,
    RatioReview,
)
from trader.download.infra.company_share_reader import ReadCompanyShare
from trader.download.infra.company_shared_projection import ReadCompanyProjection
from trader.infra.serialization.canonical import CanonicalJsonBytes

_REVIEW_AT = FINANCIAL_CUTOFF + timedelta(days=1)
_DAY = _REVIEW_AT.date()
_UNLOCK_DAY = _DAY + timedelta(days=10)
_CODE = "600001"


@pytest.fixture(scope="module")
def publication(tmp_path_factory):
    writer = SQLiteCompanyFactsIndexFixture(tmp_path_factory.mktemp("review") / "company_published.sqlite3")
    writer.initialize()
    observation = FinancialObservation(eps=0.0)
    facts = replace(
        BuildCompanyFacts(at=FINANCIAL_CUTOFF), financial=observation.financial,
        latest_financial=observation.financial, unlock_schedule=(CompanyRatio(_CODE, _UNLOCK_DAY, 1.25),),
    )
    scope = "e" * 64
    receipt = CompanyInputReceipt(
        "eastmoney_financial", CompanyFinancialScoringSourceKey(scope, observation), _CODE, observation.record_hash,
        writer.extraction_hash, None, FINANCIAL_CUTOFF, "valid", COMPANY_FINANCIAL_SCORING_POLICY_PREFIX + scope,
    )
    writer.publish((facts,), {}, None, FINANCIAL_CUTOFF, receipts=(receipt,), financial_observations=(observation,))
    revised = replace(
        observation.financial, parent_net_profit=-42, revenue_growth_pct=-17, core_profit_growth_pct=-30, roe_pct=None,
    )
    fields = tuple(
        (field, "unverified" if value is None else "calculated_from_reports" if field == "core_profit_growth_pct" else "supplier")
        for field, value in CompanyFinancialSourceValues(revised)
    )
    financial = FinancialReview(_CODE, revised, _REVIEW_AT, "a" * 64, "12345678", "review_update", fields)
    pledge = RatioReview(
        _CODE, _DAY, 12.5, _REVIEW_AT, "b" * 64, prior_day=_DAY - timedelta(days=7), prior_pct=10,
    )
    overlap = RatioReview(_CODE, _UNLOCK_DAY, 6.5, _REVIEW_AT, "c" * 64, shares=123000, share_type="定向增发")
    extra = replace(overlap, day=_DAY + timedelta(days=180))
    notice = NoticeReview(_CODE, _DAY, _REVIEW_AT, "d" * 64, "99887766", "2026年业绩预告")
    reviews = CompanyReviewInputs(
        {_CODE: financial}, {_CODE: pledge}, {(_CODE, row.day): row for row in (overlap, extra)}, (notice,),
    )
    projection = ReadCompanyProjection(
        writer.path, event_policy=CompanyEventPolicyFixture(), sqlite_policy=SQLitePolicyFixture(),
        include_positives=True, cancel_requested=lambda: False, reviews=reviews,
    )
    return facts, observation, {item.name: item.contents for item in projection.files}


def _read(files, cutoff=_REVIEW_AT):
    return ReadCompanyShare(files, cutoff=cutoff, event_policy=CompanyEventPolicyFixture(), include_positives=True)


def test_review_hints_are_independent_of_published_facts_and_d25(publication):
    facts, observation, files = publication
    reader = _read(files)
    assert reader.published_at == FINANCIAL_CUTOFF
    assert reader.review_cutoff == _REVIEW_AT
    hints = reader.read_review_hints((_CODE, _CODE, "600002"), as_of=_REVIEW_AT)
    assert len(hints) == len({hint.source for hint in hints}) == 5
    assert all(hint.source.startswith("company:") and hint.code == _CODE and hint.observed_at == _REVIEW_AT for hint in hints)
    summaries = {hint.category: hint.summary for hint in hints}
    assert summaries["financial"] == "记录有更新或冲突，待核修订，归母亏损，营收同比-17.00%，部分指标无可核实数值"
    assert summaries["forecast"] == "2026年业绩预告"
    assert summaries["pledge"] == "质押比例12.5%，较前期变化2.5个百分点"
    assert summaries["unlock"] == "计划解禁占总股本6.5%，窗口未核全"
    assert [hint.day for hint in hints if hint.category == "unlock"] == [_UNLOCK_DAY, _DAY + timedelta(days=180)]
    captured = []
    reader.visit((_CODE,), captured.append)
    assert captured == [facts]
    assert reader.read_financial_scoring_observations((_CODE,), as_of=_REVIEW_AT)[0].observation == observation
    assert reader.read_research_financials((_CODE,), as_of=_REVIEW_AT)[0].financial == observation.financial


def test_review_hints_obey_cutoff_and_evidence_windows(publication):
    _, observation, files = publication
    earlier = _REVIEW_AT - timedelta(microseconds=1)
    with pytest.raises(ValueError, match="company_observation_after_cutoff"):
        _read(files, cutoff=earlier)
    reader = _read(files)
    assert reader.read_review_hints((_CODE,), as_of=earlier) == ()
    with pytest.raises(ValueError, match="company_review_time_invalid"):
        reader.read_review_hints((_CODE,), as_of=_REVIEW_AT.replace(tzinfo=None))

    def categories(days):
        return [hint.category for hint in reader.read_review_hints((_CODE,), as_of=_REVIEW_AT + timedelta(days=days))]

    assert categories(10).count("unlock") == 1
    assert "unlock" not in categories(180)
    assert "pledge" in categories(30) and "pledge" not in categories(31)
    assert "forecast" in categories(120) and "forecast" not in categories(121)
    remaining = 550 - (_DAY - observation.financial.report_date).days
    assert categories(remaining) == ["financial"] and categories(remaining + 1) == []


def _alter(files, name, field, value):
    rows = [json.loads(line) for line in files[name].splitlines()]
    target = rows[0] if name == "risks.jsonl" else rows[0]["review_only"]
    *path, key = field.split(".")
    for part in path:
        target = target[part]
    target[key] = value
    return files | {name: b"".join(CanonicalJsonBytes(row, ascii_only=False) + b"\n" for row in rows)}


@pytest.mark.parametrize("name", ["financial.jsonl", "risks.jsonl", "pledge.jsonl", "unlock.jsonl"])
def test_newer_manifest_cannot_override_review_cutoff(publication, name):
    _, _, files = publication
    changed = _alter(files, name, "observed_at", (_REVIEW_AT + timedelta(seconds=1)).isoformat())
    with pytest.raises(ValueError, match="company_observation_after_cutoff"):
        _read(changed, cutoff=_REVIEW_AT + timedelta(days=1))


@pytest.mark.parametrize(("name", "field", "value"), [
    ("financial.jsonl", "field_status.roe_pct", "supplier"),
    ("financial.jsonl", "values.parent_net_profit", True),
    ("financial.jsonl", "disclosure_id", "not_numeric"),
    ("risks.jsonl", "title", "业绩预告\n无关内容"),
    ("risks.jsonl", "day", _UNLOCK_DAY.isoformat()),
    ("risks.jsonl", "event_key", "0" * 64),
    ("pledge.jsonl", "ratio_pct", 101),
    ("pledge.jsonl", "prior_day", _DAY.isoformat()),
    ("pledge.jsonl", "change_pct_points", 0.25),
    ("unlock.jsonl", "ratio_pct", -1),
    ("unlock.jsonl", "shares", True),
    ("unlock.jsonl", "denominator", "float_shares"),
    ("unlock.jsonl", "day", _DAY.isoformat()),
])
def test_invalid_review_rows_reject_the_entire_group(publication, name, field, value):
    _, _, files = publication
    changed = _alter(files, name, field, value)
    with pytest.raises(ValueError):
        _read(changed)
