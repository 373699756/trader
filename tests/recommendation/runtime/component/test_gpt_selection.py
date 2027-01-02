"""Market cut, budget and dual-target selection using a controlled Responses transport."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from tests.helpers.recommendation.config_documents import RUNTIME_CONFIG
from tests.helpers.recommendation.gpt_selection import SCAN, SelectionProbe
from tests.helpers.recommendation.gpt_selection import SelectionBatch as _batch
from tests.helpers.recommendation.gpt_selection import SelectionFeatures as _features
from trader.infra.http_contracts import HttpResponse
from trader.infra.openai.budget import OpenAIBudget
from trader.infra.openai.client import OpenAIClient
from trader.infra.openai.contracts import OpenAIGrant, OpenAIModel
from trader.infra.openai.responses import BuildResponsesPayload
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.models import GptSettings
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.pipeline.data_source.source_router import (
    InputRefreshDependencies,
    MarketInputCoordinator,
)
from trader.recommendation.application.ports.runtime import PipelineTaskRequest
from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.application.runtime.gpt_schedule import GptSlot, GptTask
from trader.recommendation.application.runtime.market_selection import GptMarketCapture, GptMarketSelection
from trader.recommendation.application.runtime.selection_originals import SelectionOriginals, SelectionUnavailable
from trader.recommendation.domain.candidate.filters import HardFilterPolicy
from trader.recommendation.domain.evidence.hotspots import HotspotSnapshot, HotspotStock, HotspotTheme, HotspotView
from trader.recommendation.domain.market.eligibility import IssuerEligibilityReason
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.selection.current import AttachResearchQuotes
from trader.recommendation.domain.selection.financials import SelectionFinancials
from trader.recommendation.infra.market_data.gpt_selection import OpenAISelectionSource
from trader.recommendation.infra.persistence.selection_journal import SQLiteSelectionJournal
from trader.recommendation.infra.policy_settings import BuildGptDayPolicy

FINAL = SCAN.replace(minute=42)
CUTOFF = SCAN.replace(minute=50)
CLOSE = CUTOFF.replace(hour=15, minute=0)
SCREEN = GptSlot(GptTask.MARKET_SCAN, SCAN, FINAL)
TOMORROW = GptSlot(GptTask.FINAL_TOMORROW, FINAL, CUTOFF)
D25 = GptSlot(GptTask.FINAL_D25, FINAL, CUTOFF)
NO_NEWS = HotspotView("unavailable", None)
POLICY = HardFilterPolicy(frozenset(), {"financial_fraud_history": 0.0})
GRANT = OpenAIGrant(
    organization="fixture", project="fixture", starts_at=SCAN - timedelta(hours=1),
    expires_at=SCAN + timedelta(days=1), allowance_nusd=50_000_000_000, protected_nusd=1_000_000_000,
    request_limit=100, requests_per_minute=100, models=(OpenAIModel.SOL, OpenAIModel.ASTRA),
    price_verified=True, credit_only_verified=True,
)


def _pick(stock, **overrides):
    return {"code": stock["code"], "source": stock["quote_id"], "reason": "动量", "risk": "回撤", **overrides}


def _respond(data):
    stocks = data["stocks"]
    if "target" in data:
        return {"target": data["target"], "selected": [_pick(stocks[0], rank=1)]}
    return {"tomorrow": [_pick(stock) for stock in stocks[:2]], "d25": [_pick(stocks[-1])]}


@pytest.mark.parametrize("target", (None, Strategy.TOMORROW, Strategy.D25))
def test_synthetic_probe_uses_the_real_strict_contract_without_sending(target):
    request, parse = SelectionProbe("offline", target)
    assert request.task == "synthetic.offline." + (target.value if target else "scan")
    assert request.max_attempts == 1 and not request.use_protected and not request.max_search_calls
    payload = BuildResponsesPayload(request, correction=False, verified_search_input_limit=None)
    body = payload.body
    assert not body["store"] and "tools" not in body
    data = json.loads(body["input"])
    assert len(data["stocks"]) == (92 if target else 100)
    assert all(stock["source"] == "synthetic" and "模拟" in stock["name"] for stock in data["stocks"])
    assert len(data.get("nominations", [])) == (92 if target else 0)
    output = _respond(data)
    spec = body["text"]["format"]
    assert spec["type"] == "json_schema" and spec["strict"] is True
    schema = spec["schema"]
    assert not schema["additionalProperties"] and set(schema["required"]) == set(output)
    key = "selected" if target else "tomorrow"
    choices = schema["properties"][key]
    assert choices["maxItems"] == (6 if target else 2)
    assert not choices["items"]["additionalProperties"] and set(choices["items"]["required"]) == set(output[key][0])
    assert parse(output)
    output[key][0]["source"] = data["stocks"][-1]["quote_id"]
    with pytest.raises(ValueError, match="unverified_source"):
        parse(output)


class _Scenario:
    def __init__(self, tmp_path, *, grant=GRANT, respond=_respond, market_batch_size=100, top_k=6):
        tmp_path.mkdir(exist_ok=True)
        self.now = SCAN
        self.inputs = []
        self.transport = MagicMock()
        self.transport.__enter__.return_value = self.transport
        self.respond = respond
        self.transport.post.side_effect = self._send
        self.budget = OpenAIBudget(tmp_path / "metadata/openai.json", lambda: self.now)
        self.budget.initialize(replace(grant, credit_only_verified=True))
        client = OpenAIClient(
            GptSettings(True, 20, "", "fixture-only"), self.budget, lambda: self.transport, lambda: grant,
            lambda: False, lambda: 0.0, lambda _: None, lambda: 0.0,
        )
        self.capture = GptMarketCapture()
        self.selection = GptMarketSelection(
            self.capture, OpenAISelectionSource(client), lambda: self.now, lambda: 0.0,
            market_batch_size=market_batch_size, top_k=top_k,
        )

    def _send(self, _url, **kwargs):
        payload = kwargs["json"]
        data = json.loads(payload["input"])
        self.inputs.append(data)
        assert "tools" not in payload
        assert payload["model"] == (OpenAIModel.ASTRA if "target" in data else OpenAIModel.SOL).value
        result = self.respond(data)
        if isinstance(result, HttpResponse):
            return result
        body = {
            "model": payload["model"], "status": "completed",
            "usage": {"input_tokens": 3000, "output_tokens": 500,
                      "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0}},
            "output": [{"type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": json.dumps(result)}]}],
        }
        return HttpResponse(200, json.dumps(body).encode())

    def scan(self, batch):
        self.capture.capture(batch, SCAN, POLICY)
        return self.selection.scan(SCREEN, NO_NEWS)

    def update(self, count):
        self.now = FINAL
        self.capture.capture(_batch(_features(count, FINAL), FINAL), FINAL, POLICY)


def test_whole_market_batches_covered_once_and_final_targets_independent_without_news(tmp_path):
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(_batch(_features(4401)))
    assert scan.complete and scan.market.total == 4401 and scan.market.news_status == "unavailable"
    assert [len(batch.codes) for batch in scan.batches] == [100] * 44 + [1]
    assert len(set(scan.covered_codes)) == 4401
    assert all(len(batch.input_digest) == 64 and batch.reply.attempts == 1 for batch in scan.batches)
    assert all(data["news_status"] == "unavailable" and "news" not in data for data in scenario.inputs)
    assert scenario.selection.scan(SCREEN, NO_NEWS).error == "coverage_not_authorized"
    scenario.update(4401)
    tomorrow = scenario.selection.finalize(TOMORROW, scan, NO_NEWS)
    d25 = scenario.selection.finalize(D25, scan, NO_NEWS)
    assert tomorrow.strategy is Strategy.TOMORROW and tomorrow.stocks[0].code == "300000"
    assert d25.strategy is Strategy.D25 and d25.stocks[0].code == "300099"
    for request, target in zip(scenario.inputs[-2:], ("tomorrow", "d25"), strict=True):
        assert request["target"] == target and request["news_status"] == "unavailable"
        assert {pick["code"] for pick in request["nominations"]} == {stock["code"] for stock in request["stocks"]}
        assert all(stock["source_time"] == FINAL.isoformat() for stock in request["stocks"])
    assert scenario.selection.finalize(TOMORROW, scan, NO_NEWS).reply.error == "duplicate_task"
    assert len(scenario.inputs) == 47


def test_larger_final_than_timed_probe_does_not_send_or_truncate(tmp_path):
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(_batch(_features(4)))
    scenario.update(4)
    result = scenario.selection.finalize(TOMORROW, scan, NO_NEWS, max_candidates=1)
    assert result.reply.error == "coverage_not_authorized" and not result.stocks
    assert len(scenario.inputs) == 1


def test_configured_batches_and_final_limit_survive_recovery_and_bound_final_payload(tmp_path):
    scenario = _Scenario(tmp_path, market_batch_size=3, top_k=1)
    journal = SQLiteSelectionJournal(tmp_path / "selections.sqlite3")
    assert journal.claim(SCREEN)
    scan = scenario.scan(_batch(_features(7)))
    assert scan.complete and [len(batch.codes) for batch in scan.batches] == [3, 3, 1]
    assert [batch.task_id for batch in scan.batches] == [f"{SCREEN.task_id}.{index:03d}" for index in (1, 2, 3)]
    assert not replace(scan, market=replace(scan.market, market_batch_size=4)).complete
    journal.finish(SCREEN, scan)
    restored = SQLiteSelectionJournal(journal.path).read(SCAN.date()).scan
    assert restored == scan and restored.complete
    scenario.update(7)
    for changed in (replace(scenario.selection, market_batch_size=4), replace(scenario.selection, top_k=2)):
        assert changed.finalize(TOMORROW, restored, NO_NEWS).reply.error == "selection_limits_changed"
    assert len(scenario.inputs) == 3
    scenario.respond = lambda data: {
        "target": data["target"],
        "selected": [_pick(stock, rank=i) for i, stock in enumerate(data["stocks"][:2], start=1)],
    }
    final = scenario.selection.finalize(TOMORROW, restored, NO_NEWS)
    assert final.reply.error == "invalid_selection_size" and not final.stocks
    body = scenario.transport.post.call_args.kwargs["json"]
    assert "最多1席" in body["instructions"] and scenario.inputs[-1]["top_k"] == 1
    schema = body["text"]["format"]["schema"]["properties"]["selected"]
    assert schema["maxItems"] == schema["items"]["properties"]["rank"]["maximum"] == 1
    scenario.respond = _respond
    assert len(scenario.selection.finalize(D25, restored, NO_NEWS).stocks) == 1


def test_take_cut_before_any_local_plan_even_if_eight_lists_are_empty_or_reordered(tmp_path):
    outputs = []
    local_heads = tuple(("600001", "600002") for _ in range(8))
    for index, heads in enumerate((local_heads, tuple(row[::-1] for row in local_heads), ((),) * 8)):
        scenario = _Scenario(tmp_path / str(index))
        market = MagicMock()
        policy = MagicMock(hard_filter=POLICY)
        filtering = MagicMock()
        features = [replace(
            item, values={**item.values, "local_score": index, "probability": index / 2},
            history_days=index * 400,
        ) for item in _features(3)]
        batch = _batch(features if index == 0 else features[::-1])
        market.fetch_market_feature_batch.return_value = batch

        def downstream(*_args, capture=scenario.capture, expected=batch, **_kwargs):
            assert capture.read().batch is expected
            raise RuntimeError("local_plan_stopped")

        filtering.plan_observed.side_effect = downstream
        coordinator = MarketInputCoordinator(market, dependencies=InputRefreshDependencies(
            MagicMock(), policy, lambda: SCAN, candidate_filtering=filtering, gpt_market=scenario.capture,
        ))
        with pytest.raises(RuntimeError, match="local_plan_stopped"):
            coordinator._refresh_full_market(PipelineTaskRequest(
                PipelineTask.FULL_MARKET, SCAN, selected_codes=tuple(code for row in heads for code in row),
            ), None)
        scan = scenario.selection.scan(SCREEN, NO_NEWS)
        assert scan.complete and scan.batches[0].reply.choices[0].code == "600000"
        assert all("600000" not in row for row in heads)
        outputs.append((scan.market.digest, scan.batches[0].input_digest, scenario.inputs[0]))
    assert outputs[0] == outputs[1] == outputs[2]
    assert not {"local_score", "probability", "rank", "history_days", "selected"} & outputs[0][2]["stocks"][0].keys()


def test_public_gates_keep_unknown_st_and_explain_confirmed_exclusions(tmp_path):
    features = _features(8)
    features[1] = replace(features[1], quote=replace(features[1].quote, name="*ST测试"))
    features[3] = replace(features[3], quote=replace(features[3].quote, is_suspended=True))
    features[4] = replace(features[4], quote=replace(features[4].quote, has_major_regulatory_risk=True))
    features[5] = replace(features[5], values={"amount_median_20d": 1.0})
    features[6] = replace(features[6], values={**features[6].values, "financial_fraud_history": 1.0})
    features[7] = replace(features[7], quote=replace(features[7].quote, is_blacklisted=True))
    batch = replace(_batch(features), issuer_exclusions=(("600002", IssuerEligibilityReason.HISTORICAL_ST),))
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(batch)
    assert scan.complete and scan.covered_codes == ("600000",) and scan.market.total == 8
    assert scenario.inputs[0]["stocks"][0]["unverified_st"] is True
    assert dict(scan.market.excluded) == {
        "600001": "st_or_delisting", "600002": "historical_st", "600003": "suspended",
        "600004": "major_regulatory_risk", "600005": "insufficient_liquidity",
        "600006": "financial_fraud_history", "600007": "blacklisted",
    }


@pytest.mark.parametrize("gap", ["missing_quote", "duplicate_quote", "outside_population", "invalid_or_duplicate_issuer"])
def test_incomplete_observation_never_shrinks_the_denominator(tmp_path, gap):
    scenario = _Scenario(tmp_path)
    batch = _batch(_features(3))
    first, second, third = batch.raw_quotes
    if gap == "invalid_or_duplicate_issuer":
        eligibility = batch.issuer_eligibility
        reference = eligibility.population.reference
        population = replace(eligibility.population, reference=replace(reference, records=(
            reference.records[0], reference.records[0], reference.records[2],
        )))
        batch = replace(batch, issuer_eligibility=replace(eligibility, population=population))
    else:
        quotes = {
            "missing_quote": (first, third),
            "duplicate_quote": (first, second, third, first),
            "outside_population": (first, second, third, replace(first, code="600888")),
        }
        batch = replace(batch, raw_quotes=quotes[gap])
    scan = scenario.scan(batch)
    assert not scan.complete and scan.market.total == 3 and gap in {reason for _, reason in scan.market.gaps}
    assert not scenario.inputs


@pytest.mark.parametrize(("reason", "respond"), [
    ("duplicate_selection", lambda stocks: [_pick(stocks[0])] * 2),
    ("outside_selection_input", lambda stocks: [_pick(stocks[0], code="600100")]),
    ("nomination_limit", lambda stocks: [_pick(stock) for stock in stocks[:3]]),
    ("unverified_source", lambda stocks: [_pick(stocks[0], source=stocks[1]["quote_id"])]),
])
def test_failed_batch_never_counts_toward_coverage(tmp_path, reason, respond):
    def answer(data):
        if len(data["stocks"]) == 1:
            return _respond(data)
        return {"tomorrow": respond(data["stocks"]), "d25": []}

    scenario = _Scenario(tmp_path, respond=answer)
    scan = scenario.scan(_batch(_features(101)))
    assert not scan.complete and scan.batches[0].reply.error == reason and scan.covered_codes == ("600100",)
    scenario.now = FINAL
    assert scenario.selection.finalize(TOMORROW, scan, NO_NEWS).reply.error == "scan_incomplete"
    assert len(scenario.inputs) == 2


@pytest.mark.parametrize(("response", "reason", "attempts"), [
    (HttpResponse(400, b"{}"), "request_rejected", 1),
    (HttpResponse(401, b"{}"), "authentication", 1),
    (HttpResponse(429, b"{}"), "quota", 1),
    (HttpResponse(429, b'{"error":{"code":"rate_limit_exceeded"}}'), "temporary_limit", 1),
])
def test_request_rejections_stop_future_batches_and_both_finals(tmp_path, response, reason, attempts):
    def answer(data):
        return _respond(data) if data["stocks"][0]["code"] == "600000" else response

    scenario = _Scenario(tmp_path, respond=answer, market_batch_size=2)
    scan = scenario.scan(_batch(_features(7)))
    assert scan.error == "scan_incomplete" and not scan.complete
    assert scan.covered_codes == ("600000", "600001")
    assert [batch.reply.error for batch in scan.batches] == ["", reason, "scan_stopped", "scan_stopped"]
    assert [batch.reply.attempts for batch in scan.batches] == [1, attempts, 0, 0]
    assert tuple(code for batch in scan.batches for code in batch.codes) == scan.market.eligible
    scenario.now = FINAL
    for slot in (TOMORROW, D25):
        assert scenario.selection.finalize(slot, scan, NO_NEWS).reply.error == "scan_incomplete"
    assert len(scenario.inputs) == 1 + attempts


@pytest.mark.parametrize(("reason", "respond"), [
    ("wrong_target", lambda stocks: {"target": "d25", "selected": [_pick(stocks[0], rank=1)]}),
    ("invalid_rank", lambda stocks: {"selected": [_pick(stocks[0], rank=2)]}),
    ("board_limit", lambda stocks: {"selected": [_pick(stock, rank=i + 1) for i, stock in enumerate(stocks[:5])]}),
    ("outside_selection_input", lambda stocks: {"selected": [_pick(stocks[0], rank=1, code="600098")]}),
    ("unverified_source", lambda stocks: {"selected": [_pick(stocks[0], rank=1, source="https://example.org")]}),
])
def test_invalid_final_is_not_repaired_or_substituted(tmp_path, reason, respond):
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(_batch(_features(201)))
    scenario.update(201)
    scenario.respond = lambda data: {"target": data["target"], **respond(data["stocks"])}
    final = scenario.selection.finalize(TOMORROW, scan, NO_NEWS)
    assert final.reply.error == reason and final.stocks == () and len(scenario.inputs) == 4


def test_only_verified_news_matches_can_extend_target_nominations(tmp_path):
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(_batch(_features(4)))
    scenario.update(4)
    url = "https://www.sse.com.cn/fixture"
    theme = HotspotTheme("公告", url, (
        HotspotStock("600002", "测试股份", url), HotspotStock("600003", "错误名称", url),
    ))
    view = HotspotView("current", HotspotSnapshot(FINAL, (theme,), "公告", "波动"))
    scenario.respond = lambda data: {
        "target": data["target"], "selected": [_pick(data["stocks"][-1], rank=1, source=url)],
    }
    final = scenario.selection.finalize(TOMORROW, scan, view)
    assert not final.reply.error and final.stocks[0].code == "600002"
    assert {item["code"] for item in scenario.inputs[-1]["stocks"]} == {"600000", "600001", "600002"}


def test_reports_trends_and_amount_are_point_in_time_and_do_not_reorder_the_scan(tmp_path):
    scenario = _Scenario(tmp_path)
    reports = MagicMock()
    report = SelectionFinancials(
        "600000", SCAN.date() - timedelta(days=30), SCAN, "supplemented", ("basic_eps",),
        0.08, 13.5, 12.9, 7.1, -2.3, 4.6, 50e6, 30e6,
    )
    reports.financials.return_value = (report, replace(report, code="600001", available_at=FINAL))
    scenario.selection = replace(scenario.selection, financials=reports)
    features = _features(3)
    features[0] = replace(features[0], values={**features[0].values, "return_5d": 3.4, "industry_strength": 44.0})
    scan = scenario.scan(_batch(features))
    reports.financials.assert_called_once_with(scan.covered_codes, SCAN)
    first = scenario.inputs[0]
    stock, future, absent = first["stocks"]
    assert "report" not in future and "report" not in absent
    financials = dict(zip(first["report_fields"], stock["report"], strict=True))
    assert financials["basic_eps"] == 0.08 and financials["supplemented"] == ["basic_eps"]
    assert financials["core_net_profit_million"] == 30
    metrics = dict(zip(first["metric_fields"], stock["metrics"], strict=True))
    assert metrics["amount_median_20d_million"] == 90 and metrics["return_5d"] == 3.4
    assert metrics["return_20d"] is None and metrics["industry_strength"] == 44
    scenario.update(3)
    final = scenario.selection.finalize(TOMORROW, scan, NO_NEWS)
    reports.financials.assert_called_with(("600000", "600001"), FINAL)
    assert not final.reply.error and final.stocks[0].financials == report
    journal = SQLiteSelectionJournal(tmp_path / "selections.sqlite3")
    assert journal.claim(TOMORROW)
    journal.finish(TOMORROW, final)
    assert journal.read(SCAN.date()).final(Strategy.TOMORROW) == final


def test_final_uses_current_eligibility_and_separates_late_reply_from_charge(tmp_path):
    scenario = _Scenario(tmp_path)
    scan = scenario.scan(_batch(_features(3)))
    scenario.now = FINAL
    features = _features(3, FINAL)
    features[0] = replace(features[0], quote=replace(features[0].quote, is_suspended=True))
    scenario.capture.capture(_batch(features, FINAL), FINAL, POLICY)

    def late(data):
        assert [stock["code"] for stock in data["stocks"]] == ["600001"]
        assert [item["code"] for item in data["nominations"]] == ["600001"]
        scenario.now = CUTOFF
        return _respond(data)

    scenario.respond = late
    proposal = scenario.selection.finalize(TOMORROW, scan, NO_NEWS)
    assert proposal.reply.error == "late_selection" and proposal.reply.attempts == 1 and not proposal.stocks
    assert scenario.selection.finalize(D25, scan, NO_NEWS).reply.error == "outside_final_window"
    assert len(scenario.inputs) == 2


def test_preflight_sums_both_request_costs_above_the_protected_reserve(tmp_path):
    grant = replace(GRANT, allowance_nusd=GRANT.protected_nusd + 150_000_000)
    single = _Scenario(tmp_path / "single", grant=grant)
    assert single.scan(_batch(_features(100))).complete
    double = _Scenario(tmp_path / "double", grant=grant)
    assert double.scan(_batch(_features(200))).error == "coverage_not_authorized"
    assert not double.inputs


@pytest.mark.parametrize("grant", [
    replace(GRANT, request_limit=1),
    replace(GRANT, requests_per_minute=1),
    replace(GRANT, protected_nusd=GRANT.allowance_nusd - 1),
    replace(GRANT, credit_only_verified=False),
])
def test_preflight_requires_capacity_for_the_whole_scan_before_billing(tmp_path, grant):
    scenario = _Scenario(tmp_path, grant=grant)
    outcome = scenario.scan(_batch(_features(101)))
    assert outcome.error == "coverage_not_authorized" and not scenario.inputs and not outcome.batches


def _originals(scenario, path):
    return SelectionOriginals(
        BuildGptDayPolicy(LoadRuntimeSettings(RUNTIME_CONFIG, offline=True).gpt_schedule),
        SQLiteSelectionJournal(path), scenario.selection, lambda: scenario.now, lambda _: True, lambda: True, True,
    )


def _prepare_originals(tmp_path, *, both=True, respond=_respond):
    scenario = _Scenario(tmp_path, respond=respond)
    journal = SQLiteSelectionJournal(tmp_path / "selections.sqlite3")
    assert journal.claim(SCREEN)
    scan = scenario.scan(_batch(_features(5)))
    journal.finish(SCREEN, scan)
    restored = SQLiteSelectionJournal(journal.path).read(SCAN.date())
    assert restored.scan == scan and restored.attempted == {SCREEN.task_id}
    assert not journal.claim(SCREEN)
    scenario.update(5)
    for slot in (TOMORROW, D25) if both else (TOMORROW,):
        assert journal.claim(slot)
        final = scenario.selection.finalize(slot, restored.scan, NO_NEWS)
        assert not final.reply.error
        journal.finish(slot, final)
        with pytest.raises(SelectionUnavailable, match="not_pending"):
            journal.finish(slot, final)
    at = CUTOFF - timedelta(seconds=1)
    latest = _features(5, at)
    latest[0] = replace(latest[0], quote=replace(latest[0].quote, price=12.1))
    scenario.capture.capture(_batch(latest, at), at, POLICY)
    scenario.now = CUTOFF
    return scenario, _originals(scenario, journal.path)


def test_originals_commit_once_recover_independently_and_do_not_include_later_quotes(tmp_path):
    scenario, originals = _prepare_originals(tmp_path)
    assert not originals.read().originals
    first = originals.publish(Strategy.TOMORROW)
    assert len(first.originals) == 1 and dict(first.errors) == {Strategy.D25: "no_original"}
    original = first.originals[0]
    assert original.published_at == CUTOFF and len(original.digest) == 64
    assert original.scan_model == OpenAIModel.SOL.value and original.final_model == OpenAIModel.ASTRA.value
    assert original.total == original.eligible == original.covered == 5 and original.batch_count == 1
    assert original.seats[0].price == 12.1 and original.seats[0].code == "600000"
    assert original.seats[0].unverified_st is True
    assert original.seats[0].received_time == CUTOFF - timedelta(seconds=1)
    assert originals.journal.save(original) is False
    changed = replace(original, seats=(replace(original.seats[0], reason="替代"),))
    with pytest.raises(SelectionUnavailable, match="evidence_mismatch"):
        originals.journal.save(changed)
    with pytest.raises(SelectionUnavailable, match="evidence_mismatch"):
        originals.journal.save(replace(original, seats=(replace(original.seats[0], unverified_st=False),)))
    assert originals.publish(Strategy.TOMORROW) == first
    second = originals.publish(Strategy.D25)
    assert len(second.originals) == 2 and not second.errors and second.originals[0] == original
    assert second.originals[1].seats[0].unverified_st is False
    scenario.now = CUTOFF + timedelta(minutes=5)
    scenario.capture.capture(_batch(_features(5, scenario.now), scenario.now), scenario.now, POLICY)
    recovered = _originals(scenario, originals.journal.path)
    assert not recovered.read().originals and recovered.restore() == second
    assert recovered.publish(Strategy.TOMORROW) == second and len(scenario.inputs) == 3
    scenario.now += timedelta(days=1)
    assert not recovered.read().originals


def test_publishing_other_board_preserves_the_first_boards_evidence_failure(tmp_path):
    scenario, originals = _prepare_originals(tmp_path)
    policy = replace(POLICY, blacklist_codes=frozenset({"600000"}))
    scenario.capture.capture(_batch(_features(5, CUTOFF), CUTOFF), CUTOFF, policy)
    first = originals.publish(Strategy.TOMORROW)
    assert dict(first.errors)[Strategy.TOMORROW] == "evidence_unavailable"
    second = originals.publish(Strategy.D25)
    assert tuple(item.strategy for item in second.originals) == (Strategy.D25,)
    assert dict(second.errors) == {Strategy.TOMORROW: "evidence_unavailable"}
    assert originals.restore() == second
    scenario.now += timedelta(days=1)
    assert dict(originals.read().errors)[Strategy.TOMORROW] == "no_original"


def test_pending_and_late_slots_cannot_publish_and_preview_can_only_restore(tmp_path):
    scenario, originals = _prepare_originals(tmp_path, both=False)
    journal = originals.journal
    assert journal.claim(D25) and not SQLiteSelectionJournal(journal.path).claim(D25)
    assert not replace(originals, is_primary=lambda: False).publish(Strategy.TOMORROW).originals
    assert not replace(originals, enabled=False).publish(Strategy.TOMORROW).originals
    assert not replace(originals, is_trading_day=lambda _: False).publish(Strategy.TOMORROW).originals
    scenario.now = CUTOFF - timedelta(seconds=1)
    assert not originals.publish(Strategy.TOMORROW).originals
    scenario.now = CUTOFF
    assert not originals.publish(Strategy.D25).originals
    scenario.now += timedelta(minutes=1)
    assert not originals.publish(Strategy.TOMORROW).originals
    assert not journal.read(SCAN.date()).originals and len(scenario.inputs) == 2


def test_competing_writers_only_expose_committed_original_and_recovery_checks_digest(tmp_path):
    scenario, originals = _prepare_originals(tmp_path)
    other = _originals(scenario, originals.journal.path)
    with ThreadPoolExecutor(max_workers=2) as pool:
        views = tuple(pool.map(lambda runner: runner.publish(Strategy.TOMORROW), (originals, other)))
    assert views[0] == views[1] and len(views[0].originals) == 1
    committed = originals.publish(Strategy.D25)
    with SQLiteSession(originals.journal.path) as db, SQLiteTransaction(db, immediate=True):
        assert db.run("SELECT COUNT(*) FROM selection_originals").require_one()[0] == 2
        db.run("UPDATE selection_originals SET digest='changed' WHERE strategy='tomorrow'")
    assert originals.read() == committed
    restored = _originals(scenario, originals.journal.path).restore()
    assert restored.originals == (committed.originals[1],)
    assert dict(restored.errors) == {Strategy.TOMORROW: "journal_unavailable"}


def test_storage_failure_cannot_expose_a_provisional_original(tmp_path, monkeypatch):
    scenario, originals = _prepare_originals(tmp_path, both=False)

    def failed(_journal, _original):
        assert not originals.read().originals
        raise SelectionUnavailable("write_failed")

    monkeypatch.setattr(SQLiteSelectionJournal, "save", failed)
    view = originals.publish(Strategy.TOMORROW)
    assert not view.originals and dict(view.errors)[Strategy.TOMORROW] == "journal_unavailable"
    assert not originals.journal.read(SCAN.date()).originals and len(scenario.inputs) == 2


def _at_limit(feature):
    return replace(feature, quote=replace(feature.quote, price=12.82, high=12.82, pct_change=10.04))


def test_upper_limits_are_excluded_at_scan_and_again_before_the_final(tmp_path):
    scenario = _Scenario(tmp_path)
    features = _features(4)
    features[3] = _at_limit(features[3])
    scan = scenario.scan(_batch(features))
    assert scan.market.excluded == (("600003", "upper_price_limit"),)
    assert scan.covered_codes == ("600000", "600001", "600002")
    scenario.now = FINAL
    features = _features(4, FINAL)
    features[0] = _at_limit(features[0])
    scenario.capture.capture(_batch(features, FINAL), FINAL, POLICY)
    final = scenario.selection.finalize(TOMORROW, scan, NO_NEWS)
    assert not final.reply.error and [item["code"] for item in scenario.inputs[-1]["stocks"]] == ["600001"]


def test_upper_limit_at_lock_preserves_rank_gap_and_later_limit_only_suspends(tmp_path):
    def two(data):
        if data.get("target") != "tomorrow":
            return _respond(data)
        return {"target": "tomorrow", "selected": [_pick(item, rank=i) for i, item in enumerate(data["stocks"], 1)]}

    scenario, originals = _prepare_originals(tmp_path, respond=two)
    features = _features(5, CUTOFF)
    features[0] = _at_limit(features[0])
    scenario.capture.capture(_batch(features, CUTOFF), CUTOFF, POLICY)
    for second in (1, 2):
        scenario.now = CUTOFF + timedelta(seconds=second)
        latest = _features(5, scenario.now)
        latest[1] = _at_limit(latest[1])
        scenario.capture.capture(_batch(latest, scenario.now), scenario.now, POLICY)
    view = originals.publish(Strategy.TOMORROW)
    locked = view.originals[0]
    assert [(seat.rank, seat.code) for seat in locked.seats] == [(2, "600001")]
    assert [(seat.rank, seat.code) for seat in locked.excluded_at_limit] == [(1, "600000")]
    with pytest.raises(SelectionUnavailable, match="evidence_mismatch"):
        originals.journal.save(replace(locked, excluded_at_limit=()))
    current = AttachResearchQuotes(
        view, scenario.capture.read().batch.raw_quotes, now=scenario.now, observed_at=scenario.now,
        unverified_st=frozenset(), max_age_seconds=30, fallback=False,
    )
    assert len(current.quotes) == 1 and current.quotes[0].at_upper_limit
    assert originals.restore() == view and len(scenario.inputs) == 3
    scenario.now = CLOSE + timedelta(seconds=3)
    scenario.capture.capture(_batch(_features(5, scenario.now), scenario.now), scenario.now, POLICY)
    closed = originals.close(Strategy.TOMORROW)
    assert [(item.rank, item.code) for item in closed.closes[0].seats] == [(2, "600001")]


def test_close_requires_same_day_confirmed_prices_and_binds_the_original_once_per_strategy(tmp_path):
    scenario, originals = _prepare_originals(tmp_path)
    originals.publish(Strategy.TOMORROW)
    locked = originals.publish(Strategy.D25)
    assert not originals.close(Strategy.TOMORROW).closes
    for second in (-1, 0, 1):
        at = CLOSE + timedelta(seconds=second)
        scenario.now = max(CLOSE, at)
        scenario.capture.capture(_batch(_features(5, at), at), at, POLICY)
        assert not originals.close(Strategy.TOMORROW).closes
    scenario.now = CLOSE + timedelta(seconds=33)
    assert not originals.close(Strategy.TOMORROW).closes
    at = scenario.now
    features = _features(5, at)
    features[0] = _at_limit(features[0])
    batch = _batch(features, at)
    scenario.capture.capture(replace(batch, raw_quotes=batch.raw_quotes[:-1]), at, POLICY)
    assert not replace(originals, is_primary=lambda: False).close(Strategy.TOMORROW).closes
    partial = originals.close(Strategy.TOMORROW)
    assert partial.originals == locked.originals
    close = partial.closes[0]
    assert close.original_digest == locked.originals[0].digest and close.observed_at == close.frozen_at == at
    assert close.seats[0].price == 12.82 and close.seats[0].at_upper_limit
    assert originals.close(Strategy.D25) == partial
    assert not originals.journal.save_close(close)
    for invalid in (replace(close, original_digest="a" * 64), replace(close, seats=()),
                    replace(close, seats=(replace(close.seats[0], code="600004"),))):
        with pytest.raises(SelectionUnavailable, match="close_mismatch"):
            originals.journal.save_close(invalid)
    scenario.now += timedelta(seconds=2)
    scenario.capture.capture(_batch(_features(5, scenario.now), scenario.now), scenario.now, POLICY)
    both = originals.close(Strategy.D25)
    assert both.closes[0] == close and both.closes[1].seats[0].code == "600004"
    assert _originals(scenario, originals.journal.path).restore() == both and len(scenario.inputs) == 3
    with SQLiteSession(originals.journal.path) as db, SQLiteTransaction(db, immediate=True):
        db.run("UPDATE selection_closes SET digest='changed' WHERE strategy='tomorrow'")
    recovered = _originals(scenario, originals.journal.path).close(Strategy.TOMORROW)
    assert recovered.invalid_closes == {Strategy.TOMORROW} and recovered.closes == (both.closes[1],)
    assert recovered.originals == locked.originals
    visible = _originals(scenario, originals.journal.path).restore()
    assert visible.after_close and [item.strategy for item in visible.originals] == [Strategy.D25]
    assert visible.invalid_closes == {Strategy.TOMORROW}
    scenario.now += timedelta(days=1)
    assert not originals.close(Strategy.TOMORROW).closes
