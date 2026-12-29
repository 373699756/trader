"""Current ordinary composition publishes independently verified new official evidence."""

import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.announcement_material import (
    DISCLOSURE_DETAIL,
    ISSUER_INVESTIGATION,
    OPTION_UNLOCK_NOTICE,
    OPTION_UNLOCK_TITLE,
    REPURCHASE_PLAN,
    REPURCHASE_PROGRESS,
    CommitAnnouncement,
    RunAnnouncementRound,
)
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_events import CompanyDataState, CompanyEventStatus, CompanyRiskType
from trader.download.domain.company_evidence import CompanyRatio, StructuredCompanyPage, StructuredCompanyQuery
from trader.download.domain.company_sync import CompanySyncBudget
from trader.download.infra.company_announcement_preparation import ReadCompanyAnnouncementCoverage
from trader.download.infra.company_evidence_adoption import ReadCompanyEvidenceAdoptionWitnesses
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyInputReceipt
from trader.download.infra.company_facts_protocol import RequireCompanyTime
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_normalized_index import ReadCompanyNormalizationBaseline
from trader.infra.sqlite_connection import SQLiteSession
from trader.recommendation.domain.scoring.company import IsCompanyRiskEffective


def test_batched_announcement_inputs_keep_market_window_and_issuer_membership(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    codes = ("000001", "600001", "600002")
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(codes, cutoff)
    old = CommitAnnouncement(runtime, ISSUER_INVESTIGATION, days=370)
    shared = replace(old, identity="shared", codes=("600001", "600002"), published_at=cutoff, digest="a" * 64)
    unlock = replace(shared, identity="unlock-only", codes=("000001",), title=OPTION_UNLOCK_TITLE, digest="b" * 64)
    runtime.material.register_disclosures((shared, unlock))
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("INSERT INTO coverage VALUES(?,?,?,?)", ("sse", (cutoff.date() - timedelta(days=365)).isoformat(),
            cutoff.date().isoformat(), cutoff.isoformat()))
        with SQLiteSession(runtime.facts.path, sqlite_policy=SQLitePolicyFixture()) as formal:
            coverage = ReadCompanyAnnouncementCoverage(raw, formal, codes, cutoff, runtime.facts.extraction_hash, lambda: None)
    assert [coverage[code].pending for code in codes] == [0, 1, 1]
    assert [coverage[code].directory_complete for code in codes] == [False, True, True]
    # An older retained body may still participate in an announcement-number link.
    assert [coverage[code].has_retained_material for code in codes] == [False, True, False]


def test_directory_closure_alone_publishes_window_and_preserves_unverified_initial_risk(tmp_path):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    start = cutoff.date() - timedelta(days=365)
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    def prepare():
        runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False, eligible_codes=SYNC_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(cutoff))
        return reader.read(SYNC_SCOPE.codes)[0]

    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("INSERT INTO coverage VALUES(?,?,?,?)", ("sse", start.isoformat(), (cutoff.date() - timedelta(days=1)).isoformat(), cutoff.isoformat()))
    assert prepare().announcement_coverage_end is None
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as raw:
        raw.run("INSERT INTO coverage VALUES(?,?,?,?)", ("sse", cutoff.date().isoformat(), cutoff.date().isoformat(), cutoff.isoformat()))
    fact = prepare()
    assert (fact.announcement_coverage_start, fact.announcement_coverage_end) == (start, cutoff.date())
    assert fact.announcement_state is CompanyDataState.PARTIAL
    assert any(reason.reason_code == "initial_risk_state_unverified" for reason in fact.review_reasons)
    assert fact.pending_document_count == 0 and not fact.risk_events and not fact.positive_events
    identity = reader.publication_identity()
    assert prepare() == fact and reader.publication_identity() == identity and physical == []


@pytest.mark.parametrize("scenario", (
    "verified", "source_only", "scoped_denominator", "wrong_issuer", "wrong_date", "wrong_ratio", "zero_ratio",
    "later_revision", "prior_complete", "total_in_body", "restricted_shares", "conflicting_totals", "same_day_date_only",
    "strategic_listing", "partial_listing", "listed_release", "rounded_other_capital",
))
def test_unlock_admits_exact_issuer_event_without_completing_the_window(tmp_path, scenario):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    observed_at = SYNC_SCOPE.cutoff.date()
    day = observed_at + timedelta(days=10)
    observation = CompanyRatio(SYNC_SCOPE.codes[0], day, 0 if scenario == "zero_ratio" else 0.0242738391)
    if scenario == "prior_complete":
        prior, = reader.read(SYNC_SCOPE.codes)
        prior = replace(prior, unlock_checked_at=SYNC_SCOPE.cutoff, unlock_coverage_end=observed_at + timedelta(days=180),
            unlock_state=CompanyDataState.COMPLETE)
        runtime.normalized.publish_prepared(SYNC_SCOPE.codes, (prior,), (), (), (), SYNC_SCOPE.cutoff,
            field_rules_hash=CompanyFieldProofRulesHash())
    if scenario != "source_only":
        title = OPTION_UNLOCK_TITLE
        body = OPTION_UNLOCK_NOTICE
        if scenario == "scoped_denominator":
            body = body.replace("公司总股本", "公司流通股本")
        elif scenario == "wrong_issuer":
            body = body.replace("600001", "600002")
        elif scenario == "wrong_date":
            body = body.replace("11月27日", "11月28日")
        elif scenario == "wrong_ratio":
            body = body.replace("0.024%", "0.025%")
        elif scenario in {"total_in_body", "conflicting_totals"}:
            body = body.rsplit("\n", 1)[0] + "\n本次上市流通的限售股股数为2,034,800股，占公司目前股份总数的比例为0.024%。"
            if scenario == "conflicting_totals":
                body += "\n本次上市流通的限售股总数为2,034,801股，占公司总股本比例为0.025%。"
        elif scenario in {"strategic_listing", "partial_listing", "listed_release", "rounded_other_capital"}:
            body = OPTION_UNLOCK_NOTICE.split("\n本次股票")[0] + "\n本次解除限售股份的上市流通日为2026年11月27日。"
            quantity, basis = {
                "strategic_listing": ("上市流通的战略配售股份数量", "总股本"),
                "partial_listing": ("上市流通的部分限售股数量", "股份总数"),
                "listed_release": ("解除限售和上市流通的股份数量", "目前股本总数"),
                "rounded_other_capital": ("上市流通的战略配售股份数量", "流通股本"),
            }[scenario]
            body += f"\n本次{quantity}为2,034,800股，占公司{basis}的比例为0.024%。"
        elif scenario == "restricted_shares":
            title = "关于限制性股票解除限售股份上市流通的提示性公告"
            body = OPTION_UNLOCK_NOTICE.split("\n本次股票")[0] + (
                "\n本次解除限售的限制性股票的上市流通日为2026年11月27日。"
                "\n本次解除限售的限制性股票数量为2,034,800股，占目前公司总股本比例为0.024%。"
            )
        when = SYNC_SCOPE.cutoff if scenario == "same_day_date_only" else None
        notice = CommitAnnouncement(runtime, body, key="unlock", title=title, days=2, when=when)
        if scenario == "later_revision":
            runtime.material.register_disclosures((replace(notice, identity="revision", title=f"{title}的更正公告",
                published_at=SYNC_SCOPE.cutoff - timedelta(days=1), digest="a" * 64),))
    before = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
    runtime.inputs.accept_ratios(SYNC_SCOPE.identity, StructuredCompanyQuery("unlock", observed_at, day),
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(observation,)), SYNC_SCOPE.cutoff)
    assert (runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None) != before) is (
        scenario not in {"source_only", "prior_complete", "zero_ratio"}
    )
    verified = scenario in {"verified", "total_in_body", "restricted_shares", "strategic_listing", "partial_listing", "listed_release"}
    if verified:
        RunAnnouncementRound(runtime, transport)
    else:
        runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False, eligible_codes=SYNC_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(SYNC_SCOPE.cutoff))
    fact, = reader.read(SYNC_SCOPE.codes)
    assert fact.pending_document_count == 0
    assert not fact.risk_events and not fact.positive_events and physical == []
    with SQLiteSession(runtime.facts.path) as formal:
        valid = formal.run("SELECT source_key FROM company_input_receipt WHERE outcome='valid'").fetchall()
    if scenario == "prior_complete":
        assert not fact.unlock_schedule and not valid
        assert (fact.unlock_state, fact.unlock_checked_at, fact.unlock_coverage_end) == (
            prior.unlock_state, prior.unlock_checked_at, prior.unlock_coverage_end,
        )
        return
    assert fact.unlock_checked_at is None and fact.unlock_coverage_end is None
    if not verified:
        assert fact.unlock_schedule == () and fact.unlock_state is CompanyDataState.UNAVAILABLE
        assert not valid
        return
    assert fact.unlock_schedule == (replace(observation, ratio_pct=0.024),)
    assert fact.unlock_state is CompanyDataState.PARTIAL
    assert [row[0] for row in valid] == ["unlock"]
    assert any((review.scope, review.reason_code, review.evidence_id) == ("unlock", "window_incomplete", "unlock") for review in fact.review_reasons)
    link, = reader.read_document_links(SYNC_SCOPE.codes).links
    assert link.link.evidence_id == "unlock" and link.link.body_checked
    with SQLiteSession(runtime.material.path) as connection:
        assert connection.run("SELECT scope,reason_code FROM company_material_dependencies").require_one()[:] == ("unlock", "window_incomplete")
    head = reader.publication_identity()
    runtime._read_document = lambda digest: pytest.fail("proved_unlock_original_must_not_be_read_again")
    RunAnnouncementRound(runtime, transport)
    assert reader.publication_identity() == head and physical == []

    runtime.material.register_disclosures((replace(
        notice, identity="later-correction", title=f"{OPTION_UNLOCK_TITLE}的更正公告",
        published_at=SYNC_SCOPE.cutoff - timedelta(days=1), digest="c" * 64,
    ),))
    RunAnnouncementRound(runtime, transport)
    after_correction, = reader.read(SYNC_SCOPE.codes)
    assert after_correction.unlock_schedule == fact.unlock_schedule
    assert after_correction.unlock_state is CompanyDataState.PARTIAL and physical == []


def test_retained_new_original_reaches_normal_formal_reader_without_a_source_budget(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    item = CommitAnnouncement(runtime, ISSUER_INVESTIGATION)
    with transport:
        result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 0, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    fact, = reader.read(SYNC_SCOPE.codes)
    assert any(event.risk_type is CompanyRiskType.OFFICIAL_INVESTIGATION for event in fact.risk_events)
    assert fact.financial is None and fact.financial_state.value == "unavailable"
    assert fact.announcement_state.value == "partial" and not result.business_complete and physical == []
    with SQLiteSession(runtime.facts.path) as connection:
        assert connection.run("SELECT outcome FROM company_input_receipt WHERE source_key=? AND extraction_hash=?",
            (item.identity, runtime.facts.extraction_hash)).require_one()[0] == "valid"


def test_changed_risk_rules_recheck_selected_old_valid_body_once_even_when_still_ambiguous(tmp_path):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    held = "证券代码：600001\n关于控股股东被动减持股份的提示性公告\n公司控股股东所持股份被司法冻结，尚未收到法院的卖出裁定。" + DISCLOSURE_DETAIL
    notice = CommitAnnouncement(runtime, held, key="judicial", title="关于控股股东被动减持股份的提示性公告")
    investigation = CommitAnnouncement(runtime, ISSUER_INVESTIGATION)
    other = CommitAnnouncement(runtime, REPURCHASE_PLAN, key="repurchase", title="关于回购股份的公告")
    old = tuple(CompanyInputReceipt(item.source, item.identity, item.codes[0], item.digest, runtime.facts.extraction_hash,
        hashlib.sha256(body.encode()).digest(), cutoff - timedelta(hours=1), "valid", "earlier-rules")
        for item, body in ((notice, held), (investigation, ISSUER_INVESTIGATION), (other, REPURCHASE_PLAN)))
    runtime.normalized.publish_prepared(SYNC_SCOPE.codes, reader.read(SYNC_SCOPE.codes), (), old, (), cutoff,
        field_rules_hash=CompanyFieldProofRulesHash(), sources=tuple((item.source_key, item.source) for item in old))
    reads = []
    read_document = runtime._read_document
    def read(digest):
        reads.append(digest)
        return read_document(digest)
    runtime._read_document = read
    def prepare():
        runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False, eligible_codes=SYNC_SCOPE.codes,
            financial_query=BuildCompanyFinancialRoundQuery(cutoff))
    prepare()
    fact, = reader.read(SYNC_SCOPE.codes)
    risk, = fact.risk_events
    assert risk.risk_type is CompanyRiskType.OFFICIAL_INVESTIGATION and risk.evidence_ids == (investigation.identity,)
    assert any(review.evidence_id == "judicial" and review.reason_code == "conclusion_unverified"
        for review in fact.review_reasons)
    assert sorted(reads) == sorted(receipt.body_hash for receipt in old[:2])
    with SQLiteSession(runtime.facts.path) as formal:
        assert formal.run("SELECT COUNT(*) FROM company_input_receipt WHERE policy_id='earlier-rules' AND outcome='valid'").require_one()[0] == 3
        attempts = formal.run("SELECT source_key,body_hash,outcome,policy_id FROM company_input_receipt WHERE policy_id LIKE 'announcement_risk:%'")
        assert sorted(row[:] for row in attempts) == sorted(
            (receipt.source_key, receipt.body_hash, "field_attempted", "announcement_risk:" + CompanyFieldProofRulesHash().hex())
            for receipt in old[:2]
        )
    assert not physical
    head = reader.publication_identity()
    reads.clear()
    prepare()
    assert not reads and not physical and reader.publication_identity() == head


def _issuer_warning():
    title = "关于收到北京证监局警示函的公告"
    body = ("证券代码：600001\n证券简称：示例科技\n公告编号：2026-088\n" + title + "。本公司保证信息披露准确。"
        "北京示例科技股份有限公司于近日收到中国证券监督管理委员会北京监管局下发的《关于对北京示例科技股份有限公司、甲某"
        "采取出具警示函措施的决定》（［2026］244号）。根据有关规定，我局决定对你们采取出具警示函的行政监管措施。"
        "特此公告。北京示例科技股份有限公司董事会2026年11月16日")
    return title, body


@pytest.mark.parametrize("old_valid", [False, True])
def test_issuer_risk_adoption_separates_local_time_from_fixed_cutoff_and_recovers_exact_receipt(tmp_path, tmp_path_factory, monkeypatch, old_valid):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    adopted = cutoff + timedelta(hours=1)
    runtime.facts._adoption_clock = lambda: adopted
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    title, body = _issuer_warning()
    notice = CommitAnnouncement(runtime, body, key="adoption", title=title)
    if old_valid:
        original = CompanyInputReceipt(notice.source, notice.identity, notice.codes[0], notice.digest, runtime.facts.extraction_hash,
            hashlib.sha256(body.encode()).digest(), cutoff - timedelta(hours=1), "valid", "earlier-rules")
        runtime.normalized.publish_prepared(SYNC_SCOPE.codes, reader.read(SYNC_SCOPE.codes), (), (original,), (), cutoff,
            field_rules_hash=CompanyFieldProofRulesHash(), sources=((original.source_key, original.source),))
    def prepare():
        return runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False,
            eligible_codes=SYNC_SCOPE.codes, financial_query=BuildCompanyFinancialRoundQuery(cutoff))
    def fail_after_staging(*args, **kwargs):
        raise InterruptedError("staging_committed")
    with monkeypatch.context() as patch:
        patch.setattr(runtime.facts, "publish", fail_after_staging)
        with pytest.raises(InterruptedError, match="staging_committed"):
            prepare()
    assert not reader.read(SYNC_SCOPE.codes)[0].risk_events
    formal_at = adopted + timedelta(days=1)
    runtime.facts._adoption_clock = lambda: formal_at
    prepare()
    fact, = reader.read(SYNC_SCOPE.codes)
    risk, = fact.risk_events
    assert risk.risk_level == 1 and risk.effective_at == notice.published_at
    assert fact.checked_at == cutoff and fact.published_at == formal_at
    with SQLiteSession(runtime.facts.path) as conn:
        adoption, = conn.run("SELECT published_at FROM company_input_receipt WHERE policy_id GLOB 'formal_risk_adoption:*'").fetchall()
        assert RequireCompanyTime(adoption[0]) == formal_at
        receipt_times = {row[0]: RequireCompanyTime(row[1]) for row in conn.run(
            "SELECT outcome,published_at FROM company_input_receipt WHERE source_key='adoption' AND policy_id NOT GLOB 'formal_risk_adoption:*'")}
    assert receipt_times == ({"valid": cutoff - timedelta(hours=1), "field_attempted": cutoff} if old_valid else {"valid": cutoff})
    with SQLiteSession(runtime.material.path) as conn:
        assert conn.run("SELECT count(*) FROM company_input_receipt WHERE policy_id GLOB 'formal_risk_adoption:*'").require_one()[0] == 0
    head = reader.publication_identity()
    assert not prepare().changed_codes and head == reader.publication_identity() and not physical
    with SQLiteSession(runtime.facts.path) as conn:
        scope = conn.run("SELECT substr(policy_id,length('formal_risk_adoption:')+1) FROM company_input_receipt WHERE policy_id GLOB 'formal_risk_adoption:*'").require_one()[0]
    with SQLiteSession(runtime.material.path) as conn:
        conn.run("UPDATE company_round_intent SET confirmed_content_hash=NULL WHERE scope=?", (scope,))
    assert runtime.normalized.recover_publication_seal() and reader.read(SYNC_SCOPE.codes)[0] == fact
    _assert_seeded_risk_keeps_original_visibility(runtime, fact, tmp_path_factory.mktemp("seeded-risk"))
    with SQLiteSession(runtime.facts.path) as conn:
        conn.run("DELETE FROM company_input_receipt WHERE policy_id GLOB 'formal_risk_adoption:*'")
    runtime.facts.publish_file()
    with pytest.raises(ValueError, match="company_risk_adoption_confirmation_missing"):
        reader.read(SYNC_SCOPE.codes)
    with SQLiteSession(runtime.material.path) as conn:
        conn.run("UPDATE company_round_intent SET confirmed_content_hash=NULL WHERE scope=?", (scope,))
    with pytest.raises(ValueError, match="company_normalization_confirmation_changed"):
        runtime.normalized.recover_publication_seal()


@pytest.mark.parametrize("fault", ("none", "staged", "missing_receipt", "wrong_generation"))
def test_repeated_directory_preserves_exact_warning_proof_and_resumes_original_intent(tmp_path, monkeypatch, fault):
    from trader.download.infra import company_facts_index

    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.facts._adoption_clock = lambda: cutoff + timedelta(hours=1)
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    title, body = _issuer_warning()
    CommitAnnouncement(runtime, body, key="adoption", title=title)
    runtime.prepare_local(SYNC_SCOPE, check=lambda: None, cancel_requested=lambda: False,
        eligible_codes=SYNC_SCOPE.codes, financial_query=BuildCompanyFinancialRoundQuery(cutoff))
    checked, = reader.read_document_links(SYNC_SCOPE.codes).links
    assert checked.link.body_checked
    directory = replace(checked, link=replace(checked.link, body_checked=False))
    with SQLiteSession(runtime.facts.path) as formal:
        witnesses = ReadCompanyEvidenceAdoptionWitnesses(formal)
        assert len(witnesses) == 1
        if fault == "missing_receipt":
            formal.run("DELETE FROM company_input_receipt WHERE source_key='adoption' AND outcome='valid'")
    with SQLiteSession(runtime.material.path) as source:
        fact, = ReadCompanyFactRows(source, SYNC_SCOPE.codes)
        if fault == "missing_receipt":
            source.run("DELETE FROM company_input_receipt WHERE source_key='adoption' AND outcome='valid'")
    def publish():
        runtime.normalized.publish_prepared(SYNC_SCOPE.codes, (replace(fact, pending_document_count=1),),
            (), (), (directory,), cutoff, field_rules_hash=CompanyFieldProofRulesHash())

    if fault == "missing_receipt":
        with pytest.raises(ValueError, match="company_document_link_receipt_missing"):
            publish()
        return
    if fault == "none":
        publish()
    else:
        # Reproduce a directory-only staged link, interrupted before the formal transaction.
        with monkeypatch.context() as patch:
            patch.setattr(company_facts_index, "PreserveCheckedCompanyLinks", lambda _c, _p, links, _h: links)
            with pytest.raises(ValueError, match="company_risk_adoption_material_missing"):
                publish()
        assert runtime.normalized.has_pending_publication()
        if fault == "wrong_generation":
            with SQLiteSession(runtime.material.path) as source:
                source.run("UPDATE company_round_intent SET generation=zeroblob(32) WHERE confirmed_content_hash IS NULL")
            with pytest.raises(ValueError, match="company_normalization_generation_changed"):
                runtime.normalized.resume_prepared_fields(cutoff)
            assert runtime.normalized.has_pending_publication()
            return
        runtime.normalized.resume_prepared_fields(cutoff)
        with SQLiteSession(runtime.material.path) as source:
            source.run("""UPDATE company_round_intent SET confirmed_content_hash=NULL
                WHERE confirmed_content_hash=?""", (bytes.fromhex(reader.publication_identity()),))
        assert runtime.normalized.recover_publication_seal()
    assert not runtime.normalized.has_pending_publication()
    assert reader.read_document_links(SYNC_SCOPE.codes).links == (checked,)
    assert reader.read(SYNC_SCOPE.codes)[0].pending_document_count == 1
    with SQLiteSession(runtime.facts.path) as formal:
        assert ReadCompanyEvidenceAdoptionWitnesses(formal) == witnesses
    assert not physical


def _assert_seeded_risk_keeps_original_visibility(runtime, fact, directory):
    from scripts.download.company.company_field_replay import PrepareCompanyNormalNamespace
    from scripts.download.company.company_research_baseline import ReadCompanyResearchBaseline
    from trader.download.infra.company_facts_reader import SQLiteCompanyEvidenceReader
    from trader.infra.settings.data_paths import DataPaths

    policy = SQLitePolicyFixture()
    with SQLiteSession(runtime.facts.path, sqlite_policy=policy) as formal:
        captured = ReadCompanyNormalizationBaseline(formal)
    witness, = captured.evidence_adoptions
    assert witness.published_at == fact.published_at
    research = ReadCompanyResearchBaseline(runtime.material.path, runtime.facts.path, runtime.material._documents,
        event_policy=runtime._event_policy, sqlite_policy=policy, check=lambda: None, cancel_requested=lambda: False)
    assert research.consumer_facts == (fact,) and research.baseline.evidence_adoptions == (witness,)
    for name, baseline in (("research", research.baseline), ("snapshot", captured)):
        copy, reader, _, _ = BuildCompanyRuntime(directory / name)
        copy.normalized.initialize()
        copy.normalized.seed(baseline)
        head = reader.publication_identity()
        assert reader.read(SYNC_SCOPE.codes) == (fact,)
        copy.normalized.seed(baseline)
        assert reader.publication_identity() == head
        for path, expected in ((copy.facts.path, (witness,)), (copy.material.path, ())):
            with SQLiteSession(path, sqlite_policy=policy) as conn:
                assert ReadCompanyEvidenceAdoptionWitnesses(conn) == expected
        with SQLiteSession(copy.material.path, sqlite_policy=policy) as conn:
            conn.run("UPDATE company_normalization_seed SET complete=0 WHERE singleton=1")
        copy.normalized.seed(baseline)
        assert reader.publication_identity() == head and reader.read(SYNC_SCOPE.codes) == (fact,)
    target = directory / "namespace"
    report = PrepareCompanyNormalNamespace(original_facts_path=runtime.facts.path, proven_facts_path=runtime.facts.path,
        collection_path=runtime.material.path, documents=(runtime.material._documents,), directory=target,
        event_policy=runtime._event_policy, sqlite_policy=policy, budget_seconds=30)
    assert report["reader_equal"] and report["original_risks_preserved"] and report["network_requests"] == 0
    reader = SQLiteCompanyEvidenceReader(DataPaths(target).company, event_policy=runtime._event_policy, sqlite_policy=policy)
    assert reader.read(SYNC_SCOPE.codes) == (fact,)


def test_employee_option_reaches_formal_fields_without_awards_or_repeat_reads(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    body = "证券代码：600001 公告编号：2026-103\n本公司首次回购公司股份15万股，占公司总股本比例为0.0258%。\n"
    body += "回购用途\n□减少注册资本\n√用于员工持股计划或股权激励\n□用于转换公司可转债\n回购股份用于员工持股计划，后续另行披露。" + DISCLOSURE_DETAIL
    CommitAnnouncement(runtime, body, key="employee", title="关于首次回购公司股份的公告")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    event, = fact.positive_events
    assert event.measurements.purpose.value == "employee_plan"
    assert event.positive_level == 0 and event.level_milestones == ()
    fields = reader.read_fields(SYNC_SCOPE.codes).results
    purpose, = (field for field in fields if field.field == "repurchase_purpose")
    assert purpose.state == "verified" and purpose.value == "employee_plan"
    assert purpose.evidence[0].quote == "用于员工持股计划，"
    head = reader.publication_identity()
    runtime._read_document = lambda digest: pytest.fail("unchanged_purpose_must_not_read_body_again")
    RunAnnouncementRound(runtime, transport)
    assert reader.publication_identity() == head and physical == []


@pytest.mark.parametrize("body", (ISSUER_INVESTIGATION.replace("600001", "600002"), ISSUER_INVESTIGATION.replace("证券代码：600001\n", ""),
    ISSUER_INVESTIGATION.replace("证券代码：600001", "证券代码：600001 证券代码：600002")))
def test_missing_or_other_issuer_header_cannot_publish_risk_or_valid_receipt(tmp_path, body):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, body)
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    assert fact.risk_events == ()
    assert any(review.reason_code == "subject_unverified" for review in fact.review_reasons)
    with SQLiteSession(runtime.facts.path) as connection:
        assert connection.run("SELECT COUNT(*) FROM company_input_receipt WHERE outcome='valid'").require_one()[0] == 0


@pytest.mark.parametrize("verified", (False, True))
def test_revised_directory_only_announcement_publishes_one_link_with_exact_receipt(tmp_path, verified):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    wrong_issuer = ISSUER_INVESTIGATION.replace("600001", "600002")
    original = CommitAnnouncement(runtime, wrong_issuer)
    RunAnnouncementRound(runtime, transport)
    original_link, = reader.read_document_links(SYNC_SCOPE.codes).links
    assert original_link.record_hash == original.digest and not original_link.link.body_checked

    revision = CommitAnnouncement(runtime, ISSUER_INVESTIGATION if verified else wrong_issuer + DISCLOSURE_DETAIL)
    RunAnnouncementRound(runtime, transport)
    link, = reader.read_document_links(SYNC_SCOPE.codes).links
    if verified:
        assert link.record_hash == revision.digest and link.link.body_checked
    else:
        assert link == original_link
    with SQLiteSession(runtime.facts.path) as formal:
        receipts = formal.run(
            "SELECT record_hash,outcome FROM company_input_receipt WHERE code=? AND source=? AND source_key=? AND extraction_hash=?",
            (link.code, link.source, link.link.evidence_id, runtime.facts.extraction_hash),
        )
        assert dict(receipts) == {
            original.digest: "directory_observed",
            revision.digest: "valid" if verified else "directory_observed",
        }
    head = reader.publication_identity()
    RunAnnouncementRound(runtime, transport)
    assert reader.publication_identity() == head and reader.read_document_links(SYNC_SCOPE.codes).links == (link,)
    assert physical == []


def test_changed_same_supplier_identity_cannot_clear_previous_risk(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, ISSUER_INVESTIGATION)
    RunAnnouncementRound(runtime, transport)
    previous, = reader.read(SYNC_SCOPE.codes)
    previous_link, = reader.read_document_links(SYNC_SCOPE.codes).links
    assert previous_link.link.body_checked
    CommitAnnouncement(runtime, ISSUER_INVESTIGATION.replace("决定对本公司立案调查", "决定终止对本公司调查"))
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    assert reader.read_document_links(SYNC_SCOPE.codes).links == (previous_link,)
    assert fact.risk_events == previous.risk_events
    assert any(review.reason_code == "revision_pending" for review in fact.review_reasons)


def test_verified_negative_original_is_not_a_clear_risk_baseline(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, "证券代码：600001 公告编号：2026-001\n关于立案事项的说明\n本公司未被立案，不涉及立案。" + DISCLOSURE_DETAIL,
        title="关于立案事项的说明")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    assert not fact.risk_events and fact.announcement_state.value == "partial"
    assert any(review.reason_code == "initial_risk_state_unverified" for review in fact.review_reasons)


def test_watermark_includes_risk_positive_and_review_evidence_for_selected_issuers(tmp_path):
    from trader.download.infra.company_sync_runtime import _field_dependencies

    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, ISSUER_INVESTIGATION)
    CommitAnnouncement(runtime, REPURCHASE_PLAN, key="plan", title="关于回购股份的公告", days=2)
    CommitAnnouncement(runtime, REPURCHASE_PROGRESS, key="progress", title="关于回购股份进展的公告")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    assert fact.risk_events and fact.positive_events
    expected = {key for event in fact.risk_events + fact.positive_events for key in event.evidence_ids}
    expected.update(review.evidence_id for review in fact.review_reasons if review.evidence_id is not None)
    with SQLiteSession(runtime.facts.path, sqlite_policy=SQLitePolicyFixture()) as formal:
        formal.run("INSERT INTO company_evidence_ref(source,source_key) VALUES(1,'review-only')")
        formal.run("""INSERT INTO company_review(code,scope,reason,evidence_id,detected_at)
            SELECT f.code,1,1,r.id,f.published_at FROM company_facts f CROSS JOIN company_evidence_ref r
            WHERE f.code=? AND r.source_key='review-only'""", (fact.code,))
        assert _field_dependencies(formal, SYNC_SCOPE.codes).evidence == expected | {"review-only"}
        assert not _field_dependencies(formal, ("600002",)).evidence


def test_changed_positive_original_preserves_value_but_suspends_scoring_eligibility(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, REPURCHASE_PLAN, key="plan", title="关于回购股份的公告", days=2)
    CommitAnnouncement(runtime, REPURCHASE_PROGRESS, key="progress", title="关于回购股份进展的公告")
    RunAnnouncementRound(runtime, transport)
    previous, = reader.read(SYNC_SCOPE.codes)[0].positive_events
    assert previous.positive_level > 0
    CommitAnnouncement(runtime, REPURCHASE_PROGRESS.replace("0.2%", "0.3%"), key="progress", title="关于回购股份进展的公告")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    event, = fact.positive_events
    assert event.event_id == previous.event_id and event.measurements == previous.measurements
    assert event.positive_level == 0 and event.not_eligible_reason == "revision_pending"
    assert any(review.scope == "positive" and review.reason_code == "revision_pending" for review in fact.review_reasons)


def test_verified_closure_keeps_case_and_original_evidence_without_effective_risk(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    CommitAnnouncement(runtime, ISSUER_INVESTIGATION.replace("《立案告知书》", "《立案告知书〔2026〕调查1号》"), days=2)
    RunAnnouncementRound(runtime, transport)
    CommitAnnouncement(runtime, "证券代码：600001 公告编号：2026-002\n关于调查终结的公告\n本公司收到证监会〔2026〕调查1号通知，调查终结。" + DISCLOSURE_DETAIL,
        key="closure", title="关于调查终结的公告")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    event, = fact.risk_events
    assert event.status is CompanyEventStatus.RESOLVED and event.evidence_ids == ("investigation", "closure")
    assert not IsCompanyRiskEffective(event, SYNC_SCOPE.cutoff)
    assert any(review.reason_code == "initial_risk_state_unverified" for review in fact.review_reasons)


@pytest.mark.parametrize("progress_first", (False, True))
def test_number_bound_progress_publishes_field_even_if_parent_arrives_later(tmp_path, progress_first):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    if progress_first:
        CommitAnnouncement(runtime, REPURCHASE_PROGRESS, key="progress", title="关于回购股份进展的公告")
        RunAnnouncementRound(runtime, transport)
        assert any(review.reason_code == "progress_unlinked" for review in reader.read(SYNC_SCOPE.codes)[0].review_reasons)
    CommitAnnouncement(runtime, REPURCHASE_PLAN, key="plan", title="关于回购股份的公告", days=2)
    RunAnnouncementRound(runtime, transport)
    if not progress_first:
        CommitAnnouncement(runtime, REPURCHASE_PROGRESS, key="progress", title="关于回购股份进展的公告")
    RunAnnouncementRound(runtime, transport)
    fact, = reader.read(SYNC_SCOPE.codes)
    event, = fact.positive_events
    assert event.evidence_ids == ("plan", "progress") and event.measurements.actual_ratio_pct == 0.2
    assert not any(review.reason_code == "progress_unlinked" for review in fact.review_reasons)
    fields = reader.read_fields(SYNC_SCOPE.codes).results
    assert any(field.field == "actual_pct" and field.state == "verified" and field.value == 0.2 for field in fields)
    head = reader.publication_identity()
    runtime._read_document = lambda digest: pytest.fail("unchanged_round_must_not_read_bodies")
    RunAnnouncementRound(runtime, transport)
    assert reader.publication_identity() == head and physical == []


def test_more_than_one_local_batch_converges_without_skipping_retained_documents(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    for number in range(17):
        CommitAnnouncement(runtime, ISSUER_INVESTIGATION.replace("2026-001", f"2026-{number + 1:03}"), key=f"case-{number}")
    RunAnnouncementRound(runtime, transport)
    with SQLiteSession(runtime.facts.path) as connection:
        assert connection.run("SELECT COUNT(*) FROM company_input_receipt WHERE outcome='valid'").require_one()[0] == 17
    assert reader.read(SYNC_SCOPE.codes)[0].pending_document_count == 0
