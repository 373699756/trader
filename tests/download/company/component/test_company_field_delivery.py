"""Published source fields share fact identity, transaction and restart semantics."""

import hashlib
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company import company_evidence as fixtures
from tests.helpers.download.company_resources import (
    CompanyDocumentFilesFixture,
    SQLiteCompanyEvidenceReaderFixture,
    SQLiteCompanyFactsIndexFixture,
)
from tests.helpers.download.configuration import CompanyEventPolicyFixture
from trader.download.domain.company_event_extraction import ExtractCompanyLinkCandidate
from trader.download.domain.company_events import CompanyEventStatus, CompanyPositiveStatus, CompanySubject
from trader.download.domain.company_evidence import (
    CompanyDocument,
    CompanyEvidenceInput,
    CompanyFinancial,
    CompanyRatio,
    DisclosurePage,
    DisclosurePartition,
)
from trader.download.domain.company_facts import CompileCompanyFacts
from trader.download.infra import company_facts_index, company_field_publication
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyInputReceipt, ReadCompanyPublicationIdentity
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash, PrepareCompanyFieldResults
from trader.download.infra.company_field_result_rows import ReadCompanyFieldResults
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession

_AT = fixtures.NOW
_DETAIL = "本公告仅说明本次事项的实际执行情况。相关安排已经正式披露，公司将根据实际执行情况及时披露后续进度。"
_TEXT = (
    "证券代码：600001\n本公告披露本次回购的实际执行情况，相关信息请以正式公告为准。\n"
    "本公司首次回购股份100万股，占公司总股本的比例为0.3%。\n"
    "回购股份用于注销。\n" + _DETAIL
)
_CONTRACT = (
    "本公司已签订正式合同，合同已生效。\n合同金额人民币2亿元（不含税）。\n"
    "2025年度营业收入人民币10亿元（不含税）。\n2025年年度报告于2026年4月1日披露。"
)


def _put(index, text=_TEXT, *, identity="field-delivery", digest="field-record", title="关于首次回购公司股份的公告"):
    item = fixtures.DisclosureFixture(identity, title, digest=digest)
    partition = DisclosurePartition("sse", item.published_at.date(), item.published_at.date())
    index.commit_page(partition, DisclosurePage((item,), 1, False), _AT)
    extraction = fixtures.DocumentExtraction(text)
    assert extraction.text == text, "the fixture must not duplicate the actual statement to meet a text minimum"
    assert index.commit_document(item, extraction, _AT)
    return CompanyDocument(item, text, True)


def _reader(index):
    return SQLiteCompanyEvidenceReaderFixture(index.facts_path)


def test_formal_company_totals_separate_verified_no_event_from_missing_coverage(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    policy = CompanyEventPolicyFixture()
    today = _AT.date()
    complete_report = CompanyFinancial("600001", today - timedelta(days=90), _AT - timedelta(days=2),
        1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 10.0, 8.0)
    latest_report = replace(complete_report, report_date=today - timedelta(days=30),
        published_at=_AT - timedelta(days=1), basic_eps=None, parent_net_profit=-10.0, core_net_profit=None)
    source = CompanyEvidenceInput(
        "600001", _AT, today - timedelta(days=365), today, "coverage",
        (), True, (complete_report, latest_report), CompanyRatio("600001", today, 0), (), True, (), False, (),
        unlock_checked_at=_AT, unlock_coverage_end=today + timedelta(days=policy.unlock_days),
    )
    partial_report = CompanyFinancial("600002", today - timedelta(days=30), _AT,
        0.0, None, None, None, None, None, None, 0.0)
    with_event = replace(source, code="600002", pledge=CompanyRatio("600002", today, 12),
        financials=(partial_report,), unlocks=(CompanyRatio("600002", today + timedelta(days=1), 5),),
        announcement_complete=False)
    short_window = replace(source, code="600003", financials=(), pledge=None, unlock_coverage_end=today + timedelta(days=20))
    outside_scope = replace(source, code="600004", financials=(replace(complete_report, code="600004"),),
        pledge=CompanyRatio("600004", today, 0))
    writer.publish(tuple(CompileCompanyFacts(item, policy) for item in (
        source, with_event, short_window, outside_scope,
    )), {}, _identity(index), _AT)
    requested = ("600001", "600002", "600003", "600005")
    totals = _reader(index).read_field_counts(codes=requested, as_of=_AT)
    assert totals is not None and totals.coverage is not None
    coverage = totals.coverage
    assert coverage.stocks == 4
    assert dict(coverage.financial_fields) == {
        "basic_eps": 2, "book_value_per_share": 1, "revenue_growth_pct": 1, "net_profit_growth_pct": 1,
        "core_profit_growth_pct": 1, "roe_pct": 1, "parent_net_profit": 1, "core_net_profit": 1,
    }
    assert coverage.financial_complete == coverage.latest_profit_values == 0
    assert coverage.recommendation_expected == 44 and coverage.recommendation_missing == 29
    assert (coverage.pledge_with_value, coverage.pledge_without_event) == (1, 1)
    assert (coverage.unlock_with_event, coverage.unlock_without_event) == (1, 1)
    assert (coverage.announcement_complete, coverage.announcement_partial) == (2, 1)
    assert (coverage.announcements.without_event, coverage.announcements.unknown) == (2, 2)
    assert (coverage.financial.verified, coverage.financial.unknown) == (0, 4)
    before_latest = _reader(index).read_field_counts(codes=requested, as_of=_AT - timedelta(days=2))
    assert before_latest is not None and before_latest.coverage is not None
    assert before_latest.coverage.latest_profit_values == 1
    read_later = _reader(index).read_field_counts(codes=requested, as_of=_AT + timedelta(days=1))
    assert read_later is not None and read_later.coverage is not None
    assert (read_later.coverage.unlock_with_event, read_later.coverage.unlock_without_event) == (0, 0)
    assert read_later.coverage.announcements.unknown == 4


def test_formal_failures_are_disjoint_from_unverified_sources_and_counted_per_issuer(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    policy = CompanyEventPolicyFixture()
    source = CompanyEvidenceInput(
        "600001", _AT, _AT.date() - timedelta(days=365), _AT.date(), "coverage",
        (), False, (), None, (), False, (), False,
        ("pledge:timeout", "pledge:access_denied", "financial:schema_invalid",
         "unlock:window_incomplete", "announcements:initial_risk_state_unverified"),
    )
    writer.publish((CompileCompanyFacts(source, policy),), {}, _identity(index), _AT)
    totals = _reader(index).read_field_counts(codes=("600001", "600001", "600002"), as_of=_AT)
    assert totals is not None and totals.coverage is not None
    for counts in (totals.coverage.pledge, totals.coverage.financial):
        assert (counts.expected, counts.verified, counts.without_event, counts.failed, counts.unknown) == (2, 0, 0, 1, 1)
    for counts in (totals.coverage.unlock, totals.coverage.announcements):
        assert (counts.expected, counts.failed, counts.unknown) == (2, 0, 2)


def _identity(index):
    with SQLiteSession(index.facts_path, SQLiteConnectionOptions(read_only=True)) as connection:
        return ReadCompanyPublicationIdentity(connection)


def test_formal_event_value_absence_is_independent_of_pending_proof_status(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    _put(index, _TEXT.replace("回购股份用于注销。\n", ""))
    codes = ("600001",)
    index.publish(codes, _AT)
    reader = _reader(index)
    fields = reader.read_fields(codes).results
    actual = next(field for field in fields if field.field == "actual_pct")
    purpose = next(field for field in fields if field.field == "repurchase_purpose")
    assert actual.value == 0.3 and purpose.value is None

    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish((), {}, _identity(index), _AT, field_results=(
        replace(actual, state="pending_publication", reason="field_evidence_required", evidence=()), purpose,
    ), field_rules_hash=CompanyFieldProofRulesHash())
    totals = reader.read_field_counts(codes=codes, as_of=_AT)
    assert totals is not None and totals.coverage is not None
    fields_coverage = totals.coverage.other_fields
    assert fields_coverage.pending == fields_coverage.applicable == 2
    assert fields_coverage.missing_values == 1
    actual_counts, purpose_counts = totals.coverage.other_field_counts
    assert actual_counts[0] == "actual_pct" and actual_counts[1].pending == 1 and actual_counts[1].missing_values == 0
    assert purpose_counts[0] == "repurchase_purpose" and purpose_counts[1].pending == purpose_counts[1].missing_values == 1


def _receipts(index, *, ordinary_only=False):
    with SQLiteSession(index.facts_path, SQLiteConnectionOptions(read_only=True)) as connection:
        return tuple(tuple(row) for row in connection.run(
            "SELECT * FROM company_input_receipt "
            + ("WHERE outcome='valid' " if ordinary_only else "")
            + "ORDER BY source,source_key,code,record_hash,extraction_hash"
        ))


def _logical_state(index):
    with SQLiteSession(index.facts_path, SQLiteConnectionOptions(read_only=True)) as connection:
        return (
            ReadCompanyPublicationIdentity(connection),
            ReadCompanyFactRows(connection, ("600001",)),
            ReadCompanyFieldResults(connection, ("600001",)),
            tuple(tuple(row) for row in connection.run(
                "SELECT * FROM company_input_receipt ORDER BY source,source_key,code,record_hash,extraction_hash"
            )),
        )


def _prepare(index, facts, documents):
    with SQLiteSession(index.path, SQLiteConnectionOptions(read_only=True)) as collected, SQLiteSession(
        index.facts_path, SQLiteConnectionOptions(read_only=True),
    ) as formal:
        return PrepareCompanyFieldResults(
            collected,
            formal,
            facts,
            documents,
            observed_at=_AT,
            extraction_hash=ReadCompanyPublicationIdentity(formal).extraction_hash,
            event_policy=CompanyEventPolicyFixture(),
            read_document=CompanyDocumentFilesFixture(index.path.parent / "text").read,
        )


def test_actual_rule_content_change_reproves_old_named_proofs_and_attempts_before_reuse(tmp_path, monkeypatch):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index)
    index.publish(document.disclosure.codes, _AT)
    before = _reader(index).read(document.disclosure.codes)[0]
    old_hash = CompanyFieldProofRulesHash()
    monkeypatch.setattr(company_field_publication, "COMPANY_FIELD_RULES", tuple(
        pair for pair in company_field_publication.COMPANY_FIELD_RULES if pair[0] != "end_date"
    ))
    current_hash = CompanyFieldProofRulesHash()
    assert current_hash != old_hash
    with pytest.raises(ValueError, match="company_field_rules_unreproved"):
        _reader(index).read_fields(document.disclosure.codes)
    with pytest.raises(ValueError, match="company_field_rules_unreproved"):
        _reader(index).read_field_counts()
    reads = []
    files = CompanyDocumentFilesFixture(index.path.parent / "text")

    def read_body(digest):
        reads.append(digest)
        return files.read(digest)

    with SQLiteSession(index.path, SQLiteConnectionOptions(read_only=True)) as collected, SQLiteSession(
        index.facts_path, SQLiteConnectionOptions(read_only=True),
    ) as formal:
        prepared = PrepareCompanyFieldResults(collected, formal, before, (), observed_at=_AT,
            extraction_hash=_identity(index).extraction_hash, event_policy=CompanyEventPolicyFixture(),
            read_document=read_body)
    assert reads and all(item.state == "verified" for item in prepared.results)
    assert prepared.receipts and all(current_hash.hex() in item.policy_id for item in prepared.receipts)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish((), {}, _identity(index), _AT, field_results=prepared.results,
        field_rules_hash=current_hash, receipts=prepared.receipts)
    assert _reader(index).read_fields(document.disclosure.codes).results == prepared.results
    assert _prepare(index, before, ()).receipts == ()
    assert _reader(index).read(document.disclosure.codes) == (before,)


def test_reduction_fields_publish_with_risk_facts_and_reuse_without_reading_body(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index, (
        "本公司控股股东拟减持股份，占公司总股本的比例为2%。\n"
        "减持期间为2026年10月28日至2026年11月28日。\n" + _DETAIL
    ), identity="reduction-proof", title="控股股东减持计划公告")
    index.publish(("600001",), _AT)
    reader = _reader(index)
    before = reader.read(("600001",))
    risk, = before[0].risk_events
    assert risk.status is CompanyEventStatus.ONGOING
    snapshot = reader.read_fields(("600001",))
    fields = snapshot.results
    verified = {item.field for item in fields if item.state == "verified"}
    assert verified == {"start_date", "end_date", "planned_pct"}
    totals = reader.read_field_counts()
    assert totals is not None and totals.publication_hash == snapshot.publication_hash
    assert totals.verified == 3 and totals.not_applicable == 1
    assert totals.present_unverified == totals.other_pending == totals.not_disclosed == totals.pending_documents == 0
    scoped = reader.read_field_counts(codes=("600001",), as_of=_AT)
    assert scoped is not None and scoped.coverage is not None
    assert scoped.coverage.reduction_fields.applicable == scoped.coverage.reduction_fields.verified == 3
    assert scoped.coverage.reduction_fields.not_applicable == 1
    counts = dict(scoped.coverage.reduction_field_counts)
    assert {name for name, field_counts in counts.items() if field_counts.verified} == verified
    assert counts["completion_disclosed_at"].applicable == 0 and counts["completion_disclosed_at"].not_applicable == 1
    assert scoped.coverage.other_fields.applicable == 0
    assert all(proof.source_key == document.disclosure.identity for item in fields for proof in item.evidence)
    valid = _receipts(index, ordinary_only=True)

    def unexpected_read(_digest):
        raise AssertionError("unchanged field proofs must not read the full body again")

    with SQLiteSession(index.path, SQLiteConnectionOptions(read_only=True)) as collected, SQLiteSession(
        index.facts_path, SQLiteConnectionOptions(read_only=True),
    ) as formal:
        publication = PrepareCompanyFieldResults(
            collected, formal, before[0], (), observed_at=_AT,
            extraction_hash=ReadCompanyPublicationIdentity(formal).extraction_hash, event_policy=CompanyEventPolicyFixture(),
            read_document=unexpected_read,
        )
    assert {item.field: item for item in publication.results} == {item.field: item for item in fields}
    assert not publication.receipts
    assert _receipts(index, ordinary_only=True) == valid
    assert reader.read(("600001",)) == before


@pytest.mark.parametrize("mismatch", ("missing", "source", "source_key", "code", "record", "body", "extraction", "outcome"))
def test_cached_verified_fields_require_the_exact_current_valid_receipt(tmp_path, mismatch):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index)
    index.publish(document.disclosure.codes, _AT)
    reader = _reader(index)
    facts, = reader.read(document.disclosure.codes)
    before = reader.read_fields(document.disclosure.codes).results
    assert before and all(item.state == "verified" for item in before)
    with SQLiteSession(index.facts_path) as formal:
        if mismatch == "missing":
            formal.run("DELETE FROM company_input_receipt WHERE source_key=? AND outcome='valid'", (document.disclosure.identity,))
        else:
            columns = {
                "source": ("source", "exchange_disclosure"),
                "source_key": ("source_key", "other-document"),
                "code": ("code", "600002"),
                "record": ("record_hash", "different-record"),
                "body": ("body_hash", b"b" * 32),
                "extraction": ("extraction_hash", b"e" * 32),
                "outcome": ("outcome", "field_attempted"),
            }
            column, value = columns[mismatch]
            formal.run(f"UPDATE company_input_receipt SET {column}=? WHERE source_key=? AND outcome='valid'",
                       (value, document.disclosure.identity))
    before_prepare = _logical_state(index)
    prepared = _prepare(index, facts, ())
    assert tuple((item.event_id, item.field, item.value) for item in prepared.results) == tuple(
        (item.event_id, item.field, item.value) for item in before
    )
    assert all(item.state == "present_unverified" and not item.evidence for item in prepared.results)
    assert not prepared.receipts
    assert _logical_state(index) == before_prepare and before_prepare[1] == (facts,)


def test_completion_proof_requires_unique_formally_linked_resolved_plan(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    _put(index, "本公司控股股东拟减持股份，占公司总股本的比例为2%。本公告为正式预披露信息。" + _DETAIL,
         identity="reduction-plan", title="控股股东减持计划公告")
    index.publish(("600001",), _AT)
    _put(index, "本公司控股股东根据公告reduction-plan，本次减持计划已实施完毕。本公告为正式结果披露。" + _DETAIL,
         identity="reduction-end", title="控股股东减持计划实施完毕公告")
    index.publish(("600001",), _AT)
    fact, = _reader(index).read(("600001",))
    risk, = fact.risk_events
    assert risk.status is CompanyEventStatus.RESOLVED
    conclusion, = (item for item in _reader(index).read_fields(("600001",)).results
                   if item.field == "completion_disclosed_at")
    assert conclusion.state == "verified" and conclusion.value == risk.resolved_at == _AT
    assert conclusion.evidence[0].source_key == "reduction-end"
    assert risk.expires_at == _AT + timedelta(days=90)




def test_all_contract_source_fields_publish_and_second_publication_reuses_proofs(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    _put(index, _CONTRACT + _DETAIL, identity="contract-proof", title="关于签订重大合同的公告")
    index.publish(("600001",), _AT)
    fields = _reader(index).read_fields(("600001",)).results
    assert len(fields) == 6 and all(item.state == "verified" for item in fields)
    scoped = _reader(index).read_field_counts(codes=("600001", "600002"), as_of=_AT)
    assert scoped is not None and scoped.coverage is not None
    assert scoped.coverage.other_fields.applicable == scoped.coverage.other_fields.verified == 6
    assert scoped.coverage.reduction_fields.applicable == 0
    outside = _reader(index).read_field_counts(codes=("600002",), as_of=_AT)
    assert outside is not None and outside.coverage is not None
    assert outside.coverage.other_fields.applicable == 0
    ratio, = (item for item in fields if item.field == "contract_revenue_pct")
    assert ratio.value == 20 and len(ratio.evidence) == 3
    identity = _identity(index)
    index.prepare_and_publish(("600001",), _AT)
    index.publish(("600001",), _AT)
    assert _identity(index) == identity
    assert _reader(index).read_fields(("600001",)).results == fields


@pytest.mark.parametrize(("statement", "known_amount"), (
    (_CONTRACT.replace("2亿元", "2亿元至3亿元"), False),
    (_CONTRACT.replace("2亿元", "2亿元另加人民币100万元"), False),
    (_CONTRACT + "本合同金额占公司2025年度营业收入的30%。", True),
    (_CONTRACT + "本合同金额为公司2025年度营业收入的30%。", True),
    (_CONTRACT + "本合同金额相当于本公司2024年度营业收入的20%。", True),
    (_CONTRACT.replace("合同金额", "解除的原合同金额") + "新合同金额尚未确定。", False),
    (_CONTRACT.replace("合同金额", "上年度协议总金额") + "本次协议金额待定。", False),
    (_CONTRACT + "本合同金额占公司2025年度营业收入的比例是30%。", True),
    (_CONTRACT + "本合同金额占公司2025年度营业收入的百分之三十。", True),
))
def test_contract_ambiguity_cannot_publish_or_recover_an_unverified_ratio(tmp_path, statement, known_amount):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    _put(index, statement + _DETAIL, title="关于签订重大合同的公告")
    codes = ("600001",)
    index.publish(codes, _AT)
    reader = _reader(index)
    fields = {field.field: field for field in reader.read_fields(codes).results}
    assert fields["annual_revenue"].value == 1_000_000_000
    assert fields["annual_revenue"].evidence[0].start_line == 3
    assert all(fields[name].state == "verified" for name in ("annual_revenue", "revenue_report_date", "revenue_disclosed_at"))
    if known_amount:
        assert fields["contract_amount"].value == 200_000_000 and fields["contract_amount"].state == "verified"
        assert fields["contract_amount"].evidence[0].start_line == 2
    for name in ("amount_basis", "contract_revenue_pct", *(() if known_amount else ("contract_amount",))):
        assert fields[name].value is None and fields[name].state == "verification_required" and not fields[name].evidence
    facts, = reader.read(codes)
    event, = facts.positive_events
    assert event.status is CompanyPositiveStatus.IMPLEMENTING and event.measurements.amount_basis == "unknown"
    assert event.positive_level == 0 and not event.level_milestones and facts.review_reasons
    before = _identity(index)
    index.prepare_and_publish(codes, _AT)
    index.publish(codes, _AT)
    assert _identity(index) == before
    assert {field.field: field for field in _reader(index).read_fields(codes).results} == fields


@pytest.mark.parametrize(("title", "actor", "action"), (
    ("关于首次回购公司股份的公告", "本公司", "首次回购股份100万股"),
    ("控股股东增持股份公告", "本公司控股股东", "累计已增持股份100万股"),
))
def test_other_share_class_ratio_does_not_measure_the_disclosed_action(tmp_path, title, actor, action):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    statement = f"{actor}{action}，公司首发限售股占公司总股本的比例为0.3%。"
    text = _TEXT.replace("本公司首次回购股份100万股，占公司总股本的比例为0.3%。", statement)
    if "增持" in action:
        text = text.replace("回购", "增持").replace("增持股份用于注销。", "")
    _put(index, text, title=title)
    codes = ("600001",)
    index.publish(codes, _AT)
    reader = _reader(index)
    fields = {field.field: field for field in reader.read_fields(codes).results}
    actual = fields["actual_pct"]
    assert actual.value is None and actual.state == "verification_required" and actual.reason == "measurement_missing"
    if "回购" in action:
        purpose = fields["repurchase_purpose"]
        assert purpose.state == "verified" and purpose.value == "cancellation" and purpose.evidence[0].start_line == 4
    facts, = reader.read(codes)
    event, = facts.positive_events
    assert event.status is CompanyPositiveStatus.IMPLEMENTING and event.evidence_ids == ("field-delivery",)
    assert event.positive_level == 0 and not event.level_milestones and facts.review_reasons
    with SQLiteSession(index.facts_path, SQLiteConnectionOptions(read_only=True)) as formal:
        body_hash, = formal.run(
            "SELECT body_hash FROM company_input_receipt WHERE source_key=? AND outcome='valid'",
            (event.evidence_ids[0],),
        ).require_one()
    assert action in CompanyDocumentFilesFixture(tmp_path / "text").read(body_hash)
    before = _identity(index)
    index.prepare_and_publish(codes, _AT)
    index.publish(codes, _AT)
    assert _identity(index) == before
    assert {field.field: field for field in _reader(index).read_fields(codes).results} == fields


def test_increase_latest_same_body_recheck_publishes_measurement_without_new_valid_receipt(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    text = "本公司控股股东累计已增持股份100万股，占公司总股本的0.3%。" + _DETAIL
    _put(index, text,
         identity="increase-proof", title="控股股东增持股份公告")
    index.publish(("600001",), _AT)
    before = _reader(index).read(("600001",))[0].positive_events[0]
    # An isolated prior derivation had accepted the document without its ratio.
    with SQLiteSession(index.facts_path) as formal:
        formal.run("UPDATE company_positive_event SET actual_pct=NULL,level=0")
        formal.run("DELETE FROM company_field_evidence")
        formal.run("UPDATE company_field_result SET state='verification_required',reason='measurement_missing'")
        formal.run("DELETE FROM company_input_receipt WHERE outcome<>'valid'")
    CompanyDocumentFilesFixture(tmp_path / "text").write(text)
    with SQLiteSession(index.path) as collected:
        collected.run("UPDATE disclosures SET body_retained=1 WHERE source_key='increase-proof'")
    valid = _receipts(index, ordinary_only=True)
    index.prepare_and_publish(("600001",), _AT)
    index.publish(("600001",), _AT)
    actual = _reader(index).read(("600001",))[0].positive_events[0]
    assert actual.event_id == before.event_id and actual.subject_type is before.subject_type
    assert actual.measurements.actual_ratio_pct == 0.3
    field, = _reader(index).read_fields(("600001",)).results
    assert field.state == "verified" and field.value == 0.3
    assert _receipts(index, ordinary_only=True) == valid


@pytest.mark.parametrize("guard", ("source", "body", "subject", "rule"))
def test_contract_derived_field_checks_every_input_proof_before_certification(tmp_path, monkeypatch, guard):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    _put(index, (
        "本公司已签订正式合同，合同已生效。合同金额人民币2亿元（不含税）。"
        "2025年度营业收入人民币10亿元（不含税）。2025年年度报告于2026年4月1日披露。" + _DETAIL
    ), identity="contract-proof-guard", title="关于签订重大合同的公告")
    extract = company_field_publication.ExtractCompanyFieldEvidence

    def changed(*args):
        results = []
        for item in extract(*args):
            if item.field == "contract_revenue_pct":
                first, second, third = item.evidence
                if guard == "source":
                    second = replace(second, source="exchange_disclosure")
                elif guard == "body":
                    second = replace(second, body_hash=b"x" * 32)
                elif guard == "subject":
                    second = replace(second, subject=CompanySubject.ACTUAL_CONTROLLER)
                else:
                    second = replace(second, rule_id="unregistered_contract_input")
                item = replace(item, evidence=(first, second, third))
            results.append(item)
        return tuple(results)

    monkeypatch.setattr(company_field_publication, "ExtractCompanyFieldEvidence", changed)
    if guard == "rule":
        before = _logical_state(index)
        with pytest.raises(ValueError, match="company_field_evidence_rule_mismatch"):
            index.publish(("600001",), _AT)
        assert _logical_state(index) == before
        return
    index.publish(("600001",), _AT)
    ratio, = (item for item in _reader(index).read_fields(("600001",)).results if item.field == "contract_revenue_pct")
    assert ratio.value == 20 and ratio.state == "present_unverified" and not ratio.evidence


def _unproved_publication(tmp_path):
    """A processed legacy input has ordinary valid, never an invented field proof."""
    index = fixtures.BuildCompanyEvidence(tmp_path)
    index.publish(("600001",), _AT)
    document = _put(index)
    before, = _reader(index).read(("600001",))
    candidate = ExtractCompanyLinkCandidate(document, _AT, CompanyEventPolicyFixture())
    facts = replace(before, positive_events=(candidate.positive,), review_reasons=(), pending_document_count=0)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish(
        (facts,),
        {document.disclosure.identity: document.disclosure.source},
        _identity(index),
        _AT,
        receipts=(CompanyInputReceipt(
            document.disclosure.source,
            document.disclosure.identity,
            facts.code,
            document.disclosure.digest,
            writer.extraction_hash,
            hashlib.sha256(document.text.encode()).digest(),
            _AT,
        ),),
    )
    with SQLiteSession(index.facts_path, SQLiteConnectionOptions(read_only=True)) as formal:
        assert {item.state for item in ReadCompanyFieldResults(formal, (facts.code,))} == {"present_unverified"}
    with pytest.raises(ValueError, match="company_field_rules_unreproved"):
        _reader(index).read_fields((facts.code,))
    return index, document, facts


def test_source_fields_publish_with_exact_text_subject_and_the_ordinary_fact_identity(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index)
    index.publish(document.disclosure.codes, _AT)
    reader = _reader(index)
    before = reader.read(document.disclosure.codes)
    snapshot = reader.read_fields(document.disclosure.codes)
    after = reader.read(document.disclosure.codes)

    assert before == after
    assert snapshot.publication_hash == reader.publication_version()
    assert {item.field for item in snapshot.results} == {"actual_pct", "repurchase_purpose"}
    assert all(item.state == "verified" and item.applicable for item in snapshot.results)
    actual = next(item for item in snapshot.results if item.field == "actual_pct")
    purpose = next(item for item in snapshot.results if item.field == "repurchase_purpose")
    assert actual.value == before[0].positive_events[0].measurements.actual_ratio_pct == 0.3
    assert purpose.value == "cancellation"
    assert before[0].positive_events[0].subject_type is CompanySubject.ISSUER
    for result in snapshot.results:
        evidence, = result.evidence
        assert evidence.source_key == document.disclosure.identity
        assert evidence.record_hash == document.disclosure.digest
        assert evidence.body_hash == hashlib.sha256(_TEXT.encode()).digest()
        assert evidence.subject is CompanySubject.ISSUER
        assert evidence.quote in _TEXT
    assert (actual.evidence[0].start_line, actual.evidence[0].end_line) == (3, 3)
    assert (purpose.evidence[0].start_line, purpose.evidence[0].end_line) == (4, 4)


@pytest.mark.parametrize("statement", (
    "回购股份用于维护公司价值及股东权益。",
    "本次回购为维护公司价值及股东权益。",
    "☑用于维护公司价值及股东权益。",
))
def test_maintenance_purpose_publishes_as_other_with_exact_source_lines(tmp_path, statement):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    text = _TEXT.replace("回购股份用于注销。", statement)
    document = _put(index, text)
    index.publish(document.disclosure.codes, _AT)
    reader = _reader(index)
    purpose, = (item for item in reader.read_fields(document.disclosure.codes).results if item.field == "repurchase_purpose")
    assert purpose.state == "verified" and purpose.value == "other"
    proof, = purpose.evidence
    assert proof.quote in statement and (proof.start_line, proof.end_line) == (4, 4)
    assert proof.body_hash == hashlib.sha256(text.encode()).digest()
    event, = reader.read(document.disclosure.codes)[0].positive_events
    assert event.measurements.actual_ratio_pct == 0.3 and event.positive_level == 0 and event.level_milestones == ()


@pytest.mark.parametrize(("title", "statement", "implemented"), (
    ("关于首次回购公司股份的公告", "本公司首次回购股份100万股，拟回购股份占公司总股本的比例为0.3%。", True),
    ("控股股东增持股份公告", "本公司控股股东已增持股份100万股，实际比例详见附表。", True),
    ("关于首次回购公司股份的公告", "本公司拟首次回购股份，占公司总股本的比例为0.3%。", False),
    ("关于首次回购公司股份的公告", "本公司尚未实际首次回购股份，占公司总股本的比例为0.3%。", False),
    pytest.param(
        "关于首次回购公司股份的公告",
        "本公司首次通过股份回购专用证券账户以集中竞价方式回购公司股份100万股，实际比例详见附表。",
        True,
        id="account_repurchase_missing_ratio",
    ),
    pytest.param(
        "控股股东增持股份公告",
        "本公司收到公司控股股东甲方控股有限公司（以下简称“甲方控股”）声明，"
        "甲方控股通过交易系统，以集中竞价方式累计增持本公司股份100万股，实际比例详见附表。",
        True,
        id="holder_alias_missing_ratio",
    ),
))
def test_actual_action_without_a_ratio_publishes_an_applicable_gap_only_when_implemented(
    tmp_path, title, statement, implemented,
):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index, statement + _DETAIL * 2, title=title)
    index.publish(document.disclosure.codes, _AT)
    reader = _reader(index)
    before = reader.read(document.disclosure.codes)
    event, = before[0].positive_events
    actual, = (item for item in reader.read_fields(document.disclosure.codes).results if item.field == "actual_pct")

    assert event.status is (CompanyPositiveStatus.IMPLEMENTING if implemented else CompanyPositiveStatus.PLANNED)
    assert event.measurements.actual_ratio_pct is None
    assert event.positive_level == 0 and event.level_milestones == ()
    assert actual.value is None and actual.evidence == ()
    assert actual.applicable is implemented
    assert actual.state == ("verification_required" if implemented else "not_applicable")
    assert actual.reason == ("measurement_missing" if implemented else "action_not_implemented")
    assert reader.read(document.disclosure.codes) == before


def test_same_numeric_value_under_a_changed_subject_cannot_reuse_the_old_proof(tmp_path):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    document = _put(index)
    index.publish(document.disclosure.codes, _AT)
    previous, = _reader(index).read(document.disclosure.codes)
    event, = previous.positive_events
    changed = replace(previous, positive_events=(replace(event, subject_type=CompanySubject.CONTROLLING_SHAREHOLDER),))
    prepared = _prepare(index, changed, (document,))
    assert all(item.state == "present_unverified" and not item.evidence for item in prepared.results)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish(
        (changed,), {document.disclosure.identity: "cninfo"}, _identity(index), _AT,
        field_results=prepared.results, field_rules_hash=CompanyFieldProofRulesHash(), receipts=prepared.receipts,
    )
    readback = _reader(index).read_fields(document.disclosure.codes)
    assert all(item.state == "present_unverified" and not item.evidence for item in readback.results)
    actual = next(item for item in readback.results if item.field == "actual_pct")
    assert actual.value == event.measurements.actual_ratio_pct


def test_field_only_publication_advances_generation_without_rewriting_fact_values_or_ordinary_valid(tmp_path):
    index, document, facts = _unproved_publication(tmp_path)
    parent = _identity(index)
    ordinary = _receipts(index, ordinary_only=True)
    before = _reader(index).read(document.disclosure.codes)
    prepared = _prepare(index, facts, (document,))
    assert all(item.state == "verified" for item in prepared.results)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish((), {}, parent, _AT, field_results=prepared.results, field_rules_hash=CompanyFieldProofRulesHash(), receipts=prepared.receipts)
    snapshot = _reader(index).read_fields(document.disclosure.codes)
    assert snapshot.publication_hash != parent.content_hash.hex()
    assert all(item.state == "verified" for item in snapshot.results)
    assert _reader(index).read(document.disclosure.codes) == before
    assert _receipts(index, ordinary_only=True) == ordinary


@pytest.mark.parametrize("failure", ("final_identity", "parent_conflict"))
def test_failed_publication_rolls_back_facts_field_conclusions_and_new_receipts(tmp_path, monkeypatch, failure):
    index, document, facts = _unproved_publication(tmp_path)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    prepared = _prepare(index, facts, (document,))
    parent = _identity(index)
    if failure == "parent_conflict":
        writer.publish((), {}, parent, _AT, field_results=prepared.results, field_rules_hash=CompanyFieldProofRulesHash(), receipts=prepared.receipts)
    else:
        write_identity = company_facts_index._write_identity

        def reject_after_writes(*args):
            write_identity(*args)
            raise RuntimeError("fixture_final_identity_rejected")

        monkeypatch.setattr(company_facts_index, "_write_identity", reject_after_writes)
    before = _logical_state(index)
    changed = replace(facts, checked_at=_AT + timedelta(seconds=1), published_at=_AT + timedelta(seconds=1))
    receipt = CompanyInputReceipt(
        "cninfo", "new-field-attempt", facts.code, "new-field-version", b"f" * 32, b"b" * 32,
        _AT, "field_attempted", "fixture-field-attempt",
    )
    with pytest.raises(RuntimeError, match="fixture_final_identity_rejected|company_publication_parent_changed"):
        writer.publish(
            (changed,), {document.disclosure.identity: "cninfo"}, parent, _AT,
            field_results=prepared.results, receipts=(*prepared.receipts, receipt),
        )
    assert _logical_state(index) == before




@pytest.mark.parametrize("mismatch", ("body", "title", "kind", "checked", "code", "time", "url", "terminal"))
def test_wrong_provided_input_cannot_acknowledge_the_current_body_or_suppress_its_next_valid_attempt(tmp_path, mismatch):
    index, document, facts = _unproved_publication(tmp_path)
    before = _receipts(index)
    if mismatch == "body":
        wrong = replace(document, text=document.text.replace("0.3%", "0.9%"))
    elif mismatch == "title":
        wrong = replace(document, disclosure=replace(document.disclosure, title="普通公告"))
    elif mismatch == "kind":
        wrong = replace(document, disclosure=replace(document.disclosure, kind="news"))
    elif mismatch == "checked":
        wrong = replace(document, checked=False)
    elif mismatch == "code":
        wrong = replace(document, disclosure=replace(document.disclosure, codes=("600002",)))
    elif mismatch == "time":
        wrong = replace(document, disclosure=replace(document.disclosure, published_at=_AT + timedelta(seconds=1)))
    elif mismatch == "url":
        wrong = replace(document, disclosure=replace(document.disclosure, url="https://example.test/other.pdf"))
    else:
        wrong = replace(document, terminal_failure=True)
    rejected = _prepare(index, facts, (wrong,))
    assert rejected.receipts == ()
    assert all(item.state == "present_unverified" for item in rejected.results)
    assert _receipts(index) == before
    accepted = _prepare(index, facts, (document,))
    assert len(accepted.receipts) == 2
    assert all(item.state == "verified" for item in accepted.results)
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish((), {}, _identity(index), _AT, field_results=accepted.results, field_rules_hash=CompanyFieldProofRulesHash(), receipts=accepted.receipts)
    assert all(item.state == "verified" for item in _reader(index).read_fields(document.disclosure.codes).results)


def test_changed_source_version_reopens_a_previously_failed_proof_attempt(tmp_path, monkeypatch):
    index = fixtures.BuildCompanyEvidence(tmp_path)
    sentence = "首次回购股份占公司总股本比例为0.3%。"
    document = _put(index, "本公司" + sentence + sentence + _DETAIL)
    calls = []
    extract = company_field_publication.ExtractCompanyFieldEvidence

    def observed(*args):
        calls.append(args[0].disclosure.digest)
        return extract(*args)

    monkeypatch.setattr(company_field_publication, "ExtractCompanyFieldEvidence", observed)
    index.publish(document.disclosure.codes, _AT)
    before = tuple(row for row in _receipts(index) if row[-1].startswith("field_source_lines:"))
    assert len(before) == 1 and calls == [document.disclosure.digest]
    document = _put(
        index, "本公司" + sentence + _DETAIL + "相关执行情况请以本次正式公告披露为准。",
        identity=document.disclosure.identity, digest="field-record-revised",
    )
    index.publish(document.disclosure.codes, _AT)
    after = tuple(row for row in _receipts(index) if row[-1].startswith("field_source_lines:"))
    assert len(after) == 2 and set(before).issubset(after)
    assert calls == ["field-record", document.disclosure.digest]
    actual = next(item for item in _reader(index).read_fields(document.disclosure.codes).results if item.field == "actual_pct")
    assert actual.value == 0.3
    assert actual.state == "verified"


def test_changed_rule_rejects_an_old_producer_without_committing_an_attempt_and_allows_a_corrected_retry(tmp_path, monkeypatch):
    index, document, facts = _unproved_publication(tmp_path)
    extract = company_field_publication.ExtractCompanyFieldEvidence
    monkeypatch.setattr(company_field_publication, "ExtractCompanyFieldEvidence", lambda *args: ())
    old_attempt = _prepare(index, facts, (document,))
    writer = SQLiteCompanyFactsIndexFixture(index.facts_path)
    writer.publish((), {}, _identity(index), _AT, field_results=old_attempt.results, field_rules_hash=CompanyFieldProofRulesHash(), receipts=old_attempt.receipts)
    old_receipts = _receipts(index)
    ordinary = _receipts(index, ordinary_only=True)
    monkeypatch.setattr(company_field_publication, "ExtractCompanyFieldEvidence", extract)
    rules = tuple(
        (field, "fixture_revised_actual_ratio" if field == "actual_pct" else rule)
        for field, rule in company_field_publication.COMPANY_FIELD_RULES
    )
    monkeypatch.setattr(company_field_publication, "COMPANY_FIELD_RULES", rules)
    before = _logical_state(index)
    with pytest.raises(ValueError, match="company_field_evidence_rule_mismatch"):
        index.publish(document.disclosure.codes, _AT)
    assert _logical_state(index) == before

    def upgraded(*args):
        return tuple(
            replace(result, evidence=tuple(
                replace(proof, rule_id="fixture_revised_actual_ratio") for proof in result.evidence
            )) if result.field == "actual_pct" else result
            for result in extract(*args)
        )

    monkeypatch.setattr(company_field_publication, "ExtractCompanyFieldEvidence", upgraded)
    index.publish(document.disclosure.codes, _AT)
    readback = _reader(index).read_fields(document.disclosure.codes)
    actual = next(item for item in readback.results if item.field == "actual_pct")
    assert actual.state == "verified" and actual.evidence[0].rule_id == "fixture_revised_actual_ratio"
    assert set(old_receipts).issubset(_receipts(index))
    assert _receipts(index, ordinary_only=True) == ordinary
    assert any("fixture_revised_actual_ratio" in row[-1] for row in _receipts(index))
