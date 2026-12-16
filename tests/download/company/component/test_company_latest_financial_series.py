"""Frozen report order, exact missing issuers, pagination and scoped scoring observations."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from tests.helpers.download.company.normalized_round import (
    BuildNormalizationBaseline,
    FINANCIAL_CUTOFF,
    BuildNormalizedIndex,
    FinancialObservation,
    FinancialPage,
)
from tests.helpers.download.company.sync_runtime import BuildCompanyRuntime
from tests.helpers.download.company.financial_source import (
    FINANCIAL_RECEIVED_AT,
    FinancialSourcePayload,
    FinancialSourceRow,
)
from trader.download.application.company_financial_producer import BuildCompanyFinancialRoundQuery, ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_evidence import CompanyInputValidationFailure, CompanyLatestFinancialQuery
from trader.download.domain.company_sync import CompanyFinancialRequestIdentity, CompanySyncBudget, CompanySyncFamily, CompanySyncPhasePlan
from trader.download.domain.download_failure import DownloadValidationFailure
from trader.download.infra.company_structured_source import DecodeCompanyFinancialSourcePage
from trader.infra.http_contracts import HttpRequest


_Q3 = date(2026, 9, 30)
_H1 = date(2026, 6, 30)
_CODES = ("600001", "600002")


def _market(index, *, partial_target=False):
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF)
    first = FinancialObservation(eps=None)
    prior = FinancialObservation(period=_H1, code="600002" if partial_target else "600001")
    page = replace(FinancialPage(first, prior), total=1005, pages=3, raw_count=500,
                   first_order_key=(_Q3, "000001.SZ"), last_order_key=(_H1, prior.source_security_identity))
    index.accept(query, page, _CODES, FINANCIAL_CUTOFF)
    cursor = index.cursor(query, _CODES, FINANCIAL_CUTOFF)
    assert isinstance(cursor, CompanyLatestFinancialQuery) and cursor.securities == _CODES
    assert index.financial_observation_watermark(query, _CODES, FINANCIAL_CUTOFF) is None
    progress = index.financial_batch(query, _CODES, FINANCIAL_CUTOFF)
    assert progress.accepted_pages == 1 and progress.expected_pages is None
    assert progress.market_prefix.read_pages == 1 and progress.market_prefix.declared_pages == 3
    assert progress.market_prefix.exact_issuer_count == 1
    return query, cursor, first, prior


def _report_row(code, *, half_year=False):
    period = {"REPORT_DATE": "2026-06-30", "REPORT_TYPE": "中报"} if half_year else {}
    return FinancialSourceRow(SECUCODE=f"{code}.SH", SECURITY_CODE=code, **period)


def _decode_reports(query, *rows):
    payload = FinancialSourcePayload(*rows)
    if not query.securities:
        payload["result"].update(count=1005, pages=3)
    return DecodeCompanyFinancialSourcePage(
        payload, query, observed_at=FINANCIAL_RECEIVED_AT, response_hash=("b" if query.securities else "a") * 64,
    )


def _market_prefix(query):
    return _decode_reports(
        query,
        _report_row("600001"),
        *(_report_row(str(code)) for code in range(600003, 600501)),
        _report_row("600999", half_year=True),
    )


def _start_market(tmp_path, codes, limit=20):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(codes, FINANCIAL_RECEIVED_AT)

    def fetch(query, *, observed_at):
        assert not query.securities and observed_at == FINANCIAL_RECEIVED_AT
        transport.get("https://example.test/market", timeout=1)
        return _market_prefix(query)

    runtime._financial_source.financial_observations = fetch
    with transport:
        first = runtime.run(
            codes,
            FINANCIAL_RECEIVED_AT,
            CompanySyncBudget(2, limit, 20, 10),
            cancel_requested=lambda: False,
            monotonic=lambda: 0,
        )
    assert first.pause_reason == "step_limit" and physical == ["https://example.test/market"]
    return first


@pytest.mark.parametrize(("codes", "eligible", "requests", "failure"), [
    (("600001", "601002"), ("600001",), [], None),
    (("600001", "601002"), ("601002",), [], "company_financial_exact_no_eligible_witness"),
    (("600001", "600003", "601002"), ("600003", "601002"), [("600003", "601002")], None),
    (("600001", "601002", "601003"), ("600001", "601002"), [("600001", "601002")], None),
])
def test_resume_replans_unstarted_exact_group_with_current_targets_and_witness(tmp_path, codes, eligible, requests, failure):
    first = _start_market(tmp_path, codes)
    runtime, reader, transport, _ = BuildCompanyRuntime(tmp_path)
    now = FINANCIAL_RECEIVED_AT + timedelta(minutes=1)
    runtime._wall_clock = lambda: now
    dispatched = []

    def fetch(query, *, observed_at):
        assert observed_at == FINANCIAL_RECEIVED_AT
        dispatched.append(query.securities)
        transport.get("https://example.test/exact", timeout=1)
        return _decode_reports(query, _report_row(eligible[0]), _report_row("601002", half_year=True))

    runtime._financial_source.financial_observations = fetch
    with transport:
        result = runtime.run(
            eligible, now, CompanySyncBudget(12, 200, 20, 10), cancel_requested=lambda: False, monotonic=lambda: 0,
        )
    assert result.round_id == first.round_id and result.scope == first.scope
    assert runtime.journal.unfinished_round().max_source_calls == 20
    family = runtime.journal.family(first.round_id, CompanySyncFamily.FINANCIAL)
    assert family.result.failure == failure and family.unknown_attempts == 0
    assert dispatched == requests and family.source_calls == 1 + len(requests)
    assert family.accepted_inputs == len(set(codes).intersection({"600001", "600003"})) + 2 * len(requests)
    visible = reader.read_financial_scoring_observations(codes, as_of=now)
    assert tuple(row.observation.financial.code for row in visible) == (() if failure else eligible)
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_RECEIVED_AT)
    batch = runtime.normalized.financial_batch(query, codes, FINANCIAL_RECEIVED_AT)
    assert batch.market_prefix.read_pages == 1 and batch.pages_complete == (failure is None)


@pytest.mark.parametrize("reserved", [False, True])
def test_resume_reconciles_exact_intent_before_changed_qualification_and_keeps_budget(tmp_path, reserved):
    codes = ("600001", "601002")
    first = _start_market(tmp_path, codes, limit=2)
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)

    def interrupt(query, *, observed_at):
        assert query.securities == codes
        if reserved:
            runtime.journal.authorize_request(HttpRequest("GET", "https://example.test/exact", 1))
        raise KeyboardInterrupt

    runtime._financial_source.financial_observations = interrupt
    budget = CompanySyncBudget(10, 200, 20, 10)
    with transport, pytest.raises(KeyboardInterrupt):
        runtime.run(codes, FINANCIAL_RECEIVED_AT, budget, cancel_requested=lambda: False, monotonic=lambda: 0)
    resumed, _, fresh_transport, physical = BuildCompanyRuntime(tmp_path)
    with fresh_transport:
        result = resumed.run(
            ("600001",),
            FINANCIAL_RECEIVED_AT + timedelta(minutes=1),
            budget,
            cancel_requested=lambda: False,
            monotonic=lambda: 0,
        )
    assert result.round_id == first.round_id
    assert "https://example.test/financial" not in physical
    family = resumed.journal.family(first.round_id, CompanySyncFamily.FINANCIAL)
    assert family.source_calls == 1 + int(reserved) and family.unknown_attempts == int(reserved)
    assert resumed.journal.unfinished_round().max_source_calls == 2
    assert resumed.journal.source_calls(first.round_id) <= 2
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_RECEIVED_AT)
    cursor = resumed.normalized.cursor(query, codes, FINANCIAL_RECEIVED_AT)
    if reserved:
        assert family.result.failure == "source_attempt_unconfirmed" and cursor.securities == codes
    else:
        assert family.result.processed_scope_complete and cursor is None


@pytest.mark.parametrize("complete", [False, True])
def test_exact_commit_before_step_ack_survives_requalification_without_resending_pages(tmp_path, complete):
    codes = ("600001", "601002")
    first = _start_market(tmp_path, codes)
    runtime, _, transport, _ = BuildCompanyRuntime(tmp_path)

    def fetch(query, *, observed_at):
        assert query.securities == codes
        transport.get("https://example.test/exact", timeout=1)
        witness = _report_row("600001")
        if complete:
            return _decode_reports(query, witness, _report_row("601002", half_year=True))
        return replace(_decode_reports(query, witness), raw_count=500, pages=2, total=501)

    def interrupt(round_id, family, result):
        assert family is CompanySyncFamily.FINANCIAL and result.source_calls == 1
        raise KeyboardInterrupt

    runtime._financial_source.financial_observations = fetch
    runtime.journal.finish = interrupt
    budget = CompanySyncBudget(10, 20, 20, 10)
    with transport, pytest.raises(KeyboardInterrupt):
        runtime.run(codes, FINANCIAL_RECEIVED_AT, budget, cancel_requested=lambda: False, monotonic=lambda: 0)

    resumed, reader, fresh_transport, physical = BuildCompanyRuntime(tmp_path)
    now = FINANCIAL_RECEIVED_AT + timedelta(minutes=1)
    resumed._wall_clock = lambda: now
    with fresh_transport:
        result = resumed.run(("600001",), now, budget, cancel_requested=lambda: False, monotonic=lambda: 0)
    assert result.round_id == first.round_id and "https://example.test/financial" not in physical
    family = resumed.journal.family(first.round_id, CompanySyncFamily.FINANCIAL)
    assert family.source_calls == 2 and family.unknown_attempts == 0
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_RECEIVED_AT)
    cursor = resumed.normalized.cursor(query, codes, FINANCIAL_RECEIVED_AT)
    visible = reader.read_financial_scoring_observations(codes, as_of=now)
    if complete:
        assert cursor is None and family.result.processed_scope_complete
        assert tuple(row.observation.financial.code for row in visible) == ("600001",)
    else:
        assert family.result.failure == "company_financial_exact_partial_ineligible"
        assert cursor.page == 2 and cursor.securities == codes and not visible


@pytest.mark.parametrize("inserted", ["600001", "600002"])
def test_same_day_insert_inside_market_prefix_rolls_back_and_preserves_last_publication(tmp_path, inserted):
    codes = (*_CODES, "601002")
    cutoff = FINANCIAL_RECEIVED_AT
    before = cutoff - timedelta(days=1)
    runtime, reader, _, _ = BuildCompanyRuntime(tmp_path)
    runtime.initialize(codes, before)
    index = runtime.normalized
    old = ResolveCompanyFinancialScoringQuery(before)
    observation = FinancialObservation(cutoff=before, at=before, period=_H1, code="601002")
    index.accept(old, FinancialPage(observation), codes, before)
    assert index.publish_financial_scoring(old, codes, before, eligible_codes=codes, available_at=before)
    previous = reader.publication_identity()
    query = ResolveCompanyFinancialScoringQuery(cutoff)
    index.accept(query, _market_prefix(query), codes, cutoff)
    exact = index.cursor(query, codes, cutoff)
    witness = _report_row("600001")
    conflict = _decode_reports(exact, witness, _report_row(inserted, half_year=True))
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_version_changed"):
        index.accept(exact, conflict, codes, cutoff)

    resumed, reader, _, _ = BuildCompanyRuntime(tmp_path)
    index = resumed.normalized
    assert index.cursor(query, codes, cutoff) == exact
    assert not index.publish_financial_scoring(query, codes, cutoff, eligible_codes=codes, available_at=cutoff)
    assert reader.publication_identity() == previous
    assert [row.observation for row in reader.read_financial_scoring_observations(codes, as_of=cutoff)] == [observation]
    valid = _decode_reports(exact, witness, _report_row("601002", half_year=True))
    index.accept(exact, valid, codes, cutoff)
    assert index.cursor(query, codes, cutoff) is None
    assert index.latest_financial_observations(query, codes, cutoff) == valid.observations


def test_exact_group_requires_witness_and_keeps_new_report_null_when_older_value_exists(tmp_path):
    index, _ = BuildNormalizedIndex(tmp_path, BuildNormalizationBaseline(tmp_path / "baseline"))
    query, exact, first, prior = _market(index)
    target = FinancialObservation(code="600002", period=_H1)
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_ineligible"):
        index.accept(exact, FinancialPage(first, prior, target), _CODES, FINANCIAL_CUTOFF, eligible_codes=("600001",))
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_witness_missing"):
        index.accept(exact, FinancialPage(target), _CODES, FINANCIAL_CUTOFF)
    assert index.cursor(query, _CODES, FINANCIAL_CUTOFF) == exact
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_version_changed"):
        index.accept(exact, FinancialPage(FinancialObservation(eps=99), prior, target), _CODES, FINANCIAL_CUTOFF)
    index.accept(exact, FinancialPage(first, prior, target), _CODES, FINANCIAL_CUTOFF)
    assert index.cursor(query, _CODES, FINANCIAL_CUTOFF) is None
    assert index.latest_financial_observations(query, _CODES, FINANCIAL_CUTOFF) == (first, target)
    progress = index.financial_batch(query, _CODES, FINANCIAL_CUTOFF)
    assert progress.pages_complete and progress.expected_pages == 2 and progress.accepted_raw_rows == 503
    assert progress.market_prefix.read_rows == 500 and progress.market_prefix.declared_rows == 1005
    assert dict(progress.missing_fields)["basic_eps"] == 1


def test_duplicate_disappearing_version_and_late_new_key_cannot_be_signed(tmp_path):
    index, _ = BuildNormalizedIndex(tmp_path, BuildNormalizationBaseline(tmp_path / "baseline"))
    query, exact, first, prior = _market(index, partial_target=True)
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_witness_missing"):
        index.accept(exact, FinancialPage(first), _CODES, FINANCIAL_CUTOFF)
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_version_changed"):
        index.accept(exact, FinancialPage(first, FinancialObservation(code="600002"), prior), _CODES, FINANCIAL_CUTOFF)
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_exact_version_changed"):
        changed = FinancialObservation(code="600002", period=_H1, eps=99)
        index.accept(exact, FinancialPage(first, changed), _CODES, FINANCIAL_CUTOFF)
    assert not index.latest_financial_observations(query, _CODES, FINANCIAL_CUTOFF)
    index.accept(exact, FinancialPage(first, prior), _CODES, FINANCIAL_CUTOFF)
    assert index.latest_financial_observations(query, _CODES, FINANCIAL_CUTOFF) == (first, prior)


def test_fully_witnessed_missing_issuer_stays_unknown(tmp_path):
    index, _ = BuildNormalizedIndex(tmp_path, BuildNormalizationBaseline(tmp_path / "baseline"))
    query, exact, first, prior = _market(index)
    index.accept(exact, FinancialPage(first, prior), _CODES, FINANCIAL_CUTOFF)
    assert index.latest_financial_observations(query, _CODES, FINANCIAL_CUTOFF) == (first,)
    assert index.financial_batch(query, _CODES, FINANCIAL_CUTOFF).latest_observed_stocks == 1


def test_new_quarter_without_reports_scans_visible_period_and_never_cuts_off_an_open_period(tmp_path):
    index, _ = BuildNormalizedIndex(tmp_path, BuildNormalizationBaseline(tmp_path / "baseline"))
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF)
    observed = FinancialObservation(period=_H1)
    first = replace(FinancialPage(observed), pages=3, total=1001, raw_count=500,
                    first_order_key=(_H1, "000001.SZ"), last_order_key=(_H1, "600099.SH"))
    index.accept(query, first, _CODES, FINANCIAL_CUTOFF)
    second = index.cursor(query, _CODES, FINANCIAL_CUTOFF)
    assert second.page == 2 and not second.securities
    with pytest.raises(CompanyInputValidationFailure, match="company_financial_group_order_changed"):
        index.accept(second, replace(first, observations=(), page=2, first_order_key=first.last_order_key),
                     _CODES, FINANCIAL_CUTOFF)
    assert index.cursor(query, _CODES, FINANCIAL_CUTOFF) == second
    next_scope = ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF + timedelta(days=1))
    assert index.cursor(next_scope, _CODES, FINANCIAL_CUTOFF + timedelta(days=1)).page == 1


def test_resolve_previous_request_identity_and_keep_physical_unknown_distinct():
    full = BuildCompanyFinancialRoundQuery(FINANCIAL_CUTOFF)
    plan = CompanySyncPhasePlan(CompanySyncFamily.FINANCIAL, CompanyFinancialRequestIdentity(full, "observations"))
    assert ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF, plan) == full
    latest = ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF)
    assert latest != full and CompanyFinancialRequestIdentity(latest, "observations") != plan.request_hash
    with pytest.raises(ValueError, match="company_financial_source_plan_unknown"):
        ResolveCompanyFinancialScoringQuery(FINANCIAL_CUTOFF, replace(plan, request_hash="a" * 64))


def test_interrupted_old_window_keeps_unknown_network_attempt_and_is_not_reissued_as_new_market_query(tmp_path):
    runtime, _, transport, physical = BuildCompanyRuntime(tmp_path)
    runtime.initialize(_CODES, FINANCIAL_CUTOFF)
    old = BuildCompanyFinancialRoundQuery(FINANCIAL_CUTOFF)
    def interrupt(query, *, observed_at):
        assert query == old and observed_at == FINANCIAL_CUTOFF
        runtime.journal.authorize_request(HttpRequest("GET", "https://example.test/old-financial", 10))
        raise KeyboardInterrupt
    runtime._financial_source.financial_observations = interrupt
    budget = CompanySyncBudget(100, 20, 20, 10)
    with transport, pytest.raises(KeyboardInterrupt):
        runtime.run(_CODES, FINANCIAL_CUTOFF, budget, cancel_requested=lambda: False, monotonic=lambda: 0, financial_query=old)
    previous = runtime.journal.unfinished_round()
    resumed, _, fresh_transport, fresh = BuildCompanyRuntime(tmp_path)
    with fresh_transport:
        result = resumed.run(_CODES, FINANCIAL_CUTOFF + timedelta(days=1), budget, cancel_requested=lambda: False,
                             monotonic=lambda: 0, new_refresh=False)
    assert result.round_id == previous.round_id and result.scope.cutoff == FINANCIAL_CUTOFF
    assert resumed.journal.family(result.round_id, CompanySyncFamily.FINANCIAL).unknown_attempts == 1
    assert not physical and "https://example.test/financial" not in fresh


def test_repeated_version_keeps_first_observation_with_a_distinct_next_round_market_receipt(tmp_path):
    index, _ = BuildNormalizedIndex(tmp_path, BuildNormalizationBaseline(tmp_path / "baseline"))
    observation = FinancialObservation()
    next_cutoff = FINANCIAL_CUTOFF + timedelta(days=1)
    marks = []
    for when in (FINANCIAL_CUTOFF, next_cutoff):
        query = ResolveCompanyFinancialScoringQuery(when)
        index.accept(query, FinancialPage(replace(observation, observed_at=when)), _CODES, when)
        assert index.latest_financial_observations(query, _CODES, when) == (observation,)
        marks.append(index.financial_observation_watermark(query, _CODES, when))
    assert all(marks) and marks[0] != marks[1]


def test_provider_requires_accepted_results_and_exact_code_and_report_order():
    query = ResolveCompanyFinancialScoringQuery(FINANCIAL_RECEIVED_AT)
    def decode(payload, q=query):
        return DecodeCompanyFinancialSourcePage(payload, q, observed_at=FINANCIAL_RECEIVED_AT, response_hash="a" * 64)
    with pytest.raises(DownloadValidationFailure, match="structured_source_not_accepted"):
        decode({"success":False, "code":9201, "result":None})
    row = FinancialSourceRow()
    older = FinancialSourceRow(REPORT_DATE="2026-06-30", REPORT_TYPE="中报")
    with pytest.raises(DownloadValidationFailure, match="financial_report_order_invalid"):
        decode(FinancialSourcePayload(older, row))
    with pytest.raises(DownloadValidationFailure, match="financial_security_filter_ignored"):
        decode(FinancialSourcePayload(row), replace(query, securities=("600001",)))
    valid = decode(FinancialSourcePayload(row, older))
    assert valid.first_order_key[0] == _Q3 and valid.last_order_key[0] == _H1
    with pytest.raises(DownloadValidationFailure, match="financial_date_filter_ignored"):
        decode(FinancialSourcePayload(FinancialSourceRow(NOTICE_DATE="2026-11-17")))
    with pytest.raises(DownloadValidationFailure, match="company_financial_source_time_invalid"):
        decode(FinancialSourcePayload(FinancialSourceRow(UPDATE_DATE="2026-11-17")))
