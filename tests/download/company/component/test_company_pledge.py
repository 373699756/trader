"""The supplier percentage alone cannot establish the registered balance."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.helpers.download.company.announcement_material import CommitAnnouncement
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_events import CompanyDataState
from trader.download.domain.company_evidence import (
    CompanyDocument,
    CompanyRatio,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_pledge import (
    ConfirmCompanyPledgeSummary,
    IsCompanyPledgeRevision,
    IsCompanyPledgeSummaryNotice,
)
from trader.download.domain.company_sync import CompanySyncStepResult
from trader.download.infra.company_fact_inputs import ReadCompanyRevisionWindow
from trader.download.infra.company_pledge import CompanyPledgeAdmission, PrepareCompanyPledgeAdmissions
from trader.download.infra.company_ratio_publication import ReadCompanyRatioInputGaps
from trader.infra.sqlite_connection import SQLiteSession

_CUTOFF = SYNC_SCOPE.cutoff
_DAY = date(2026, 11, 13)
_TITLE = "关于公司全体股东股份质押情况的公告"
_RATIO = CompanyRatio("600001", _DAY, 10.0)
_TEXT = (
    "证券代码：600001 公告编号：2026-101\n"
    f"{_TITLE}\n"
    "本公司及董事会全体成员保证本公告内容真实、准确、完整。\n"
    "根据中国证券登记结算有限责任公司上海分公司提供的证券质押登记数据，截至2026年11月13日收盘，"
    "本公司全体股东累计质押股份10,000,000股，公司总股本为100,000,000股，"
    "其中A股总股本为100,000,000股，质押股份占公司总股本的10.00%。"
)
_NOTICE = Disclosure("cninfo", "summary", (_RATIO.code,), _TITLE, _CUTOFF - timedelta(days=1), "", "a" * 64)


@pytest.mark.parametrize(("original", "replacement"), (
    ("本公司全体股东累计", "本公司控股股东累计"),
    ("10,000,000股", "10,000,000万股"),
    ("为100,000,000股，其中", "为120,000,000股，其中"),
    ("A股总股本为100,000,000股", "A股总股本为90,000,000股"),
    ("公司总股本为100,000,000股，", ""),
    ("10.00%", "9.99%"),
    ("11月13日", "11月12日"),
    ("上海分公司", "深圳分公司"),
    ("600001", "600002"),
    ("根据中国", "并非根据中国"),
    ("10.00%。", "10.00%。以上数据有误。"),
    ("成员保证", "成员不能保证"),
    ("10.00%。", "10.00%。以上数据已失效。"),
    ("10.00%。", "10.00%。本次数据仅为初步统计，仍待核实。"),
    ("10.00%。", "10.00%。同日总股本为90,000,000股。"),
))
def test_pledge_rejects_ambiguous_or_mismatched_evidence(original: str, replacement: str) -> None:
    document = CompanyDocument(_NOTICE, _TEXT.replace(original, replacement), True)
    assert document.text != _TEXT
    assert ConfirmCompanyPledgeSummary(document, _RATIO, _CUTOFF) is None


def test_pledge_requires_exact_zero_balance_and_a_visible_issuer_summary() -> None:
    zero = replace(_RATIO, ratio_pct=0.0)
    text = _TEXT.replace("10,000,000股", "0股").replace("10.00%", "0.00%")
    document = CompanyDocument(_NOTICE, text, True)
    measurement = ConfirmCompanyPledgeSummary(document, zero, _CUTOFF)
    assert measurement is not None and measurement.pledged_shares == 0
    tiny = replace(document, text=text.replace("质押股份0股", "质押股份1股"))
    assert ConfirmCompanyPledgeSummary(tiny, zero, _CUTOFF) is None
    for stamp in (_CUTOFF, _CUTOFF + timedelta(seconds=1), _CUTOFF - timedelta(days=4)):
        assert ConfirmCompanyPledgeSummary(
            replace(document, disclosure=replace(_NOTICE, published_at=stamp)), zero, _CUTOFF
        ) is None
    assert not IsCompanyPledgeSummaryNotice("关于控股股东股份质押情况的公告")
    assert not IsCompanyPledgeSummaryNotice("关于公司部分股东股份解除质押的公告")
    assert IsCompanyPledgeRevision(_TITLE + "（修订稿）")


@pytest.mark.parametrize("observed", [False, True])
def test_pledge_source_missing_is_distinct_from_missing_issuer_summary(tmp_path: Path, observed: bool) -> None:
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, _CUTOFF)
    runtime.inputs.freeze_pledge_day(SYNC_SCOPE.identity, _DAY, _CUTOFF)
    runtime.inputs.accept_ratios(
        SYNC_SCOPE.identity, StructuredCompanyQuery("pledge", _DAY, _DAY),
        StructuredCompanyPage("pledge", 1, 1, int(observed), ratios=(_RATIO,) if observed else ()), _CUTOFF,
    )
    with SQLiteSession(runtime.material.path) as raw:
        gaps = ReadCompanyRatioInputGaps(raw, SYNC_SCOPE, SYNC_SCOPE.codes, unlock_days=180, check=lambda: None)
    assert gaps.pledge == (("pledge_summary_missing",) if observed else ("pledge_observation_missing",))
    assert gaps.unlock == ("unlock_query_unverified",)


@pytest.mark.parametrize("conflict", [_TITLE, _TITLE + "的更正公告"])
def test_pledge_admission_binds_retained_text_and_closed_revision_window(tmp_path: Path, conflict: str) -> None:
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, _CUTOFF)
    notice = CommitAnnouncement(runtime, _TEXT, key="summary", title=_TITLE)
    with SQLiteSession(runtime.material.path) as source:
        def admit(
            observations: tuple[CompanyRatio, ...] = (_RATIO,), *, corrupt: bool = False
        ) -> tuple[CompanyPledgeAdmission, ...]:
            return PrepareCompanyPledgeAdmissions(
                source,
                observations,
                day=_DAY,
                cutoff=_CUTOFF,
                read_document=(lambda _: _TEXT + "改") if corrupt else runtime._read_document,
                check=lambda: None,
            )

        assert not admit()
        partition = DisclosurePartition("sse", _DAY, _CUTOFF.date())
        runtime.material.register_partition(partition, _CUTOFF)
        runtime.material.commit_page(partition, DisclosurePage((notice,), 1, False), _CUTOFF)
        assert not admit(())
        assert not admit((_RATIO, _RATIO))
        assert not admit((replace(_RATIO, day=_DAY + timedelta(days=1)),))
        assert not admit((replace(_RATIO, ratio_pct=9.99),))
        assert not admit(corrupt=True)
        (admitted,) = admit()
        assert admitted.ratio == _RATIO and admitted.source_key == notice.identity
        assert admitted.body_hash == hashlib.sha256(_TEXT.encode()).digest()
        assert admitted.record_hash == notice.digest and len(admitted.evidence_digest) == 64
        assert admit() == (admitted,)
        runtime.material.register_disclosures((replace(notice, identity="competing", title=conflict),))
        assert not admit()
    assert not physical


def test_revision_window_rejects_intraday_gaps_and_unverified_queries(tmp_path: Path) -> None:
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, _CUTOFF)
    earlier = _CUTOFF.date() - timedelta(days=1)
    for day, checked in ((earlier, _CUTOFF - timedelta(hours=8)), (_CUTOFF.date(), _CUTOFF)):
        partition = DisclosurePartition("sse", day, day)
        runtime.material.register_partition(partition, checked)
        runtime.material.commit_page(partition, DisclosurePage((), 0, False), checked)
    with SQLiteSession(runtime.material.path) as source:
        assert not ReadCompanyRevisionWindow(source, "sse", earlier, _CUTOFF)
        today = _CUTOFF.date()
        assert ReadCompanyRevisionWindow(source, "sse", today, _CUTOFF)
        source.run("UPDATE partitions SET is_complete=0")
        assert not ReadCompanyRevisionWindow(source, "sse", today, _CUTOFF)
    assert not physical


@pytest.mark.parametrize("precise", [10.0, 9.999, 0.0])
def test_pledge_formal_snapshot_preserves_prior_amount_after_withdrawal(tmp_path: Path, precise: float) -> None:
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    adopted = _CUTOFF + timedelta(minutes=5)
    runtime.facts._adoption_clock = lambda: adopted
    runtime.initialize(SYNC_SCOPE.codes, _CUTOFF)
    ratio = _RATIO if precise else replace(_RATIO, ratio_pct=0.0)
    expected = replace(ratio, ratio_pct=precise)
    text = _TEXT if precise else _TEXT.replace("10,000,000股", "0股").replace("10.00%", "0.00%")
    if precise == 9.999:
        text = text.replace("10,000,000股", "9,999,000股")
    runtime.inputs.freeze_pledge_day(SYNC_SCOPE.identity, _DAY, _CUTOFF)
    runtime.inputs.accept_ratios(
        SYNC_SCOPE.identity,
        StructuredCompanyQuery("pledge", _DAY, _DAY),
        StructuredCompanyPage("pledge", 1, 1, 1, ratios=(ratio,)),
        _CUTOFF,
        eligible_codes=SYNC_SCOPE.codes,
    )
    title = _TITLE
    if precise == 9.999:
        title = "关于公司全体股东股份质押情况汇总公告"
        text = (text.replace(_TITLE, title).replace("累计质押股份", "累计质押股份总数为")
                .replace("其中A股", "其中，A股").replace("，质押股份占", "，上述质押股份占"))
    notice = CommitAnnouncement(runtime, text, key="summary", title=title)
    partition = DisclosurePartition("sse", _DAY, _CUTOFF.date())
    runtime.material.register_partition(partition, _CUTOFF)
    runtime.material.commit_page(partition, DisclosurePage((notice,), 1, False), _CUTOFF)

    def prepare() -> CompanySyncStepResult:
        return runtime.prepare_local(
            SYNC_SCOPE,
            check=lambda: None,
            cancel_requested=lambda: False,
            eligible_codes=SYNC_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(_CUTOFF),
        )

    prepare()
    (fact,) = reader.read(SYNC_SCOPE.codes)
    assert fact.pledge_state is CompanyDataState.COMPLETE and fact.pledge == expected
    assert fact.published_at == adopted
    early = reader.read_field_counts(codes=SYNC_SCOPE.codes, as_of=_CUTOFF)
    assert early is not None and early.coverage is not None
    assert early.coverage.pledge_with_value == early.coverage.pledge_without_event == 0
    counts = reader.read_field_counts(codes=SYNC_SCOPE.codes, as_of=adopted)
    assert counts is not None and counts.coverage is not None
    assert counts.coverage.pledge_with_value == int(precise > 0)
    assert counts.coverage.pledge_without_event == int(not precise)
    publication = reader.publication_identity()
    assert not prepare().changed_codes
    assert publication == reader.publication_identity()
    before = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
    runtime.material.register_disclosures((
        replace(
            notice,
            identity="withdrawn",
            title="关于撤回公司全体股东股份质押情况的公告",
            published_at=_CUTOFF - timedelta(hours=1),
            digest=hashlib.sha256(b"withdrawal").hexdigest(),
        ),
    ))
    after = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
    assert after.changed_issuers(before, SYNC_SCOPE.codes) == frozenset(SYNC_SCOPE.codes)
    prepare()
    _, reopened, _, _ = BuildCompanyRuntime(tmp_path)
    assert reopened.publication_identity() != publication
    (withdrawn,) = reopened.read(SYNC_SCOPE.codes)
    assert withdrawn.pledge_state is CompanyDataState.PARTIAL and withdrawn.pledge == expected
    counts = reopened.read_field_counts(codes=SYNC_SCOPE.codes, as_of=adopted)
    assert counts is not None and counts.coverage is not None
    assert counts.coverage.pledge_with_value == counts.coverage.pledge_without_event == 0
    assert not physical
