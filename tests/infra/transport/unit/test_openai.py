"""Offline Responses protocol, retries, and concurrent grant accounting."""

from __future__ import annotations

import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from trader.infra.http_contracts import HttpConnectionError, HttpResponse, HttpTimeout
from trader.infra.openai.access import ApproveLocalAccess, LoadLocalAccess, LocalAccess, RenewLocalAccess
from trader.infra.openai.budget import BudgetError, OpenAIBudget
from trader.infra.openai.candidates import ManualCandidateExtractor
from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel, OpenAIRequest, OpenAIUsage
from trader.infra.openai.ledger import LockedLedger, ReadLedger, WriteLedger
from trader.infra.settings.models import GptSettings

NOW = datetime(2027, 1, 4, 14, 35, tzinfo=ZoneInfo("Asia/Shanghai"))
GRANT = OpenAIGrant(
    organization="org-fixture", project="proj-fixture", starts_at=NOW - timedelta(days=1),
    expires_at=NOW + timedelta(days=2), allowance_nusd=5_000_000_000, protected_nusd=200_000_000,
    request_limit=20, requests_per_minute=10, models=tuple(OpenAIModel), search_domains=("sse.com.cn",),
    price_verified=True, credit_only_verified=True,
)
TASK = OpenAIRequest(
    "20270104.1435.batch02", OpenAIModel.SOL, "fixture-instructions", "fixture-input",
    "count", '{"type":"object","properties":{"n":{"type":"integer"}},"required":["n"],"additionalProperties":false}',
    500,
)


def _parse(data):
    if type(data["n"]) is not int or not 0 <= data["n"] <= 10:
        raise ValueError("invalid_counter")
    return data["n"]


def _response(text='{"n":3}', *, searches=(), **overrides):
    body = {
        "status": "completed", "model": TASK.model.value + "-2027-01-01",
        "usage": {
            "input_tokens": 3000, "output_tokens": 150,
            "input_tokens_details": {"cached_tokens": 800, "cache_write_tokens": 1200},
        },
        "output": [
            *({"type": "web_search_call", "status": "completed", "action": {"sources": [{"url": url}]}}
              for url in searches),
            {"type": "message", "status": "completed", "role": "assistant",
             "content": [{"type": "output_text", "text": text}]},
        ],
        **overrides,
    }
    return HttpResponse(200, json.dumps(body).encode())


class _Scenario:
    def __init__(self, path, *responses, grant=GRANT):
        self.grant = grant
        self.elapsed = 0.0
        self.cancelled = False
        self.transport = MagicMock()
        self.transport.__enter__.return_value = self.transport
        self.transport.post.side_effect = responses
        self.budget = OpenAIBudget(path, lambda: NOW + timedelta(seconds=self.elapsed))
        self.budget.initialize(grant)
        self.client = OpenAIClient(
            GptSettings(True, 20, "", "fixture-secret"), self.budget, lambda: self.transport,
            authorize=lambda: self.grant, cancel_requested=lambda: self.cancelled,
            monotonic=lambda: self.elapsed, sleep=self._advance, jitter=lambda: 0.2,
        )

    def _advance(self, seconds):
        self.elapsed += seconds

    def run(self, task=TASK, deadline=45):
        return self.client.respond(task, deadline=deadline, parse=_parse)

    def rows(self):
        return json.loads(self.budget.path.read_bytes())["attempts"]


def test_verified_host_access_requires_matching_ledger_credential_period_and_measured_timeout(tmp_path):
    grant = replace(GRANT, search_domains=(), verified_search_call_limit=0, trading_days=(NOW.date(),))
    clock = [NOW]
    budget = OpenAIBudget(tmp_path / "metadata/openai.json", lambda: clock[0])
    access = LocalAccess(grant, 7897, 10, 11, 12, 9, 20)
    assert LoadLocalAccess(budget, "fixture", 20) is None
    with pytest.raises(ValueError, match="unverified_local_access"):
        ApproveLocalAccess(access, budget, "fixture")
    assert not budget.path.exists()
    budget.initialize(grant)
    ApproveLocalAccess(access, budget, "fixture")
    assert LoadLocalAccess(budget, "fixture", 20) == access
    assert LoadLocalAccess(budget, "changed", 20) is None
    assert LoadLocalAccess(budget, "fixture", 10) is None
    with pytest.raises(FileExistsError):
        ApproveLocalAccess(access, budget, "fixture")
    with pytest.raises(ValueError, match="invalid_local_access"):
        replace(access, scan_seconds=float("nan"))
    clock[0] = grant.expires_at
    assert LoadLocalAccess(budget, "fixture", 20) is None
    clock[0] = NOW
    path = budget.path
    data = json.loads(path.read_text())
    data["approval"]["access"]["grant"]["allowance_nusd"] += 1
    path.write_text(json.dumps(data))
    assert LoadLocalAccess(budget, "fixture", 20) is None
    path.write_text("[]")
    assert LoadLocalAccess(budget, "fixture", 20) is None


def test_response_uses_fixed_endpoint_strict_schema_and_cache_receipt(tmp_path, caplog):
    scenario = _Scenario(tmp_path / "ledger", _response())
    result = scenario.run(deadline=7)
    assert result.value == 3 and result.attempts == 1 and not result.error
    assert result.usage == OpenAIUsage(3000, 150, 800, 1200, 0)
    row, = scenario.rows()
    assert row["model"] == TASK.model.value
    assert row["cost"] == 2_000_000 + 80_000 + 3_000_000 + 1_500_000
    assert row["reserved"] > row["cost"] and row["outcome"] == "completed"
    args, options = scenario.transport.post.call_args
    assert args == ("https://api.openai.com/v1/responses",)
    assert options["timeout"] == 7 and options["deadline"] == 7
    assert options["headers"] == {
        "Authorization": "Bearer fixture-secret", "OpenAI-Organization": GRANT.organization,
        "OpenAI-Project": GRANT.project,
    }
    body = options["json"]
    assert body["store"] is False and body["service_tier"] == "default"
    assert body["text"]["format"]["strict"] is True and body["text"]["format"]["type"] == "json_schema"
    assert "tools" not in body and "temperature" not in body and "reasoning_content" not in body
    scenario.transport.__exit__.assert_called_once()
    for secret in ("fixture-secret", TASK.input_text, TASK.instructions):
        assert secret not in caplog.text + repr(result) + repr(scenario.client) + repr(TASK)
        assert secret.encode() not in scenario.budget.path.read_bytes()


def test_reconcile_verified_balance_retains_unknown_cost_and_renews_only_on_explicit_approval(tmp_path):
    days = (NOW.date(), NOW.date() + timedelta(days=1))
    grant = replace(GRANT, search_domains=(), trading_days=days)
    scenario = _Scenario(tmp_path / "ledger", _response(), HttpTimeout("fixture"), grant=grant)
    access = LocalAccess(grant, 7897, 10, 11, 12, 9, 20)
    ApproveLocalAccess(access, scenario.budget, "fixture")
    assert scenario.run().value == 3
    assert scenario.run(replace(TASK, task="unsettled")).error == "timeout"
    before = scenario.rows()
    prior = ReadLedger(scenario.budget.path).periods[-1].authorization
    balance = 4_000_000_000
    current = replace(grant, allowance_nusd=balance + before[0]["cost"], protected_nusd=1_000_000_000)
    update = replace(access, grant=current)
    for identity, amount in (("mismatch", balance), (prior, balance + 1)):
        with pytest.raises(BudgetError, match="period_unverified"):
            RenewLocalAccess(
                update, scenario.budget, "fixture", previous_authorization=identity, verified_balance_nusd=amount,
            )
        assert LoadLocalAccess(scenario.budget, "fixture", 20) == access
    RenewLocalAccess(
        update, scenario.budget, "fixture", previous_authorization=prior, verified_balance_nusd=balance,
    )
    assert scenario.rows() == before and LoadLocalAccess(scenario.budget, "fixture", 20) == update
    assert not scenario.budget.matches(grant)
    allowance = scenario.budget.allowance(current)
    assert allowance.remaining_nusd == balance - 1_000_000_000 - before[1]["reserved"]
    assert allowance.sessions == 2 and allowance.daily_nusd == (current.allowance_nusd - 1_000_000_000) // 2
    scenario.elapsed += 86400
    assert scenario.budget.allowance(current).daily_nusd == allowance.remaining_nusd
    scenario.elapsed += 86400
    assert LoadLocalAccess(scenario.budget, "fixture", 20) is None
    prior = ReadLedger(scenario.budget.path).periods[-1].authorization
    renewed = replace(
        current, starts_at=current.expires_at, expires_at=current.expires_at + timedelta(days=30),
        trading_days=(current.expires_at.date(),), allowance_nusd=100_000_000_000,
    )
    RenewLocalAccess(
        replace(access, grant=renewed), scenario.budget, "fixture",
        previous_authorization=prior, verified_balance_nusd=renewed.allowance_nusd,
    )
    assert not scenario.budget.matches(current) and scenario.rows() == before
    assert scenario.budget.allowance(renewed).remaining_nusd == 99_000_000_000


def test_trading_day_average_uses_projected_scan_cost_and_shared_manual_accrual(tmp_path):
    grant = replace(
        GRANT, allowance_nusd=5_000_000_000, protected_nusd=1_000_000_000,
        trading_days=(NOW.date(), NOW.date() + timedelta(days=1)),
    )
    scenario = _Scenario(tmp_path / "ledger", grant=grant)
    requests = tuple((replace(TASK, task=f"scan.{index}"), 100_000) for index in range(10))
    # Nine upper bounds exceed the daily mean but the expected scan plus finals fits.
    scenario.budget.require_coverage(requests[:9], grant, timeout_seconds=1)
    with pytest.raises(BudgetError, match="budget_exhausted"):
        scenario.budget.require_coverage(requests, grant, timeout_seconds=1)
    manual = replace(TASK, manual_run="run.1")
    row = scenario.budget.reserve(manual, grant, attempt=1, input_limit=35_000)
    assert row.amount_nusd == 92_500_000
    second = replace(manual, task="other", manual_run="run.2")
    with pytest.raises(BudgetError, match="manual_limit"):
        scenario.budget.reserve(second, grant, attempt=1, input_limit=35_000)
    scenario.elapsed += 86400
    assert scenario.budget.reserve(second, grant, attempt=1, input_limit=35_000)
    assert scenario.budget.allowance(grant).manual_remaining_nusd == 15_000_000


@pytest.mark.parametrize(("model", "estimate"), [
    (OpenAIModel.SOL, 30_000_000), (OpenAIModel.ASTRA, 400_000_000),
])
def test_short_context_rate_card(model, estimate):
    inputs, outputs = {
        OpenAIModel.SOL: (10_000, 1_000),
        OpenAIModel.ASTRA: (20_000, 6_000),
    }[model]
    assert OpenAIUsage(inputs, outputs, 0, 0, 0).cost_nusd(model) == estimate


def test_search_requires_verified_bound_and_accounts_each_call_and_input(tmp_path):
    url = "https://www.sse.com.cn/fixture"
    scenario = _Scenario(tmp_path / "ledger")
    task = replace(TASK, search_domains=("sse.com.cn",), max_search_calls=2)
    assert scenario.run(task).error == "authorization_required"
    scenario = _Scenario(tmp_path / "search", _response(searches=(url, url)),
                         grant=replace(GRANT, verified_search_input_limit=300_000, verified_search_call_limit=2))
    assert scenario.run(replace(task, search_domains=("example.com",))).error == "authorization_required"
    result = scenario.run(task)
    assert result.sources == (url,) and result.usage.search_calls == 2
    row, = scenario.rows()
    assert row["cost"] == 26_580_000
    assert row["reserved"] == 300_000 * 5000 + 500 * 15000 + 20_000_000
    body = scenario.transport.post.call_args.kwargs["json"]
    assert body["max_tool_calls"] == 2
    assert body["tools"] == [{"type": "web_search", "filters": {"allowed_domains": ["sse.com.cn"]}}]
    assert body["include"] == ["web_search_call.action.sources"]


def test_search_rejects_untrusted_source_hostname(tmp_path):
    scenario = _Scenario(tmp_path / "ledger", _response(searches=("https://sse.com.cn.evil.com/a",)),
                         grant=replace(GRANT, verified_search_input_limit=40_000, verified_search_call_limit=1))
    result = scenario.run(replace(TASK, search_domains=("sse.com.cn",), max_search_calls=1))
    assert result.error == "invalid_output" and not result.sources


def test_429_and_network_retries_reserve_every_attempt_and_share_deadline(tmp_path):
    temporary = HttpResponse(429, b'{"error":{"code":"rate_limit_exceeded"}}', (("ReTry-AftER", "3"),))
    scenario = _Scenario(tmp_path / "ledger", temporary, HttpConnectionError("fixture"), _response())
    result = scenario.run()
    assert result.value == 3 and result.attempts == 3 and scenario.elapsed == pytest.approx(5.2)
    assert scenario.transport.post.call_count == scenario.transport.__exit__.call_count == 3
    assert [(row["attempt"], row["outcome"]) for row in scenario.rows()] == [
        (1, "temporary_limit"), (2, "connection_error"), (3, "completed"),
    ]
    assert scenario.rows()[1]["cost"] is None


def test_5xx_and_schema_repair_share_two_retries(tmp_path):
    scenario = _Scenario(tmp_path / "ledger", HttpResponse(503, b""), _response('{"n":-1}'), _response('{"n":2}'))
    result = scenario.run()
    assert result.value == 2 and result.attempts == 3
    calls = scenario.transport.post.call_args_list
    assert calls[0].kwargs["json"]["instructions"] != calls[2].kwargs["json"]["instructions"]
    assert scenario.rows()[1]["cost"] == 6_580_000


def test_invalid_json_and_duplicate_fields_only_repaired_once(tmp_path):
    scenario = _Scenario(tmp_path / "ledger", _response("{"), _response('{"n":1,"n":2}'))
    result = scenario.run()
    assert result.error == "schema_error" and result.attempts == 2
    assert all(row["cost"] == 6_580_000 for row in scenario.rows())


@pytest.mark.parametrize(("response", "failure"), [
    (HttpResponse(400, b"fixture-secret"), "request_rejected"),
    (HttpResponse(401, b""), "authentication"),
    (HttpResponse(429, b'{"error":{"code":"insufficient_quota"}}'), "quota"),
    (HttpTimeout("fixture-secret"), "timeout"),
    (HttpResponse(200, b"{}", (("OpenAI-Organization", "other"),)), "account_mismatch"),
    (_response(status="incomplete"), "incomplete"),
    (_response(usage={}), "invalid_receipt"),
    (_response(model="other"), "model_mismatch"),
    (_response(usage={"input_tokens": 6000, "output_tokens": 501,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 6000}}), "reservation_exceeded"),
])
def test_permanent_failure_timeout_or_unknown_usage_never_retries(tmp_path, response, failure, caplog):
    scenario = _Scenario(tmp_path / "ledger", response)
    result = scenario.run()
    assert result.error == failure and result.attempts == 1 and result.value is None
    assert "fixture-secret" not in caplog.text + repr(result)
    assert scenario.transport.post.call_count == 1
    if failure in {"invalid_receipt", "quota", "model_mismatch", "account_mismatch", "reservation_exceeded"}:
        assert scenario.run(replace(TASK, task="other")).error == "reconciliation_required"
    if failure == "timeout":
        row, = scenario.rows()
        assert row["cost"] is None and row["reserved"] > 0
        assert scenario.run().error == "duplicate_task"


@pytest.mark.parametrize(("change", "error"), [
    ({"credit_only_verified": False}, "authorization_required"),
    ({"price_verified": False}, "authorization_required"),
    ({"organization": "other"}, "period_unverified"),
    ({"models": (OpenAIModel.ASTRA,)}, "authorization_required"),
    ({"expires_at": NOW}, "authorization_required"),
    ({"request_limit": 0}, "request_limit"),
    ({"requests_per_minute": 0}, "rate_limit"),
    ({"allowance_nusd": GRANT.protected_nusd}, "budget_exhausted"),
])
def test_unverified_or_depleted_grants_fail_closed(tmp_path, change, error):
    grant = replace(GRANT, **change)
    scenario = _Scenario(tmp_path / "ledger", grant=grant if error.endswith(("limit", "exhausted")) else GRANT)
    scenario.grant = grant
    assert scenario.run().error == error and not scenario.rows()
    scenario.transport.post.assert_not_called()


def test_uninitialized_corrupt_and_changed_period_never_create_allowance(tmp_path):
    scenario = _Scenario(tmp_path / "ledger")
    changed = replace(GRANT, starts_at=NOW, expires_at=NOW + timedelta(days=30))
    with pytest.raises(BudgetError, match="period_unverified"):
        scenario.budget.initialize(changed)
    scenario.grant = changed
    assert scenario.run().error == "period_unverified"
    scenario.grant = GRANT
    path = tmp_path / "missing"
    scenario.client = replace(scenario.client, budget=replace(scenario.budget, path=path))
    assert scenario.run().error == "ledger_unavailable" and not path.exists()
    path.write_bytes(b"malformed fixture")
    assert scenario.run().error == "ledger_unavailable" and path.read_bytes() == b"malformed fixture"
    scenario.transport.post.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"allowance_nusd": GRANT.allowance_nusd * 2}, {"protected_nusd": 0}, {"request_limit": 21},
    {"requests_per_minute": 11}, {"verified_search_input_limit": 50_000}, {"project": "proj-other"},
])
def test_reprovisioning_cannot_change_verified_limits(tmp_path, changes):
    scenario = _Scenario(tmp_path / "ledger")
    scenario.budget.initialize(GRANT)
    scenario.grant = replace(GRANT, **changes)
    with pytest.raises(BudgetError, match="period_unverified"):
        scenario.budget.initialize(scenario.grant)
    assert scenario.run().error == "period_unverified"
    scenario.transport.post.assert_not_called()


def test_locked_budget_at_short_deadline_never_sends(tmp_path):
    scenario = _Scenario(tmp_path / "ledger")
    with LockedLedger(scenario.budget.path, 1):
        result = scenario.run(deadline=0.01)
        assert result.error == "ledger_unavailable" and result.attempts == 0
    scenario.transport.post.assert_not_called()
    assert not scenario.rows()


def test_only_matching_receipt_can_settle_once(tmp_path):
    scenario = _Scenario(tmp_path / "ledger")
    reservation = scenario.budget.reserve(TASK, GRANT, attempt=1, input_limit=10_000)
    usage = OpenAIUsage(4000, 100, 0, 0, 0)
    for mismatch in ({"task_digest": "other"}, {"attempt": 2}, {"amount_nusd": 1}, {"model": OpenAIModel.ASTRA}):
        with pytest.raises(BudgetError, match="reservation_mismatch"):
            scenario.budget.settle(replace(reservation, **mismatch), "completed", usage)
    assert scenario.rows()[0]["outcome"] == "pending"
    scenario.budget.settle(reservation, "completed", usage)
    with pytest.raises(BudgetError, match="reservation_mismatch"):
        scenario.budget.settle(reservation, "completed", usage)
    assert scenario.rows()[0]["cost"] == 9_000_000


def test_late_receipt_is_charged_but_not_returned(tmp_path):
    scenario = _Scenario(tmp_path / "ledger")

    def late(*_args, **_options):
        scenario.elapsed = 3
        return _response()

    scenario.transport.post.side_effect = late
    result = scenario.run(deadline=2)
    assert result.error == "deadline" and result.value is None and result.attempts == 1
    assert scenario.rows()[0]["cost"] == 6_580_000


def test_manual_extractor_restricts_run_model_tools_and_billing_bucket(tmp_path):
    grant = replace(GRANT, verified_search_input_limit=50_000, verified_search_call_limit=2)
    scenario = _Scenario(tmp_path / "ledger", _response(), grant=grant)
    with pytest.raises(ValueError, match="manual_run_required"):
        ManualCandidateExtractor(scenario.client, "")
    extractor = ManualCandidateExtractor(scenario.client, "run1", ("sse.com.cn",))
    options = {
        "task": TASK.task, "manual_run": "run1", "input_text": TASK.input_text, "instructions": TASK.instructions,
        "schema_name": TASK.schema_name, "schema_json": TASK.schema_json, "parse": _parse, "deadline": 30,
    }
    for run in ("", "run2"):
        assert extractor.extract(**{**options, "manual_run": run}).error == "manual_run_mismatch"
    assert extractor.extract(**options, search_domains=("other.cn",)).error == "search_not_permitted"
    for option in ({"model": OpenAIModel.ASTRA}, {"use_protected": True}, {"max_search_calls": 3}):
        with pytest.raises(TypeError):
            extractor.extract(**options, **option)
    scenario.transport.post.assert_not_called()
    assert extractor.extract(**options, search_domains=("sse.com.cn",)).value == 3
    payload = scenario.transport.post.call_args.kwargs["json"]
    assert payload["model"] == "gpt-6.1-sol" and payload["max_tool_calls"] == 1
    assert scenario.rows()[0]["manual_run"]
    limited = _Scenario(tmp_path / "limited", grant=replace(GRANT, allowance_nusd=GRANT.protected_nusd))
    local_only = ManualCandidateExtractor(limited.client, "run1")
    assert local_only.extract(**options).error == "budget_exhausted"
    limited.transport.post.assert_not_called()


def test_retry_budget_and_stop_checked_before_each_dispatch(tmp_path):
    scenario = _Scenario(tmp_path / "ledger", HttpResponse(503, b""), grant=replace(GRANT, request_limit=1))
    assert scenario.run().error == "request_limit"
    assert scenario.transport.post.call_count == 1
    scenario.cancelled = True
    assert scenario.run().error == "cancelled"
    scenario.cancelled = False
    assert scenario.run(deadline=scenario.elapsed).error == "deadline"


def test_revoked_grant_after_reservation_never_sends(tmp_path):
    scenario = _Scenario(tmp_path / "ledger")
    approvals = iter((GRANT, None))
    scenario.client = replace(scenario.client, authorize=lambda: next(approvals))
    assert scenario.run().error == "authorization_required"
    assert scenario.rows()[0]["outcome"] == "unsent"
    scenario.transport.post.assert_not_called()


def test_approved_host_rechecks_credential_binding_after_reservation(tmp_path, monkeypatch):
    grant = replace(GRANT, search_domains=(), trading_days=(NOW.date(),))
    scenario = _Scenario(tmp_path / "ledger", grant=grant)
    access = LocalAccess(grant, 7897, 10, 11, 12, 9, 20)
    ApproveLocalAccess(access, scenario.budget, scenario.client.settings.api_key)
    scenario.client = replace(scenario.client, local_access=access)
    reserve = OpenAIBudget.reserve

    def revoke(*args, **kwargs):
        row = reserve(*args, **kwargs)
        with LockedLedger(scenario.budget.path, 1):
            WriteLedger(scenario.budget.path, replace(ReadLedger(scenario.budget.path), approval=None))
        return row

    monkeypatch.setattr(OpenAIBudget, "reserve", revoke)
    assert scenario.run().error == "authorization_required"
    assert scenario.rows()[0]["outcome"] == "unsent"
    assert scenario.budget.allowance(grant).today_spent_nusd == 0
    scenario.transport.post.assert_not_called()


def test_new_period_keeps_last_minute_and_restarts_cannot_repeat_ten_to_six(tmp_path):
    grant = replace(
        GRANT, expires_at=NOW + timedelta(hours=9, minutes=25), protected_nusd=1_000_000_000,
        requests_per_minute=1, search_domains=(), trading_days=(NOW.date(),),
    )
    scenario = _Scenario(tmp_path / "ledger", HttpTimeout("fixture"), grant=grant)
    access = LocalAccess(grant, 7897, 10, 11, 12, 9, 20)
    ApproveLocalAccess(access, scenario.budget, scenario.client.settings.api_key)
    request = replace(TASK, model=OpenAIModel.ASTRA, task="20270104.rerank_tomorrow.1450", max_attempts=1, use_protected=True)
    scenario.elapsed = (grant.expires_at - NOW).total_seconds() - 15
    assert scenario.run(request, deadline=scenario.elapsed + 10).error == "timeout"
    restarted = OpenAIBudget(scenario.budget.path, scenario.budget.clock)
    with pytest.raises(BudgetError, match="duplicate_task"):
        restarted.reserve(request, grant, attempt=1, input_limit=1000)
    prior = ReadLedger(restarted.path).periods[-1].authorization
    scenario.elapsed += 15
    renewed = replace(
        grant, starts_at=grant.expires_at, expires_at=grant.expires_at + timedelta(days=30),
        trading_days=(grant.expires_at.date(),),
    )
    RenewLocalAccess(
        replace(access, grant=renewed), restarted, scenario.client.settings.api_key,
        previous_authorization=prior, verified_balance_nusd=renewed.allowance_nusd,
    )
    with pytest.raises(BudgetError, match="rate_limit"):
        restarted.reserve(TASK, renewed, attempt=1, input_limit=1000)
    scenario.elapsed += 60
    assert restarted.reserve(TASK, renewed, attempt=1, input_limit=1000)


@pytest.mark.parametrize(("manual", "duplicate", "admitted"), [(False, False, 2), (True, False, 1), (False, True, 1)])
def test_independent_profile_and_cli_connections_share_reservations(tmp_path, manual, duplicate, admitted):
    grant = replace(GRANT, allowance_nusd=3_500_000_000, protected_nusd=500_000_000)
    ledger = tmp_path / "shared"
    OpenAIBudget(ledger, lambda: NOW).initialize(grant)

    def reserve(profile):
        budget = OpenAIBudget(ledger, lambda: NOW)
        request = replace(TASK, task="shared" if duplicate else profile, model=OpenAIModel.ASTRA,
                          manual_run="run" if manual else "")
        try:
            budget.reserve(request, grant, attempt=1, input_limit=130_000)
            return True
        except BudgetError as exc:
            assert str(exc) in {"duplicate_task", "manual_limit", "budget_exhausted"}
            return False

    with ThreadPoolExecutor(max_workers=5) as workers:
        assert sum(workers.map(reserve, ("v1", "v2", "v3", "v5", "cli"))) == admitted


def _reserve_once(path, start, results):
    budget = OpenAIBudget(path, lambda: NOW)
    assert start.wait(10)
    try:
        budget.reserve(TASK, GRANT, attempt=1, input_limit=1000)
    except BudgetError as exc:
        results.put(str(exc))
    else:
        results.put("admitted")


def test_processes_compete_for_one_task_without_overwriting_the_ledger(tmp_path):
    path = tmp_path / "metadata/openai.json"
    OpenAIBudget(path, lambda: NOW).initialize(GRANT)
    ctx = multiprocessing.get_context("spawn")
    start, results = ctx.Event(), ctx.Queue()
    workers = [ctx.Process(target=_reserve_once, args=(path, start, results)) for _ in range(2)]
    for worker in workers:
        worker.start()
    start.set()
    try:
        assert sorted(results.get(timeout=30) for _ in workers) == ["admitted", "duplicate_task"]
        for worker in workers:
            worker.join(20)
            assert worker.exitcode == 0
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(5)
        results.close()
        results.join_thread()
    assert len(ReadLedger(path).attempts) == 1


def test_failed_atomic_replace_keeps_prior_snapshot_and_never_sends(tmp_path, monkeypatch):
    path = tmp_path / "metadata/openai.json"
    scenario = _Scenario(path, _response())
    before = path.read_bytes()
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600

    def fail(*_args):
        raise OSError("interrupted")

    target = "_replace_windows" if os.name == "nt" else "os.replace"
    monkeypatch.setattr("trader.infra.atomic_files.json." + target, fail)
    assert scenario.run().error == "ledger_unavailable"
    scenario.transport.post.assert_not_called()
    assert path.read_bytes() == before
    assert sorted(item.name for item in path.parent.iterdir()) == [".openai.lock", "openai.json"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX private files")
def test_nonprivate_and_linked_ledgers_fail_without_changing_history(tmp_path):
    path = tmp_path / "metadata/openai.json"
    scenario = _Scenario(path, _response())
    before = path.read_bytes()
    path.chmod(0o644)
    assert scenario.run().error == "ledger_unavailable"
    path.chmod(0o600)
    copy = path.with_name("private.json")
    path.rename(copy)
    path.symlink_to(copy)
    assert scenario.run().error == "ledger_unavailable"
    path.unlink()
    os.link(copy, path)
    assert scenario.run().error == "ledger_unavailable"
    assert copy.read_bytes() == before
    scenario.transport.post.assert_not_called()


def test_corrupted_receipt_prevents_reuse_and_cannot_be_reinitialized(tmp_path):
    path = tmp_path / "metadata/openai.json"
    scenario = _Scenario(path, HttpTimeout("fixture"))
    assert scenario.run().error == "timeout"
    before = path.read_bytes()
    for corrupted in (before.replace(b'"cost":null', b'"cost":0'), before.replace(b'"cost":', b'"cost":0,"cost":')):
        path.write_bytes(corrupted)
        with pytest.raises(BudgetError, match="ledger_unavailable"):
            scenario.budget.initialize(GRANT)
        assert scenario.run(replace(TASK, task="another")).error == "ledger_unavailable"
        assert path.read_bytes() == corrupted
    assert scenario.transport.post.call_count == 1
