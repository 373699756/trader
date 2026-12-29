"""Only issuer-wide, point-in-time evidence can convert an observation into full coverage."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.announcement_material import CommitAnnouncement
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import (
    CompanyRatio,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.infra.company_ratio_publication import ReadCompanyRatioInputGaps
from trader.infra.sqlite_connection import SQLiteSession

_AT = SYNC_SCOPE.cutoff
_DAY = _AT.date()
_END = _DAY + timedelta(days=180)
_HEADER = "证券代码：600001 公告编号：2026-101\n本公司董事会保证本公告内容真实、准确、完整，不存在虚假记载、误导性陈述或者重大遗漏。\n"
_LISTING = _HEADER + """本次股票上市流通日期为2026年11月27日。
本次上市流通的限售股数量为2,000,000股，占公司总股本的2.00%。
本次上市流通前后股本结构变动情况 单位：股
变动前 变动数 变动后
有限售条件的流通股 2,000,000 -2,000,000 0
无限售条件的流通股 98,000,000 +2,000,000 100,000,000
股份合计 100,000,000 0 100,000,000
"""
_EMPTY = _HEADER + "自2026年11月17日至2027年5月16日，本公司不存在限售股份上市流通安排。"


@pytest.mark.parametrize("scenario", (
    "confirmed", "short_query", "missing_directory", "other_release", "unreconciled", "later_change",
    "empty", "empty_short", "empty_conflict", "empty_absent", "filtered", "zero_observation",
    "rounded", "unreliable", "unreported", "empty_unreliable", "empty_revoked",
    "empty_lost_row", "late_table", "share_table", "share_table_wrong_unit", "share_table_borrowed_unit",
    "share_table_column_units",
))
def test_unlock_window_requires_exact_batch_and_issuer_evidence(tmp_path, scenario):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    runtime.facts._adoption_clock = lambda: _AT + timedelta(hours=1)
    runtime.initialize(SYNC_SCOPE.codes, _AT)
    empty = scenario.startswith("empty")
    title = "关于公司限售股份上市流通安排的公告" if empty else "首次公开发行限售股上市流通公告"
    text = _EMPTY if empty else _LISTING
    if scenario.startswith("share_table"):
        title = "关于部分限售股份解除限售并上市流通的提示性公告"
        text = (text.replace("股票上市流通日期为", "限售股份的上市流通日为：")
                .replace("数量为", "数量为：").replace("条件的流通股", "条件股份")
                .replace("变动前 变动数 变动后", "本次变动前 本次变动数 本次变动后")
                .replace("股份合计", "股本总计"))
        if scenario in {"share_table_wrong_unit", "share_table_borrowed_unit"}:
            text = text.replace("单位：股", "单位：万股")
        if scenario == "share_table_borrowed_unit":
            text += "持有人明细表 单位：股\n"
        elif scenario == "share_table_column_units":
            text = text.replace("单位：股", "").replace(
                "本次变动前 本次变动数 本次变动后", "本次变动前（股） 本次变动数（股） 本次变动后（股）",
            )
    elif scenario == "unreconciled":
        text = text.replace("-2,000,000 0", "-2,000,000 10")
    elif scenario == "empty_short":
        text = text.replace("5月16日", "5月15日")
    elif scenario == "empty_conflict":
        text += "另有500股将在一个月后解禁。"
    elif scenario in {"unreliable", "empty_unreliable"}:
        text = text.replace("保证", "不保证")
    elif scenario == "empty_revoked":
        text += "上述数据有误，以后续公告为准。"
    elif scenario == "unreported":
        text += "另有100股将在一个月后解禁。"
    elif scenario in {"rounded", "late_table"}:
        text = text.replace("2,000,000", "999,000").replace("98,000,000", "99,001,000").replace("2.00%", "1.00%")
    notice = None if scenario == "empty_absent" else CommitAnnouncement(runtime, text, key="plan", title=title, days=2)
    if scenario not in {"missing_directory", "late_table"}:
        partition = DisclosurePartition("sse", _DAY - timedelta(days=2), _DAY)
        runtime.material.register_partition(partition, _AT)
        entries = (notice,) if notice else ()
        if scenario == "later_change":
            entries = (replace(notice, identity="newer", title="股本变动公告",
                published_at=_AT - timedelta(days=1), digest="9" * 64), notice)
        runtime.material.commit_page(partition, DisclosurePage(entries, len(entries), False), _AT)
    ratios = () if empty else (CompanyRatio("600001", _DAY + timedelta(days=10), 2.0),)
    if scenario == "other_release":
        ratios += (CompanyRatio("600001", _END, 0.01),)
    if scenario == "zero_observation":
        ratios = (CompanyRatio("600001", _END, 0.0),)
    elif scenario in {"rounded", "late_table"}:
        ratios = (CompanyRatio("600001", _DAY + timedelta(days=10), 0.999),)
    elif scenario == "empty_lost_row":
        ratios = (CompanyRatio("600001", _END, 1.0),)
    query_end = _END - timedelta(days=1) if scenario == "short_query" else _END
    runtime.inputs.accept_ratios(SYNC_SCOPE.identity, StructuredCompanyQuery("unlock", _DAY, query_end),
        StructuredCompanyPage("unlock", 1, 1, len(ratios), ratios=ratios), _AT,
        eligible_codes=() if scenario == "filtered" else SYNC_SCOPE.codes)
    if scenario == "empty_lost_row":
        with SQLiteSession(runtime.material.path) as raw:
            raw.run("DELETE FROM company_ratio_observation WHERE component='unlock'")
    with SQLiteSession(runtime.material.path) as raw:
        gaps = ReadCompanyRatioInputGaps(raw, SYNC_SCOPE, SYNC_SCOPE.codes, unlock_days=180, check=lambda: None)
    if scenario in {"short_query", "filtered", "empty_lost_row"}:
        assert gaps.unlock == ("unlock_query_unverified",)
    elif scenario in {"other_release", "zero_observation"}:
        assert gaps.unlock == ("unlock_observations_unsupported",)
    elif scenario == "empty_absent":
        assert gaps.unlock == ("unlock_schedule_missing",)
    else:
        assert not gaps.unlock

    def prepare():
        return runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False,
            eligible_codes=SYNC_SCOPE.codes, financial_query=BuildCompanyFinancialRoundQuery(_AT))

    if scenario == "late_table":
        prepare()
        earlier, = reader.read(SYNC_SCOPE.codes)
        assert earlier.unlock_state is CompanyDataState.PARTIAL and earlier.unlock_schedule[0].ratio_pct == 1.0
        partition = DisclosurePartition("sse", _DAY - timedelta(days=2), _DAY)
        runtime.material.register_partition(partition, _AT)
        runtime.material.commit_page(partition, DisclosurePage((notice,), 1, False), _AT)
    prepare()
    fact, = reader.read(SYNC_SCOPE.codes)
    assert not physical
    if scenario not in {"confirmed", "empty", "rounded", "late_table", "share_table", "share_table_column_units"}:
        assert fact.unlock_state is not CompanyDataState.COMPLETE and fact.unlock_checked_at is None
        return
    assert fact.unlock_state is CompanyDataState.COMPLETE and fact.unlock_schedule == ratios
    assert fact.unlock_checked_at == _AT and fact.unlock_coverage_end == _END
    assert fact.published_at == _AT + timedelta(hours=1)
    assert not any(review.scope == "unlock" for review in fact.review_reasons)
    before = reader.read_field_counts(codes=SYNC_SCOPE.codes, as_of=_AT).coverage.unlock
    after = reader.read_field_counts(codes=SYNC_SCOPE.codes, as_of=fact.published_at).coverage.unlock
    assert before.unknown == 1 and after.unknown == 0
    assert (after.verified, after.without_event) == ((0, 1) if empty else (1, 0))
    assert reader.read_field_counts(codes=SYNC_SCOPE.codes, as_of=_AT + timedelta(days=1)).coverage.unlock.unknown == 1
    head = reader.publication_identity()
    assert not prepare().changed_codes and reader.publication_identity() == head
    with SQLiteSession(runtime.material.path) as raw:
        assert raw.run("SELECT scope FROM company_material_dependencies").require_one()[0] == "unlock"
    runtime.material.register_disclosures((replace(notice, identity="correction", title=title + "的更正公告",
        published_at=_AT - timedelta(days=1)),))
    assert prepare().changed_codes == SYNC_SCOPE.codes
    revised, = reader.read(SYNC_SCOPE.codes)
    assert revised.unlock_state is CompanyDataState.PARTIAL and revised.unlock_schedule == ratios
    assert revised.unlock_checked_at == _AT and revised.unlock_coverage_end == _END
