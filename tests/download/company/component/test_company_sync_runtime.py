"""The real current-schema resources run all families without a global source guard."""

import multiprocessing
import os
from dataclasses import replace
from datetime import timedelta

import pytest

from tests.helpers.download.company.announcement_material import DISCLOSURE_DETAIL, CommitAnnouncement
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.download.configuration import CompanySyncConfigurationFixture
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery
from trader.download.domain.company_evidence import (
    BuildCompanyDocumentPolicies,
    CompanyDatabaseIncompatibleError,
    CompanyDatabaseRole,
    CompanyInputValidationFailure,
    CompanyRatio,
    Disclosure,
    DisclosurePage,
    DisclosurePartition,
    DisclosureQuery,
    StructuredCompanyPage,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_admission import CompanyFinancialRevisionProof
from trader.download.domain.company_source_records import CompanyFinancialSourcePage
from trader.download.domain.company_sync import (
    CompanySyncBudget,
    CompanySyncFamily,
    CompanySyncInterrupted,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRoundRebuildBlocked,
    CompanySyncStepResult,
)
from trader.download.infra import company_sync_producers, company_sync_runtime
from trader.download.infra.company_disclosure_source import CNINFO_DIRECTORY_URL
from trader.download.infra.company_fact_rows import CompanyFactRowCache, ReadCompanyFactRows
from trader.download.infra.company_facts_index import ReadCompanyPublicationIdentity
from trader.download.infra.company_field_publication import CompanyFieldProofRulesHash
from trader.download.infra.company_financial_observations import ReadCompanyFinancialObservations
from trader.download.infra.company_sync_inputs import CompanyRecoveredInput, SQLiteCompanySyncInputs
from trader.download.infra.company_sync_io import CompanySyncIoBudget
from trader.download.infra.company_sync_producers import CompanyAnnouncementProducer
from trader.download.infra.company_sync_runtime import _FieldProducer
from trader.infra.http_contracts import HttpRequest
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteSession


@pytest.mark.parametrize("component", ["pledge", "unlock"])
def test_ratio_resume_checks_raw_page_boundary_before_population_filter(tmp_path, component):
    path = tmp_path / "company_sources.sqlite3"
    policy = SQLitePolicyFixture()
    inputs = SQLiteCompanySyncInputs(path, sqlite_policy=policy)
    inputs.initialize()
    cutoff = SYNC_SCOPE.cutoff
    day = cutoff.date()
    query = StructuredCompanyQuery(component, day, day)
    first = tuple(CompanyRatio(str(600000 + index), day, 1.0) for index in range(500))
    missing = CompanyRatio("600500", day, 2.0)
    eligible = (first[0].code, missing.code)
    inputs.accept_ratios("round", query, StructuredCompanyPage(component, 1, 2, 501, ratios=first), cutoff, eligible_codes=eligible)
    cursor = inputs.ratio_cursor("round", query, cutoff)
    with pytest.raises(ValueError, match="company_ratio_source_key_order_invalid"):
        inputs.accept_ratios("round", cursor, StructuredCompanyPage(component, 2, 2, 501, ratios=(first[-1],)), cutoff, eligible_codes=eligible)
    resumed = SQLiteCompanySyncInputs(path, sqlite_policy=policy)
    assert resumed.ratio_cursor("round", query, cutoff) == cursor
    resumed.accept_ratios("round", cursor, StructuredCompanyPage(component, 2, 2, 501, ratios=(missing,)), cutoff, eligible_codes=eligible)
    assert resumed.ratio_cursor("round", query, cutoff) is None
    assert resumed.ratios("round", component) == (first[0], missing)


def test_local_field_watermark_reacts_to_proof_inputs_and_coverage_only(tmp_path):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    with transport:
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
        before = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
        today = SYNC_SCOPE.cutoff.date()
        runtime.inputs.accept_ratios(SYNC_SCOPE.identity, StructuredCompanyQuery("unlock", today, today),
            StructuredCompanyPage("unlock", 1, 1, 0), SYNC_SCOPE.cutoff)
        runtime.inputs.complete_task(SYNC_SCOPE.identity, "news", SYNC_SCOPE.codes[0], 1, CanonicalDigest("news_metadata"))
        assert runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None) == before

        partition = DisclosurePartition("sse", today, today)
        runtime.material.register_partition(partition, SYNC_SCOPE.cutoff)
        runtime.material.commit_page(partition, DisclosurePage((), 0, False), SYNC_SCOPE.cutoff)
        covered = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
        assert covered != before

        proof = CompanyRecoveredInput(SYNC_SCOPE.codes[0], "cninfo", "fixture", "a" * 64, b"b" * 32)
        runtime.inputs.record_recovered(SYNC_SCOPE.identity, proof)
        recovered = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
        assert recovered != covered
        runtime.inputs.acknowledge_recovered(SYNC_SCOPE.identity, (proof,))
        assert runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None) == recovered
    assert physical == []


def test_ratio_pages_refresh_only_dependent_issuers_and_keep_withdrawal_checks(tmp_path):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002", "600003"))
    day = scope.cutoff.date()
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.material.set_population(scope.codes)
    CommitAnnouncement(
        runtime,
        "证券代码：600001 本次解除限售股份的上市流通日为2026年11月27日，上市流通数量为2,034,800股。" + DISCLOSURE_DETAIL,
        key="unlock",
        title="首次公开发行前股票期权行权限售股上市流通公告",
    )
    CommitAnnouncement(
        runtime,
        "证券代码：600002 公司全体股东质押股份合计为2,000,000股，占公司总股本的比例为1.00%。" + DISCLOSURE_DETAIL,
        key="pledge",
        title="关于公司全体股东股份质押情况的公告", code="600002",
    )
    runtime.inputs.freeze_pledge_day(scope.identity, day, scope.cutoff)

    def watermark():
        return runtime.field_watermark(scope, scope.codes, lambda: None)

    before = watermark()
    runtime.inputs.accept_ratios(
        scope.identity, StructuredCompanyQuery("unlock", day, day + timedelta(days=180)),
        StructuredCompanyPage("unlock", 1, 1, 0), scope.cutoff, eligible_codes=scope.codes,
    )
    unlocked = watermark()
    assert unlocked.changed_issuers(before, scope.codes) == {"600001"}
    runtime.inputs.accept_ratios(
        scope.identity, StructuredCompanyQuery("pledge", day, day),
        StructuredCompanyPage("pledge", 1, 1, 1, ratios=(CompanyRatio("600002", day, 1.0),)),
        scope.cutoff, eligible_codes=scope.codes,
    )
    pledged = watermark()
    assert pledged.changed_issuers(unlocked, scope.codes) == {"600002"}
    assert not watermark().changed_issuers(pledged, scope.codes)
    assert unlocked.changed_issuers(pledged, scope.codes) == {"600002"}
    assert before.changed_issuers(unlocked, scope.codes) == {"600001"}
    assert not physical
    transport.close()


def test_field_watermark_limits_required_notices_but_checks_all_issuer_links(tmp_path):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    cutoff = SYNC_SCOPE.cutoff
    runtime.initialize(SYNC_SCOPE.codes, cutoff)
    text = "证券代码：600001 本次解除限售股份的上市流通日为2026年11月27日，上市流通数量为2,034,800股。" + DISCLOSURE_DETAIL
    notice = CommitAnnouncement(runtime, text, key="unlock", days=365,
        title="首次公开发行前股票期权行权限售股上市流通公告")
    day = cutoff.date() + timedelta(days=10)
    ratio = CompanyRatio(SYNC_SCOPE.codes[0], day, 0.2)
    runtime.inputs.accept_ratios(SYNC_SCOPE.identity, StructuredCompanyQuery("unlock", cutoff.date(), day),
        StructuredCompanyPage("unlock", 1, 1, 1, ratios=(ratio,)), cutoff)
    latest = replace(notice, identity="latest", published_at=cutoff)
    runtime.material.register_disclosures((
        latest, replace(latest, identity="future", published_at=cutoff + timedelta(seconds=1)),
        replace(notice, identity="expired", published_at=cutoff - timedelta(days=366)),
        replace(latest, identity="unrelated", title="董事会会议通知"),
        replace(latest, identity="outside", codes=("600002",)),
    ))
    before = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
    assert {row[:3] for row in before.materials} == {("600001", "cninfo", key) for key in ("unlock", "latest")}
    assert before.unlocks == {ratio}
    runtime.material.register_disclosures((replace(notice, codes=("600001", "600002")),))
    after = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
    assert after.materials == before.materials and not after.unlocks
    assert after.changed_issuers(before, SYNC_SCOPE.codes) == {"600001"}
    assert physical == []


def test_field_watermark_keeps_same_evidence_key_across_sources_outside_window(tmp_path, monkeypatch):
    runtime, _, _, physical = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002"))
    runtime.initialize(scope.codes, scope.cutoff)
    keys = tuple(f"reference-{index:04d}" for index in range(513))
    dependencies = company_sync_runtime._FieldDependencies(
        complete_financials=(), complete_unlocks=frozenset(), complete_pledges=frozenset(), evidence=frozenset(keys),
    )
    monkeypatch.setattr(company_sync_runtime, "_field_dependencies", lambda formal, codes: dependencies)
    first = Disclosure("sse", keys[-1], ("600001", "600003"), "历史材料",
        scope.cutoff - timedelta(days=370), "", "a" * 64)
    second = replace(first, source="cninfo", codes=("600002",), digest="b" * 64)
    runtime.material.register_disclosures((first, second, replace(first, identity="unreferenced")))
    before = runtime.field_watermark(scope, scope.codes, lambda: None)
    assert {row[:4] for row in before.materials} == {
        ("600001", first.source, first.identity, first.digest),
        ("600002", second.source, second.identity, second.digest),
    }
    runtime.material.register_disclosures((replace(second, digest="c" * 64),))
    after = runtime.field_watermark(scope, scope.codes, lambda: None)
    assert after.changed_issuers(before, scope.codes) == {"600002"}
    assert after.identity != before.identity and physical == []


@pytest.mark.parametrize("change", ["unchanged", "publication", "global_rules"])
def test_field_step_joins_fields_to_facts_in_the_current_formal_transaction(tmp_path, monkeypatch, change):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    eligible = SYNC_SCOPE.codes
    full_population = (*eligible, "600002")
    sqlite_policy = SQLitePolicyFixture()
    runtime.initialize(full_population, SYNC_SCOPE.cutoff)
    producer = _FieldProducer(runtime, lambda: 0, eligible, BuildCompanyFinancialRoundQuery(SYNC_SCOPE.cutoff))
    read_facts = company_sync_runtime.ReadCompanyFactRows
    reads = []
    read_facts_and_fields = company_sync_runtime.ReadCompanyFactsWithFieldResults
    prepared_snapshots = []

    def read(connection, codes, *, row_cache=None):
        reads.append(tuple(codes))
        return read_facts(connection, codes, row_cache=row_cache)

    monkeypatch.setattr(company_sync_runtime, "ReadCompanyFactRows", read)
    def read_prepared(connection, codes, *, row_cache):
        facts, fields = read_facts_and_fields(connection, codes, row_cache=row_cache)
        prepared_snapshots.append((tuple(codes), tuple((fact.code, fact.pending_document_count) for fact in facts)))
        return facts, fields

    monkeypatch.setattr(company_sync_runtime, "ReadCompanyFactsWithFieldResults", read_prepared)
    producer.state(SYNC_SCOPE)
    if change == "publication":
        with SQLiteSession(runtime.facts.path, sqlite_policy=sqlite_policy) as formal:
            parent = ReadCompanyPublicationIdentity(formal)
        fact = reader.read(eligible)[0]
        publication = runtime.facts.publish((replace(fact, pending_document_count=1),), {}, parent, SYNC_SCOPE.cutoff,
            field_rules_hash=CompanyFieldProofRulesHash())
        assert publication.identity != parent
    elif change == "global_rules":
        with SQLiteSession(runtime.facts.path, sqlite_policy=sqlite_policy) as formal:
            formal.run("UPDATE company_field_proof_rule SET rules_hash=?", (b"a" * 32,))
        runtime.facts.publish_file()

    result = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
    assert reads == []
    prepared_codes = full_population if change == "global_rules" else eligible
    expected_pending = tuple((code, int(change == "publication" and code in eligible)) for code in prepared_codes)
    assert prepared_snapshots == [(prepared_codes, expected_pending)]
    assert result.accepted_inputs == (2 if change == "global_rules" else 1)
    assert physical == []


def test_older_field_pass_skips_only_newer_issuers_and_preserves_their_pending_inputs(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    scope = replace(SYNC_SCOPE, codes=("600001", "600002"))
    later = scope.cutoff + timedelta(days=4)
    with transport:
        runtime.initialize(scope.codes, scope.cutoff)
        runtime.material.set_population(scope.codes)
        original, _ = reader.read(scope.codes)
        newer = replace(original, published_at=later, pending_document_count=1)
        runtime.normalized.publish_prepared(
            (newer.code,), (newer,), (), (), (), later, field_rules_hash=CompanyFieldProofRulesHash(),
        )
        recovered = CompanyRecoveredInput(newer.code, "cninfo", "fixture", "a" * 64, b"b" * 32)
        runtime.inputs.record_recovered(scope.identity, recovered)

        def advance(eligible, cutoff):
            return runtime.prepare_local(
                replace(scope, cutoff=cutoff), check=lambda: None, cancel_requested=lambda: False,
                eligible_codes=eligible, financial_query=BuildCompanyFinancialRoundQuery(cutoff),
            )

        for codes, expected in ((scope.codes, 1), ((newer.code,), 0)):
            result = advance(codes, scope.cutoff)
            assert result.processed_scope_complete and not result.can_continue
            assert result.accepted_inputs == expected and newer.code not in result.changed_codes
            assert reader.read((newer.code,)) == (newer,)
            assert runtime.inputs.pending_recovered(scope.identity) == (recovered,)
            with SQLiteSession(runtime.material.path) as raw:
                assert [row[0] for row in raw.run("SELECT code FROM company_dirty_codes")] == [newer.code]
        assert advance(scope.codes, later).accepted_inputs == 2
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run("SELECT code FROM company_dirty_codes").fetchall() == []
    assert not physical


@pytest.mark.parametrize("backfill", (True, False))
def test_recovery_for_newer_issuer_hands_off_to_latest_round_without_acknowledging_old_work(tmp_path, backfill):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    day = scope.cutoff.date()
    window = DisclosurePartition("sse", day - timedelta(days=365), day - timedelta(days=1))
    doc = Disclosure("cninfo", "accepted", scope.codes, "普通公告", scope.cutoff - timedelta(days=2), "", "a" * 64)

    def sync(cutoff):
        return runtime.run(
            scope.codes, cutoff, CompanySyncBudget(None, None, None, float("inf")),
            monotonic=lambda: 0, cancel_requested=lambda: False, latest_only=backfill,
        )

    with transport:
        runtime.initialize(scope.codes, scope.cutoff)
        if backfill:
            runtime.material.register_partition(window, scope.cutoff)
            runtime.material.commit_page(window, DisclosurePage((doc,), 2, True), scope.cutoff)
        assert sync(scope.cutoff).inputs_settled
        later = scope.cutoff + timedelta(days=1)
        newer = replace(reader.read(scope.codes)[0], published_at=later)
        runtime.normalized.publish_prepared(
            scope.codes, (newer,), (), (), (), later, field_rules_hash=CompanyFieldProofRulesHash(),
        )
        recovered = CompanyRecoveredInput(newer.code, doc.source, doc.identity, doc.digest, b"b" * 32)
        runtime.inputs.record_recovered(scope.identity, recovered)
        refreshed = sync(later)
        assert refreshed.scope.cutoff == later and refreshed.inputs_settled
        assert runtime.inputs.pending_recovered(scope.identity) == (recovered,)
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run(
                "SELECT prepared FROM company_recovered_input WHERE scope=? AND code=?",
                (refreshed.scope.identity, newer.code),
            ).require_one()[0] == 1
        if backfill:
            assert runtime.material.pending_partitions(window)[0].page == 2


def test_field_row_reuse_observes_current_scalars_and_children_without_a_new_head(tmp_path):
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    codes = ("600001", "600002")
    runtime.initialize(codes, SYNC_SCOPE.cutoff)
    cache = CompanyFactRowCache(codes[:1])
    with SQLiteSession(runtime.facts.path, sqlite_policy=SQLitePolicyFixture()) as formal:
        def read():
            return ReadCompanyFactRows(formal, codes, row_cache=cache)

        head = ReadCompanyPublicationIdentity(formal)
        first, neighbor = read()
        repeated = read()
        assert repeated[0] is first and repeated[1] == neighbor and repeated[1] is not neighbor
        formal.run("UPDATE company_facts SET pending_docs=1 WHERE code=?", (first.code,))
        assert read()[0].pending_document_count == 1
        formal.run("UPDATE company_facts SET pending_docs=1.5 WHERE code=?", (first.code,))
        with pytest.raises(ValueError, match="company_integer_required"):
            read()
        formal.run("UPDATE company_facts SET pending_docs=0 WHERE code=?", (first.code,))
        restored, _ = read()
        assert restored == first
        formal.run("""INSERT INTO company_review(code,scope,reason,detected_at)
            SELECT code,1,1,published_at FROM company_facts WHERE code=?""", (first.code,))
        reviewed, _ = read()
        assert tuple(reason.reason_code for reason in reviewed.review_reasons) == ("document_pending",)
        formal.run("DELETE FROM company_review WHERE code=?", (first.code,))
        assert read()[0] == first and ReadCompanyPublicationIdentity(formal) == head


def _unconfirmed_directory_ledger(runtime):
    runtime.journal.initialize()
    plans = tuple(CompanySyncPhasePlan(family, CanonicalDigest(family)) for family in SYNC_SCOPE.families)
    previous = runtime.journal.begin(SYNC_SCOPE, plans, max_source_calls=10)
    for plan in plans:
        announcement = plan.family is CompanySyncFamily.ANNOUNCEMENTS
        runtime.journal.start(previous, plan.family, CompanySyncPhaseState(CanonicalDigest(plan), announcement))
        if announcement:
            runtime.journal.authorize_request(HttpRequest("POST", CNINFO_DIRECTORY_URL, 1, body=b"previous-page=1"))
        runtime.journal.finish(previous, plan.family, CompanySyncStepResult(not announcement, False,
            failure="source_attempt_unconfirmed" if announcement else None))
    return previous


def test_clean_download_reuses_the_ledger_but_not_the_previous_round_cursor(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    previous = _unconfirmed_directory_ledger(runtime)
    with transport:
        with pytest.raises(CompanySyncRoundRebuildBlocked):
            runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(hours=1))
        assert not runtime.facts.path.exists() and not runtime.material.path.exists()
        assert runtime.journal.unfinished_round().round_id == previous
        tomorrow = SYNC_SCOPE.cutoff + timedelta(days=1)
        runtime.initialize(SYNC_SCOPE.codes, tomorrow)
        assert runtime.journal.unfinished_round() is None
        assert reader.read(SYNC_SCOPE.codes)[0].financial is None
        result = runtime.run(SYNC_SCOPE.codes, tomorrow, CompanySyncBudget(100, 0, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.scope.cutoff == tomorrow and result.round_id != previous
    assert runtime.journal.source_calls(previous) == 1 and runtime.journal.source_calls(result.round_id) == 0
    assert runtime.journal.family(previous, CompanySyncFamily.ANNOUNCEMENTS).unknown_attempts == 1
    assert physical == []


def test_removed_source_restarts_with_sealed_facts_old_proof_and_charged_requests(tmp_path):
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with SQLiteSession(runtime.facts.path, sqlite_policy=SQLitePolicyFixture()) as formal:
        formal.run("UPDATE company_field_proof_rule SET rules_hash=?", (b"p" * 32,))
    runtime.facts.publish_file()
    facts = reader.read(SYNC_SCOPE.codes)
    formal_bytes = runtime.facts.path.read_bytes()
    plans = tuple(CompanySyncPhasePlan(family, CanonicalDigest(family)) for family in SYNC_SCOPE.families)
    previous = runtime.journal.begin(SYNC_SCOPE, plans, max_source_calls=10)
    with transport:
        for plan in plans:
            rejected = plan.family is CompanySyncFamily.ANNOUNCEMENTS
            runtime.journal.start(previous, plan.family, CompanySyncPhaseState(CanonicalDigest(plan), rejected))
            if rejected:
                transport.get("https://example.test/observed", timeout=1)
            runtime.journal.finish(previous, plan.family, CompanySyncStepResult(not rejected, False,
                failure="http_599" if rejected else None, gaps=("supplier_input_rejected",) if rejected else ()))
    assert not runtime.journal.can_refresh(previous)
    runtime.material.path.rename(tmp_path / "archived-source.sqlite3")
    sidecar = tmp_path / "company_sources.sqlite3-journal"
    sidecar.touch()
    with pytest.raises(ValueError, match="requires_archived_sidecars"):
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(days=1))
    assert runtime.journal.unfinished_round().round_id == previous
    sidecar.unlink()
    with pytest.raises(CompanySyncRoundRebuildBlocked):
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    assert not runtime.material.path.exists()
    for _ in range(2):
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(days=1))
    assert runtime.journal.unfinished_round() is None and runtime.journal.source_calls(previous) == 1
    assert runtime.facts.path.read_bytes() == formal_bytes
    with SQLiteSession(runtime.material.path, sqlite_policy=SQLitePolicyFixture()) as source:
        assert ReadCompanyFactRows(source, SYNC_SCOPE.codes) == facts
        assert source.run("SELECT field_rules_hash,complete FROM company_normalization_seed").require_one()[:] == (b"p" * 32, 1)
        assert source.run("SELECT COUNT(*) FROM company_source_page").require_one()[0] == 0


def test_candidate_watermark_includes_exact_financial_original_and_authority_digest(tmp_path):
    report_date = SYNC_SCOPE.cutoff.date() - timedelta(days=30)
    original = Disclosure("sse", "issuer-report", SYNC_SCOPE.codes, "季度报告", SYNC_SCOPE.cutoff, "", "a" * 64)
    proof = CompanyFinancialRevisionProof(original, report_date, report_date, SYNC_SCOPE.cutoff, "b" * 64, b"c" * 32)
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path, financial_revision_proofs=(proof,))
    with transport:
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
        partition = DisclosurePartition("sse", SYNC_SCOPE.cutoff.date(), SYNC_SCOPE.cutoff.date())
        runtime.material.register_partition(partition, SYNC_SCOPE.cutoff)
        runtime.material.commit_page(partition, DisclosurePage((), 0, False), SYNC_SCOPE.cutoff)
        before = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
        runtime.material.register_disclosures((original,))
        after = runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None)
        assert after != before
        assert runtime.field_watermark(SYNC_SCOPE, SYNC_SCOPE.codes, lambda: None) == after
    assert physical == []


def _announcement_dispatch(tmp_path):
    scope = replace(SYNC_SCOPE, codes=("600001", "600002"))
    runtime, _, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(scope.codes, scope.cutoff)
    config = CompanySyncConfigurationFixture()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash,
        current_codes=SYNC_SCOPE.codes, configuration=config, wall_clock=lambda: scope.cutoff,
        policies=BuildCompanyDocumentPolicies(config, "ocr-test", text_identity="text-test"))
    return runtime, producer, scope


def test_retained_original_skips_dependency_loading_but_counts_towards_limit(tmp_path, monkeypatch):
    runtime, producer, scope = _announcement_dispatch(tmp_path)
    text = "证券代码：600001 本公司收到中国证券监督管理委员会出具的立案告知书，因涉嫌信息披露违法违规被立案调查。" + DISCLOSURE_DETAIL
    item = CommitAnnouncement(runtime, text)
    with SQLiteSession(runtime.material.path) as raw:
        raw.run("""INSERT INTO company_material_dependencies SELECT id,?,record_hash,body_hash,?,'risk','conclusion_unverified'
            FROM disclosures WHERE source_key=?""", (item.codes[0], runtime.facts.extraction_hash, item.identity))

    def unexpected_load(*args, **kwargs):
        pytest.fail("retained material must not trigger dependency loading")

    monkeypatch.setattr(company_sync_producers, "ReadRequiredCompanyMaterialDependencies", unexpected_load)
    monkeypatch.setattr(company_sync_producers, "_REQUIRED_MATERIAL_LIMIT", 1)
    assert producer._document(scope) is None
    monkeypatch.setattr(company_sync_producers, "_REQUIRED_MATERIAL_LIMIT", 0)
    with pytest.raises(ValueError, match="company_required_material_scope_limit"):
        producer._document(scope)


def test_new_document_breaks_time_ties_by_key_after_issuer_checks(tmp_path):
    runtime, producer, scope = _announcement_dispatch(tmp_path)
    first = Disclosure("cninfo", "c", SYNC_SCOPE.codes, "关于收到中国证券监督管理委员会立案告知书的公告",
        scope.cutoff, "https://example.test/c.PDF", "c" * 64)
    runtime.material.register_disclosures((
        replace(first, identity="a", codes=scope.codes),
        replace(first, identity="b", codes=("600002",)),
        replace(first, identity="d"), first,
    ))
    assert producer._new_document(scope, priority_only=True, prefer_unlock=False) == first


def test_latest_uncovered_directory_precedes_another_markets_older_backfill(tmp_path):
    scope = replace(SYNC_SCOPE, codes=("000001", "600001"))
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(scope.codes, scope.cutoff)
    requested = []

    class Source:
        def fetch(self, partition, *, order=""):
            requested.append(partition)
            return DisclosurePage((), 0, False)

    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash)
    day = scope.cutoff.date()
    with transport:
        producer.advance(scope, cancel_requested=lambda: False, deadline=10)
        for market in ("sse", "szse"):
            runtime.material.commit_page(DisclosurePartition(market, day, day), DisclosurePage((), 0, False), scope.cutoff)
        older, newer = sorted(runtime.material.split_partition(
            DisclosurePartition("sse", day - timedelta(days=365), day - timedelta(days=1)), scope.cutoff),
            key=lambda part: part.end)
        runtime.material.commit_page(newer, DisclosurePage((), 0, False), scope.cutoff)
        producer.advance(scope, cancel_requested=lambda: False, deadline=10)
        producer.advance(scope, cancel_requested=lambda: False, deadline=10)
    assert [(part.market, part.end) for part in requested] == [("szse", day - timedelta(days=1)), ("sse", older.end)]


def test_annual_fill_preserves_old_directory_gap_and_drains_independent_partitions(tmp_path):
    scope = replace(SYNC_SCOPE, codes=("000001", "600001"), cutoff=SYNC_SCOPE.cutoff + timedelta(days=1))
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    previous = _unconfirmed_directory_ledger(runtime)
    runtime.initialize(scope.codes, scope.cutoff)
    day = scope.cutoff.date()
    blocked = DisclosurePartition("sse", day - timedelta(days=365), day - timedelta(days=1))
    attempts = []
    accepted = []

    def fetch(partition, *, order=""):
        attempts.append(partition)
        data = {"previous-page": "1"} if partition == blocked else {"cursor": CanonicalDigest(partition)}
        transport.post(CNINFO_DIRECTORY_URL, timeout=1, data=data)
        accepted.append(partition)
        return DisclosurePage((), 0, False)

    runtime._official_source.fetch = fetch
    with transport, runtime.journal.writer_session():
        result = runtime.run(scope.codes, scope.cutoff, CompanySyncBudget(100, 20, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.processing_complete and result.needs_retry
    assert not result.business_complete and not result.inputs_settled
    current = runtime.journal.family(result.round_id, CompanySyncFamily.ANNOUNCEMENTS)
    assert not current.result.processed_scope_complete and not current.result.can_continue
    assert current.result.failure == "previous_directory_attempt_unconfirmed"
    assert runtime.journal.family(previous, CompanySyncFamily.ANNOUNCEMENTS).unknown_attempts == 1
    assert runtime.journal.source_calls(previous) == 1
    assert attempts.count(blocked) == 1 and attempts[-1] != blocked
    assert current.source_calls == physical.count(CNINFO_DIRECTORY_URL) == 3
    assert {(part.market, part.end) for part in accepted} == {
        ("sse", day), ("szse", day), ("szse", day - timedelta(days=1)),
    }
    restarted = CompanyAnnouncementProducer(runtime.inputs, runtime.material, runtime._official_source, scope,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash)
    assert restarted._partition(scope) == blocked


def test_broad_directory_duplicates_refine_durable_dates_without_accepting_duplicate_rows(tmp_path):
    runtime, reader, transport, _physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    before = reader.read(SYNC_SCOPE.codes)

    class Source:
        def fetch(self, partition, *, order=""):
            if partition.start == partition.end == SYNC_SCOPE.cutoff.date():
                return DisclosurePage((), 0, False)
            item = Disclosure("cninfo", "duplicate", SYNC_SCOPE.codes, "普通公告", SYNC_SCOPE.cutoff - timedelta(days=1), "", "a" * 64)
            return DisclosurePage((item, item), 2, False)

    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash)
    for _ in range(3):
        result = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
    assert result.can_continue and result.accepted_inputs == 0 and result.source_calls == 1
    whole = producer._partitions[1]
    children = runtime.material.pending_partitions(whole)
    assert len(children) == 2 and sum((item.end - item.start).days + 1 for item in children) == 365
    assert all(item.page == 1 and item.start <= item.end for item in children)
    assert all((item.start, item.end) != (whole.start, whole.end) for item in children)
    assert reader.read(SYNC_SCOPE.codes) == before
    with SQLiteSession(runtime.material.path) as connection:
        assert connection.run("SELECT COUNT(*) FROM disclosures").require_one()[0] == 0
    transport.close()


def test_single_day_directory_uses_existing_query_splits_and_checks_parent_union(tmp_path):
    runtime, reader, transport, _physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)

    class Source:
        parent_calls = 0

        def fetch(self, partition, *, order=""):
            item = Disclosure("cninfo", "first", SYNC_SCOPE.codes, "普通公告", SYNC_SCOPE.cutoff, "", "a" * 64)
            if partition.query is None:
                self.parent_calls += 1
                return DisclosurePage((item, item), 2, False) if self.parent_calls == 1 else DisclosurePage((item,), 1, False)
            return DisclosurePage((item,), 1, False) if partition.query.plate == "shmb" else DisclosurePage((), 0, False)

        def split_queries(self, partition):
            return (DisclosureQuery("shmb"), DisclosureQuery("shkcp"))

    source = Source()
    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, source, SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash)
    for _ in range(5):
        result = producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
    today = producer._partitions[0]
    assert runtime.material.pending_partitions(today) == () and source.parent_calls == 2
    assert result.accepted_inputs == 0 and result.source_calls == 1
    assert reader.read(SYNC_SCOPE.codes)[0].risk_events == ()
    transport.close()


def test_unsplittable_single_day_duplicates_remain_rejected(tmp_path):
    runtime, _reader, transport, _physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)

    class Source:
        def fetch(self, partition, *, order=""):
            item = Disclosure("cninfo", "duplicate", SYNC_SCOPE.codes, "普通公告", SYNC_SCOPE.cutoff, "", "a" * 64)
            return DisclosurePage((item, item), 2, False)

        def split_queries(self, partition):
            raise CompanyInputValidationFailure("cninfo_query_unsplittable")

    producer = CompanyAnnouncementProducer(runtime.inputs, runtime.material, Source(), SYNC_SCOPE,
        sqlite_policy=SQLitePolicyFixture(), extraction_hash=runtime.facts.extraction_hash)
    producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
    with pytest.raises(CompanyInputValidationFailure, match="cninfo_query_unsplittable"):
        producer.advance(SYNC_SCOPE, cancel_requested=lambda: False, deadline=10)
    transport.close()


def _assert_only_directory_coverage_advanced(initial, current):
    reason, = current.review_reasons
    assert (reason.scope, reason.reason_code, reason.evidence_id, reason.detected_at) == (
        "risk", "initial_risk_state_unverified", None, SYNC_SCOPE.cutoff,
    )
    assert current.announcement_state.value == "partial"
    assert current == replace(initial, announcement_state=current.announcement_state, review_reasons=(reason,),
        announcement_coverage_start=SYNC_SCOPE.cutoff.date() - timedelta(days=365), announcement_coverage_end=SYNC_SCOPE.cutoff.date())


def _exit_after_collected_page(root, partition):
    runtime, _, _, _ = BuildCompanyRuntime(root)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with runtime.material.keep_wal_open():
        runtime.material.register_partition(partition, SYNC_SCOPE.cutoff)
        row = Disclosure("cninfo", "first", SYNC_SCOPE.codes, "关于立案调查的公告",
                         SYNC_SCOPE.cutoff, "https://example.test/first.pdf", "1" * 64)
        runtime.material.commit_page(partition, DisclosurePage((row,), 2, True), SYNC_SCOPE.cutoff)
        os._exit(23)


def test_source_wal_recovers_accepted_page_after_process_exit(tmp_path):
    today = SYNC_SCOPE.cutoff.date()
    partition = DisclosurePartition("sse", today, today)
    process = multiprocessing.get_context("spawn").Process(target=_exit_after_collected_page, args=(tmp_path, partition))
    process.start()
    try:
        process.join(20)
        assert process.exitcode == 23
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        process.close()
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    assert (tmp_path / "company_sources.sqlite3-wal").stat().st_size > 0
    with transport:
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
        next_page, = runtime.material.pending_partitions(partition)
        assert next_page == replace(partition, page=2, received_rows=1, expected_rows=2)
        with SQLiteSession(runtime.material.path) as raw:
            assert raw.run("SELECT code FROM partition_rows WHERE source_key='first'").require_one()[0] == SYNC_SCOPE.codes[0]
        runtime.facts.verify_publication()
    assert not physical


@pytest.mark.parametrize("deadline", (None, 10))
def test_field_publication_keeps_separate_commits_and_only_reuses_unlimited_writer(tmp_path, monkeypatch, deadline):
    runtime, reader, _, physical = BuildCompanyRuntime(tmp_path)
    scope = SYNC_SCOPE
    runtime.initialize(scope.codes, scope.cutoff)
    runtime.normalized._io_budget = CompanySyncIoBudget(deadline=deadline, monotonic=lambda: 0, cancel_requested=lambda: False)
    fact, = reader.read(scope.codes)
    connections = []
    original_run = SQLiteConnection.run
    original_publish = runtime.facts.publish

    def track(connection, sql, parameters=()):
        if sql.startswith(("INSERT INTO company_round_generation", "INSERT INTO company_round_intent",
                           "UPDATE company_round_intent SET confirmed_content_hash")):
            connections.append(connection)
        if sql.startswith("INSERT INTO company_round_intent"):
            with SQLiteSession(runtime.material.path) as source:
                assert source.run("SELECT 1 FROM company_round_generation WHERE scope=?", (parameters[0],)).fetchone()
        return original_run(connection, sql, parameters)

    def publish(*args, **kwargs):
        # An independent reader must see the durable intent before formal publication.
        with SQLiteSession(runtime.material.path) as source:
            assert source.run("SELECT 1 FROM company_round_intent WHERE scope=? AND confirmed_content_hash IS NULL",
                (kwargs["normalization"].scope,)).fetchone()
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(SQLiteConnection, "run", track)
    monkeypatch.setattr(runtime.facts, "publish", publish)
    runtime.normalized.publish_prepared(scope.codes, (replace(fact, pending_document_count=1),),
        (), (), (), scope.cutoff, field_rules_hash=CompanyFieldProofRulesHash())
    assert len(connections) == 3 and len(set(connections)) == (1 if deadline is None else 3)
    assert not runtime.normalized.has_pending_publication() and physical == []


@pytest.mark.parametrize("deadline", (10, float("inf")))
def test_round_keeps_only_unlimited_source_wal_open_and_releases_on_cancel(tmp_path, monkeypatch, deadline):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    today = SYNC_SCOPE.cutoff.date()
    partition = DisclosurePartition("sse", today, today)
    cancelled = False

    def stop_during_round(*args, **kwargs):
        nonlocal cancelled
        runtime.material.register_partition(partition, SYNC_SCOPE.cutoff)
        wal = tmp_path / "company_sources.sqlite3-wal"
        assert (wal.exists() and wal.stat().st_size > 0) == (deadline == float("inf"))
        assert runtime.material.pending_partitions(partition) == (partition,)
        with SQLiteSession(runtime.material.path) as other:
            assert other.run("PRAGMA wal_checkpoint(TRUNCATE)").require_one()[0] == 0
        cancelled = True
        raise CompanySyncInterrupted("test_cancel")

    monkeypatch.setattr(company_sync_runtime, "RunCompanySyncRound", stop_during_round)
    with transport:
        result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(None, None, None, deadline),
            cancel_requested=lambda: cancelled, monotonic=lambda: 0)
    assert result.cancelled and not physical
    with SQLiteSession(runtime.material.path) as other:
        assert other.run("PRAGMA journal_mode=DELETE").require_one()[0] == "delete"


@pytest.mark.parametrize("deadline", (10, float("inf")))
def test_real_empty_target_initializes_unavailable_and_runs_finite_families_with_explicit_source_gaps(tmp_path, deadline):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    initial, = reader.read(SYNC_SCOPE.codes)
    assert initial.financial is None and initial.financial_state.value == "unavailable"
    with transport:
        result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, deadline),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.processing_complete and not result.business_complete and not result.cancelled
    assert tuple(item.family for item in result.families) == SYNC_SCOPE.families
    assert len(physical) == sum(item.source_calls for item in result.families)
    assert result.publication_hash == reader.publication_identity()
    _assert_only_directory_coverage_advanced(initial, reader.read(SYNC_SCOPE.codes)[0])
    assert runtime.journal.can_refresh(result.round_id)


def test_new_same_day_cutoff_cannot_refill_an_exhausted_source_budget(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 1, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
        before = tuple(physical)
        publication = reader.publication_identity()
        second = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(hours=1), CompanySyncBudget(100, 200, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
        with pytest.raises(ValueError, match="company_sync_refresh_cutoff_before_active"):
            runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff - timedelta(minutes=1), CompanySyncBudget(100, 200, 20, 10),
                cancel_requested=lambda: False, monotonic=lambda: 0)
    assert first.budget_exhausted and first.processing_complete
    assert second.round_id == first.round_id and second.scope == first.scope
    assert tuple(physical) == before and runtime.journal.source_calls(first.round_id) == 1
    assert runtime.journal.unfinished_round().max_source_calls == 1 and reader.publication_identity() == publication


def test_next_day_refresh_keeps_the_old_exhausted_ledger_and_starts_a_dated_round(tmp_path):
    snapshots = []
    runtime, _reader, transport, physical = BuildCompanyRuntime(tmp_path, observe_scope=lambda scope, _query: snapshots.append((scope, len(physical))))
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 1, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
        second = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(days=1), CompanySyncBudget(100, 1, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert first.round_id != second.round_id and second.scope.cutoff.date() > first.scope.cutoff.date()
    assert len(physical) == 2 and runtime.journal.source_calls(first.round_id) == runtime.journal.source_calls(second.round_id) == 1
    assert snapshots == [(first.scope, 0), (second.scope, 1)]


def test_new_runtime_scope_excludes_news_and_resumes_same_request_budget(tmp_path):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(1, 20, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
        resumed = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 200, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert resumed.round_id == first.round_id and resumed.processing_complete
    assert runtime.journal.unfinished_round().max_source_calls == 20
    assert all(family.value != "news" for family in resumed.scope.families)
    assert "https://example.test/news" not in physical
    with SQLiteSession(runtime.inputs.path) as connection:
        assert connection.run("SELECT COUNT(*) FROM company_source_task WHERE family IN ('news','news_scope')").require_one()[0] == 0


@pytest.mark.parametrize("round_open", (True, False))
def test_unsupported_plan_admission_preserves_charged_requests(tmp_path, round_open):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    plans = tuple(CompanySyncPhasePlan(family, CanonicalDigest(family)) for family in SYNC_SCOPE.families)
    round_id = runtime.journal.begin(SYNC_SCOPE, plans, max_source_calls=20)
    request_hash = CanonicalDigest("recorded_request")
    with SQLiteSession(runtime.journal.path) as connection:
        connection.run("UPDATE company_sync_plan SET position=6 WHERE round_id=? AND family='fields'", (round_id,))
        connection.run("INSERT INTO company_sync_plan VALUES(?,'news',5,?,'[]',0)",
            (round_id, CanonicalDigest("retired_news")))
        connection.run("""INSERT INTO company_sync_step(round_id,family,step,state_hash,source_required)
            VALUES(?,'news',1,?,1)""", (round_id, CanonicalDigest("planned_request")))
        connection.run("""INSERT INTO company_sync_request(round_id,family,step,request_hash,host,method)
            VALUES(?,'news',1,?,'example.test','GET')""", (round_id, request_hash))
        if not round_open:
            connection.run("UPDATE company_sync_round SET active=0 WHERE round_id=?", (round_id,))
    assert runtime.journal.source_calls(round_id) == 1

    next_cutoff = SYNC_SCOPE.cutoff + timedelta(days=1)
    with transport:
        if round_open:
            with pytest.raises(CompanyDatabaseIncompatibleError) as initialize:
                runtime.initialize(SYNC_SCOPE.codes, next_cutoff)
            with pytest.raises(CompanyDatabaseIncompatibleError) as run:
                runtime.run(SYNC_SCOPE.codes, next_cutoff, CompanySyncBudget(1, 20, 20, 10),
                    cancel_requested=lambda: False, monotonic=lambda: 0)
            assert initialize.value.database_role is run.value.database_role is CompanyDatabaseRole.REQUEST_JOURNAL
        else:
            runtime.initialize(SYNC_SCOPE.codes, next_cutoff)
            result = runtime.run(SYNC_SCOPE.codes, next_cutoff, CompanySyncBudget(1, 20, 20, 10),
                cancel_requested=lambda: False, monotonic=lambda: 0)
            assert result.round_id != round_id and result.scope.cutoff == next_cutoff
    with SQLiteSession(runtime.journal.path) as connection:
        original = connection.run("SELECT active,max_source_calls FROM company_sync_round WHERE round_id=?", (round_id,))
        assert tuple(original.require_one()) == (int(round_open), 20)
        assert tuple(connection.run("SELECT family,request_hash,observed FROM company_sync_request").require_one()) == (
            "news", request_hash, 0,
        )
    assert not physical


def test_unfinished_round_resumes_original_time_and_does_not_refill_request_allowance(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(1, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
        assert first.paused and not physical
        result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff + timedelta(days=1), CompanySyncBudget(100, 200, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.processing_complete and result.scope == SYNC_SCOPE
    assert runtime.journal.unfinished_round().max_source_calls == 20


def test_old_formal_schema_rejected_before_other_databases_or_requests_are_created(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    with SQLiteSession(runtime.facts.path) as connection:
        connection.run("CREATE TABLE obsolete(value TEXT)")
    with pytest.raises(CompanyDatabaseIncompatibleError) as error:
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    assert error.value.database_role is CompanyDatabaseRole.FACTS
    assert not runtime.material.path.exists() and not runtime.inputs.path.exists() and not runtime.journal.path.exists()
    assert not physical
    transport.close()


def test_normal_financial_download_collects_multiple_issuers_in_one_page_without_pdf_fanout(tmp_path):
    from datetime import date

    from trader.download.domain.company_evidence import CompanyFinancial
    from trader.download.domain.company_source_records import (
        CompanyFinancialSourceObservation,
        CompanyFinancialSourceRecordHash,
    )
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    codes = ("600001", "600002")
    runtime.initialize(codes, SYNC_SCOPE.cutoff)
    notice_at = SYNC_SCOPE.cutoff - timedelta(days=1)
    observations = []
    for code in codes:
        financial = CompanyFinancial(code, date(2026, 9, 30), notice_at, 1, 2, 3, 4, 5, 6, 7, 8)
        security = f"{code}.SH"
        observations.append(CompanyFinancialSourceObservation(financial, security, notice_at, notice_at, SYNC_SCOPE.cutoff,
            "CNY", CompanyFinancialSourceRecordHash(financial, security, notice_at, notice_at, "CNY"), ()))
    def source(query, *, observed_at):
        runtime._financial_source.transport.get("https://example.test/financial", timeout=1)
        return CompanyFinancialSourcePage(1, 1, len(observations), len(observations), tuple(observations), "a" * 64)
    runtime._financial_source.financial_observations = source
    before = reader.read(codes)
    with transport:
        result = runtime.run(codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.processing_complete and not result.business_complete
    for previous, current in zip(before, reader.read(codes), strict=True):
        _assert_only_directory_coverage_advanced(previous, current)
    assert physical.count("https://example.test/financial") == 1
    with SQLiteSession(runtime.normalized.path) as normalized, SQLiteSession(runtime.facts.path) as formal:
        assert ReadCompanyFinancialObservations(normalized, codes) == tuple(observations)
        assert ReadCompanyFinancialObservations(formal, codes) == ()
        assert formal.run("SELECT COUNT(*) FROM company_input_receipt WHERE source='eastmoney_financial'").require_one()[0] == 0


def test_same_scope_manual_run_and_fresh_runtime_are_idempotent_without_source_or_head_changes(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        resumed = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
    assert resumed.round_id == first.round_id and resumed.publication_hash == first.publication_hash and not physical


def test_prepared_rules_change_defers_only_fields_and_retries_preflight_in_same_round(tmp_path, monkeypatch):
    from trader.download.infra import company_normalized_index

    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    budget = CompanySyncBudget(100, 20, 20, 10)
    with transport, monkeypatch.context() as change:
        change.setattr(company_normalized_index, "CompanyFieldProofRulesHash", lambda: b"x" * 32)
        first = runtime.run(
            SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, budget, cancel_requested=lambda: False, monotonic=lambda: 0,
        )
    fields = next(item for item in first.families if item.family is CompanySyncFamily.FIELDS)
    assert fields.steps == 1 and fields.result.failure == "company_prepared_rules_changed"
    assert fields.result.deferred and fields.result.accepted_inputs == 0
    assert not first.inputs_settled and not first.business_complete and physical
    assert runtime.journal.outstanding_family(first.round_id) is None
    plan = next(plan for plan in runtime.journal.unfinished_round().plans if plan.family is CompanySyncFamily.FIELDS)
    task = "preflight:" + plan.request_hash
    assert not runtime.inputs.task_done(first.scope.identity, "fields", task)
    previous_calls = runtime.journal.source_calls(first.round_id)
    resumed, _, transport, calls = BuildCompanyRuntime(tmp_path)
    resumed.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        second = resumed.run(
            SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, budget, cancel_requested=lambda: False, monotonic=lambda: 0,
        )
    assert second.round_id == first.round_id and second.processing_complete
    assert not calls and resumed.journal.source_calls(first.round_id) == previous_calls
    assert resumed.inputs.task_done(first.scope.identity, "fields", task)


def test_actual_local_rule_change_reproves_without_resetting_source_round_or_allowance(tmp_path, monkeypatch):
    from trader.download.infra import company_field_publication
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        first = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    consumed = sum(item.source_calls for item in first.families)
    old_hash = company_field_publication.CompanyFieldProofRulesHash()
    monkeypatch.setattr(company_field_publication, "COMPANY_FIELD_RULES", tuple(
        pair for pair in company_field_publication.COMPANY_FIELD_RULES if pair[0] != "end_date"
    ))
    assert company_field_publication.CompanyFieldProofRulesHash() != old_hash
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        final = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 200, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert final.round_id == first.round_id and final.scope == first.scope and not physical
    assert runtime.journal.unfinished_round().max_source_calls == 20
    assert sum(item.source_calls for item in final.families) == consumed
    with SQLiteSession(runtime.facts.path) as formal:
        assert formal.run("SELECT rules_hash FROM company_field_proof_rule").require_one()[0] == company_field_publication.CompanyFieldProofRulesHash()


def test_preflight_ack_before_marker_failure_resumes_local_work_without_blocking_source(tmp_path, monkeypatch):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    original = runtime.inputs.complete_task
    def failed(scope, family, task, accepted, input_hash):
        if family == "fields" and task.startswith("preflight:"):
            raise RuntimeError("preflight_marker_failure")
        return original(scope, family, task, accepted, input_hash)
    monkeypatch.setattr(runtime.inputs, "complete_task", failed)
    with transport, pytest.raises(RuntimeError, match="preflight_marker_failure"):
        runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
    assert not physical
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    with transport:
        result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.processing_complete and physical


def test_corrupt_formal_payload_is_rejected_before_new_database_or_budget_writes(tmp_path):
    from trader.infra.sqlite_publication import SqlitePublicationError
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    head = reader.publication_identity()
    journal_before = runtime.journal.path.read_bytes()
    with SQLiteSession(runtime.facts.path) as formal:
        formal.run("UPDATE company_facts SET pending_docs=99 WHERE code='600001'")
    with pytest.raises(SqlitePublicationError):
        runtime.initialize(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff)
    assert reader.publication_identity() == head
    assert runtime.journal.path.read_bytes() == journal_before and not physical
    transport.close()


def test_resume_filters_newly_ineligible_members_without_losing_fixed_scope_or_facts(tmp_path):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    codes = ("600001", "600002")
    runtime.initialize(codes, SYNC_SCOPE.cutoff)
    before = reader.read(codes)
    with transport:
        first = runtime.run(codes, SYNC_SCOPE.cutoff, CompanySyncBudget(1, 20, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
        assert first.paused and not physical
        result = runtime.run(("600001",), SYNC_SCOPE.cutoff + timedelta(days=1), CompanySyncBudget(100, 200, 20, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.scope.codes == codes and result.scope.cutoff == SYNC_SCOPE.cutoff
    assert runtime.journal.unfinished_round().max_source_calls == 20
    current, ineligible = reader.read(codes)
    _assert_only_directory_coverage_advanced(before[0], current)
    assert ineligible == before[1] and result.processing_complete
    assert all("population_members_became_ineligible" in item.result.gaps for item in result.families)


@pytest.mark.parametrize("cancelled", (False, True))
def test_entry_budget_or_cancel_stops_before_any_new_sql_or_http(tmp_path, cancelled):
    runtime, reader, transport, physical = BuildCompanyRuntime(tmp_path)
    result = runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 20, 20, 0),
        cancel_requested=lambda: cancelled, monotonic=lambda: 0)
    assert result.cancelled is cancelled and result.budget_exhausted is not cancelled
    assert not result.families and not result.publication_hash and not result.round_id
    assert not runtime.facts.path.exists() and not runtime.journal.path.exists() and not physical
    transport.close()
