from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from threading import RLock

import pytest

from tests.helpers.recommendation.runtime.long_runtime import BuildLongRuntime, LongQuotes
from tests.helpers.recommendation.runtime.official_static_population import (
    BuildReferenceReader,
    BuildStaticPopulationFixture,
)
from tests.helpers.shared.reference_fixtures import PreparedFixture
from tests.helpers.shared.web_contract import (
    NOW,
    PIPELINE_STAGE_KEYS,
    BuildWebApp,
    BuildWebFreeze,
    WebContractClock,
    WebFreezeRecords,
)
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices, WebApiConfig
from trader.infra.shutdown import ShutdownDeadline
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import BuildFreezeCommitted
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeQuerySources,
    OutcomeTierSummary,
    UnifiedFreezeQueries,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedFreezeIndex,
    UnifiedProfilePair,
)
from trader.recommendation.application.ports.long import LongRefreshRequest
from trader.recommendation.domain.evidence.document_reference import CompanyDocumentReference
from trader.recommendation.domain.market.models import ModelIndustryReference
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import (
    CommittedFreezeRecord,
    FreezeOverlay,
    SelectionDiagnostics,
)
from trader.recommendation.domain.publication.model_overview import BuildModelOverview
from trader.recommendation.domain.publication.models import RecommendationAction, ScoredHeadGap, Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    D25_MODEL_IDS,
    TOMORROW_PROBABILITY_SCORE_SCALE,
    WEIGHTED_EVIDENCE_SCORE_SCALE,
)
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.historical_freeze_codec import HistoricalRecordFromBytes
from trader.training.domain.model_publication import HeadTrainingStatus, ModelPublicationIdentity, TrainingAttempt
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.history.history_training_projection import ProjectHeadTrainingStatus
from trader.web import CreateApp


def test_status_read_failure_keeps_published_heads_and_recovers():
    _, queries, stream = BuildWebApp()
    fail_once = True

    def status_provider():
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise RuntimeError("private status failure")
        return {"status": "running", "runtime_version": "runtime:test"}

    client = CreateApp(services=UnifiedWebServices(queries, stream, status_provider)).test_client()
    failed = client.get("/api/status").get_json()
    assert failed["status"] == "degraded" and failed["runtime_version"] is None
    assert failed["degraded_reasons"] == ["runtime_status_unavailable"]
    recovered = client.get("/api/status").get_json()
    assert recovered["status"] == "running" and recovered["runtime_version"] == "runtime:test"
    assert failed["strategies"] == recovered["strategies"]
    assert failed["strategies"]["tomorrow"]["status"] == "ready"


def test_status_exposes_actual_fetch_inflight_count_without_private_source_fields():
    _, queries, stream = BuildWebApp()
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {
        "market_data": {"sources": {"tencent_long": {
            "physical_fetch_inflight_count": 1, "planned_count": 12, "private_path": "must-not-leak",
        }}},
    }))
    response = app.test_client().get("/api/status")
    assert response.get_json()["market_data"]["sources"]["tencent_long"] == {
        "physical_fetch_inflight_count": 1, "planned_count": 12,
    }
    assert "must-not-leak" not in response.get_data(as_text=True)


def test_status_retains_the_finished_round_while_the_next_round_runs():
    from unittest.mock import Mock

    from tests.helpers.recommendation.runtime.scheduler import RoundCleanupRuntime
    from trader.recommendation.application.runtime.cadence import PipelineTask, ScheduledPipelineTask
    from trader.recommendation.application.runtime.schedule import MarketPhase
    from trader.recommendation.infra.status_projection import RuntimeStatus

    runtime = RoundCleanupRuntime()
    rounds = runtime._dependencies.rounds
    profile = runtime._dependencies.round_profile
    _, queries, stream = BuildWebApp()
    reviewer = Mock()
    reviewer.status.return_value = {}
    services = UnifiedWebServices(queries, stream, lambda: RuntimeStatus(runtime, reviewer, lambda: {}))
    client = CreateApp(services=services).test_client()
    assert client.get("/api/status").get_json()["scheduler"]["last_finished_recommendation_round"] is None
    task = ScheduledPipelineTask(PipelineTask.SCORE, NOW, MarketPhase.BEFORE_CLOSE)
    first = rounds.enter(profile, (task,))
    assert first is not None
    rounds.finish(profile, first.sequence)
    idle = client.get("/api/status").get_json()["scheduler"]
    finished = idle["last_finished_recommendation_round"]
    assert finished == idle["recommendation_round"]
    assert finished["finished"] and finished["outcome"] == "cancelled"
    following = rounds.enter(profile, (task,))
    assert following is not None
    scheduler = client.get("/api/status").get_json()["scheduler"]
    assert scheduler["recommendation_round"]["sequence"] == first.sequence + 1
    assert not scheduler["recommendation_round"]["finished"]
    assert scheduler["last_finished_recommendation_round"] == finished
    rounds.finish(profile, following.sequence)


def test_market_source_status_rejects_arbitrary_supplier_error_text() -> None:
    _, queries, stream = BuildWebApp()
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {
        "market_data": {"sources": {
            "tencent_market": {"last_error_code": "timeout", "last_error": "private-source-text"},
            "sina": {"last_error_code": "private-source-text"},
        }},
    }))
    response = app.test_client().get("/api/status")
    assert response.get_json()["market_data"]["sources"] == {
        "tencent_market": {"last_error_code": "timeout"},
        "sina": {},
    }
    assert "private-source-text" not in response.get_data(as_text=True)


@pytest.mark.parametrize("failure", ["intraday_batch_deadline", "private-source-text", None])
def test_status_exposes_only_bounded_round_and_company_evidence(failure):
    _, queries, stream = BuildWebApp()
    board = {"planned": 2, "covered": 1, "no_data": 0, "incomplete": 1, "sent": 2}
    coverage = {"financial": 0, "announcements": 3, "pledge": 2, "unlock": 1}
    market = {
        "research_component_coverage": {**coverage, "payload": "private-source-text"},
        "corporate_risk_evidence_covered_count": 0,
        "intraday_tail_requested_rows": 2,
        "intraday_tail_covered_rows": 1,
        "intraday_tail_last_error": "private-source-text",
        "intraday_tail_round": {
            "checked_at": NOW.isoformat(), "completed_at": NOW.isoformat(),
            "last_error_code": failure, "latest_source_time": "private-source-text",
            "boards": {
                "all": {**board, "stale": True, "failed": -1, "rows": "private-source-text"},
                "main": board, "private-source-text": board,
            },
        },
        "sources": {"company_evidence": {
            "success_count": 3, "error_count": 3, "planned_count": False, "last_error_code": "private-source-text",
        }},
    }
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {"market_data": market}))
    response = app.test_client().get("/api/status")
    assert "private-source-text" not in response.get_data(as_text=True)
    result = response.get_json()["market_data"]
    assert result["research_component_coverage"] == coverage
    assert result["corporate_risk_evidence_covered_count"] == 0
    assert result["sources"]["company_evidence"] == {
        "success_count": 3, "error_count": 3, "last_error_code": "company_snapshot_unavailable",
    }
    assert (result["intraday_tail_covered_rows"], result["intraday_tail_requested_rows"]) == (1, 2)
    batch = result["intraday_tail_round"]
    assert batch["checked_at"] == batch["completed_at"] == NOW.isoformat()
    assert batch["latest_source_time"] is None
    assert batch["boards"] == {"all": board, "main": board}
    if failure == "private-source-text":
        assert "last_error_code" not in batch
    else:
        assert batch["last_error_code"] == failure


def test_status_captures_both_strategy_views_before_projecting_either(monkeypatch):
    index = UnifiedFreezeIndex()
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock())
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    strategies = (Strategy.TOMORROW, Strategy.D25)
    gaps = tuple(ScoredHeadGap(strategy, NOW.date(), NOW, "scoring_failed") for strategy in strategies)
    project = queries._current_view

    def publish_after_first_projection(strategy, snapshot, now):
        view = project(strategy, snapshot, now)
        if strategy is Strategy.TOMORROW:
            pair = UnifiedProfilePair("v2", index, (), (), (), gaps)
            assert index.publish_scored_batch((pair,)).accepted
        return view

    with monkeypatch.context() as patch:
        patch.setattr(queries, "_current_view", publish_after_first_projection)
        during = client.get("/api/status").get_json()["strategies"]
    after = client.get("/api/status").get_json()["strategies"]
    batch = client.get("/api/freezes/current").get_json()["profiles"]["v2"]
    for strategy in strategies:
        assert during[strategy.value]["projection_version"] is None
        assert after[strategy.value]["projection_version"]
        assert after[strategy.value]["projection_version"] == batch[strategy.value]["projection_version"]


def test_current_and_sse_report_head_failures_without_replacing_the_previous_result():
    index = UnifiedFreezeIndex()
    stream = UnifiedFreezeEventStream()
    previous = BuildWebFreeze()
    assert index.publish(previous, expected_version=None).accepted
    services = UnifiedWebServices(
        UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock()),
        stream, lambda: {}, profile_id="v3",
    )
    client = CreateApp(services=services).test_client()
    route = "/api/freezes/tomorrow/current"
    before = client.get(route)
    gaps = tuple(
        ScoredHeadGap(strategy, previous.trade_date, NOW, "scoring_failed")
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    )
    result = index.publish_scored_batch((UnifiedProfilePair("v3", index, (), (), (), gaps),))
    assert result.accepted
    stream.publish_batch(1, result.events, result.head_gaps)

    changed = client.get(route, headers={"If-None-Match": before.headers["ETag"]})
    assert changed.status_code == 200
    retained = changed.get_json()
    assert retained["head_availability"] == {
        "strategy": "tomorrow", "trade_date": previous.trade_date.isoformat(),
        "failed_at": NOW.isoformat(), "reason": "scoring_failed", "status": "retained",
    }
    for field in ("freeze_version", "observed_at", "items", "input_versions"):
        assert retained[field] == before.get_json()[field]
    unavailable = client.get("/api/freezes/current").get_json()["profiles"]["v3"]["d25"]
    assert unavailable["head_availability"]["status"] == "unavailable"
    assert unavailable["freeze_version"] is None and unavailable["items"] == []
    summaries = client.get("/api/status").get_json()["strategies"]
    assert summaries["tomorrow"]["projection_version"] == retained["projection_version"]
    assert summaries["d25"]["projection_version"] == unavailable["projection_version"]
    assert unavailable["projection_version"]

    changed_gap = replace(gaps[1], reason="model_scoring_deadline")
    assert index.publish_scored_batch((UnifiedProfilePair("v3", index, (), (), (), (changed_gap,)),)).accepted
    changed_summary = client.get("/api/status").get_json()["strategies"]["d25"]
    assert changed_summary["projection_version"] != unavailable["projection_version"]
    assert changed_summary["projection_version"] == client.get("/api/freezes/d25/current").get_json()["projection_version"]

    response = client.get("/api/events?cursor=0", buffered=False)
    try:
        iterator = iter(response.response)
        next(iterator)
        batch = json.loads(next(iterator).decode().split("data: ", 1)[1])
        assert batch["published_strategies"] == {"v3": []}
        assert [gap["strategy"] for gap in batch["round_head_gaps"]["v3"]] == ["tomorrow", "d25"]
    finally:
        response.close()


def test_event_industry_matches_current_for_each_profile_even_when_replaying_an_earlier_publication():
    source = BuildWebFreeze()
    blank = replace(source, items=(replace(source.items[0], industry=""),))
    reference = ModelIndustryReference(
        "capco:D44电力、热力生产和供应业", "中国上市公司协会上市公司行业分类标准", NOW.date(), "cninfo", "industry:1"
    )

    class Classifications:
        def model_industries(self, codes):
            assert codes == ("600000",)
            return {"600000": reference}

    index, stream = UnifiedFreezeIndex(), UnifiedFreezeEventStream()
    assert index.publish(blank, expected_version=None).accepted
    lanes = {}
    for profile, classifications in (("v2", None), ("v3", Classifications())):
        queries = UnifiedFreezeQueries(
            index,
            UnifiedFreezeDraftIndex(),
            WebFreezeRecords(),
            WebContractClock(),
            FreezeQuerySources(industry_classifications=classifications),
        )
        lanes[profile] = UnifiedWebServices(queries, stream, lambda: {}, profile_id=profile)
    client = CreateApp(services=ProfiledWebServices(lanes, default_profile="v2")).test_client()
    current = client.get("/api/freezes/current").get_json()["profiles"]
    event = BuildFreezeCommitted(blank)
    stream.publish_batch(1, tuple((profile, (event,)) for profile in lanes))
    stream.publish_committed(event, profile="v3")
    assert index.publish(replace(source, sequence=2), expected_version=blank.version).accepted

    with client.get("/api/events?profile=v2&cursor=0", buffered=False) as response:
        events = iter(response.response)
        next(events)
        batch = json.loads(next(events).decode().split("data: ", 1)[1])["profiles"]
        single = json.loads(next(events).decode().split("data: ", 1)[1])
    assert single == batch["v3"]["tomorrow"]
    for profile, expected in (("v2", None), ("v3", reference.display_name)):
        patch = batch[profile]["tomorrow"]
        view = current[profile]["tomorrow"]
        assert patch["projection_version"] == patch["etag"] == view["projection_version"]
        assert patch["publication_id"] == view["freeze_version"] == blank.version
        for row in (patch["upserts"][0], patch["top_scores"][0], view["items"][0]):
            assert row["industry"] == ""
            assert row["classified_industry"] == expected
        assert patch["upserts"][0]["quote_status"] == view["items"][0]["quote"]["status"] == "freeze_anchor"


@pytest.mark.parametrize("batch", (False, True))
@pytest.mark.parametrize("seats", (0, 1))
def test_sse_replays_initial_overlay_without_borrowing_later_quotes(batch, seats):
    index, stream = UnifiedFreezeIndex(), UnifiedFreezeEventStream()
    source = BuildWebFreeze()
    freeze = replace(source, items=source.items[:seats])
    overlay = FreezeOverlay(
        freeze.strategy, freeze.trade_date, freeze.version, NOW, tuple(item.quote for item in freeze.items), sequence=1
    )
    if batch:
        pair = UnifiedProfilePair("v2", index, (freeze,), (overlay,), (None,))
        published = index.publish_scored_batch((pair,))
        assert published.accepted
        stream.publish_batch(1, published.events)
    else:
        result = index.publish_scored(freeze, overlay, expected_version=None)
        assert result.accepted
        stream.publish_committed(result.event, profile="v2")
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock())
    client = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {})).test_client()
    view = client.get("/api/freezes/current").get_json()["profiles"]["v2"]["tomorrow"]
    summary = client.get("/api/status").get_json()["strategies"]["tomorrow"]
    if seats:
        corrected = replace(overlay, sequence=2, quotes=(replace(overlay.quotes[0], price=10.50),))
        assert index.publish_overlay(corrected, expected_version=overlay.version).accepted
        latest = client.get("/api/freezes/tomorrow/current").get_json()
        assert latest["items"][0]["quote"]["price"] == 10.50
        assert latest["projection_version"] != view["projection_version"]
    with client.get("/api/events?cursor=0", buffered=False) as response:
        events = iter(response.response)
        next(events)
        event = json.loads(next(events).decode().split("data: ", 1)[1])
    patch = event["profiles"]["v2"]["tomorrow"] if batch else event
    assert patch["projection_version"] == view["projection_version"] == summary["projection_version"]
    assert patch["projection_version"] == f"{freeze.version}+{overlay.version}"
    assert patch["top_scores"] == patch["upserts"]
    assert len(patch["upserts"]) == len(view["items"]) == seats
    if seats:
        row, quote = patch["upserts"][0], view["items"][0]["quote"]
        assert row["price"] == quote["price"] == 10.25
        assert row["source_time"] == quote["source_time"]
        assert row["quote_status"] == quote["status"] == "live"


def test_current_and_events_keep_equal_tomorrow_thresholds_in_independent_profiles():
    lock = RLock()
    stream = UnifiedFreezeEventStream()
    lanes = {}
    events = {}
    source = BuildWebFreeze()
    for profile, threshold in (("v1", 500), ("v2", 500), ("v3", None), ("v5", 800)):
        index = UnifiedFreezeIndex(transaction_lock=lock)
        events[profile] = ()
        if threshold is not None:
            target = PredictionTarget(Strategy.TOMORROW, threshold)
            item = replace(
                source.items[0], model_diagnostics=None, tomorrow_probability=0.31415 if profile == "v1" else None,
            )
            current = replace(
                source,
                items=(item,),
                input_versions=(
                    ("prediction_target", target.identity),
                    ("scoring_profile", profile),
                    ("score_scale", WEIGHTED_EVIDENCE_SCORE_SCALE if profile == "v1" else TOMORROW_PROBABILITY_SCORE_SCALE),
                    ("score_model", "fixture_model"),
                    ("score_model_id", "fixture_model"),
                    ("score_contract_hash", "b" * 64),
                ),
            )
            assert index.publish(current, expected_version=None).accepted
            events[profile] = (BuildFreezeCommitted(current),)
            if profile == "v1":
                d25 = replace(
                    source, strategy=Strategy.D25,
                    items=(replace(source.items[0], model_diagnostics=None, d25_probability=0.0),),
                    input_versions=(
                        ("prediction_target", PredictionTarget(Strategy.D25, 100).identity),
                        ("score_scale", WEIGHTED_EVIDENCE_SCORE_SCALE),
                        ("score_model", f"{D25_MODEL_IDS[profile]}:{'a' * 64}"),
                        ("score_model_id", D25_MODEL_IDS[profile]),
                        ("score_contract_hash", "b" * 64),
                        ("execution_mode", "production"),
                        ("production_authority", "true"),
                    ),
                )
                assert index.publish(d25, expected_version=None).accepted
                events[profile] += (BuildFreezeCommitted(d25),)
        lanes[profile] = UnifiedWebServices(
            UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock()),
            stream, lambda: {}, profile_id=profile,
        )
    services = ProfiledWebServices(lanes, default_profile="v2")
    client = CreateApp(services=services).test_client()
    batch = client.get("/api/freezes/current").get_json()["profiles"]
    for profile, threshold in (("v1", 500), ("v2", 500), ("v5", 800)):
        response = client.get(f"/api/freezes/tomorrow/current?profile={profile}")
        assert response.get_json()["prediction_target"]["threshold_bps"] == threshold
        assert batch[profile]["tomorrow"]["prediction_target"]["threshold_bps"] == threshold
        assert batch[profile]["tomorrow"]["scoring_profile"] == profile
    assert batch["v1"]["tomorrow"]["freeze_version"] != batch["v2"]["tomorrow"]["freeze_version"]
    assert batch["v3"]["tomorrow"]["freeze_version"] is None
    scores = batch["v1"]["tomorrow"]["items"][0]["scores"]
    assert scores["final"] == scores["local"] == 84.0
    assert scores["target_probability"] == 0.31415
    assert "predicted_net_excess_pct" not in scores
    assert "target_probability" not in batch["v2"]["tomorrow"]["items"][0]["scores"]

    retired = {
        "predicted_net_excess_pct", "predicted_excess_return_pct", "estimated_cost_pct", "model_disagreement_pct",
        "model_signal_score",
    }
    d25_scores = batch["v1"]["d25"]["items"][0]["scores"]
    assert d25_scores["target_probability"] == 0.0 and d25_scores["final"] == d25_scores["local"]
    assert retired.isdisjoint(d25_scores)
    stream.publish_batch(1, tuple(events.items()))
    stream.publish_committed(events["v5"][0], profile="v5")
    response = client.get("/api/events?profile=v2&cursor=0", buffered=False)
    try:
        iterator = iter(response.response)
        next(iterator)
        event_batch = json.loads(next(iterator).decode().split("data: ", 1)[1])["profiles"]
        patch = event_batch["v1"]["tomorrow"]["upserts"][0]["scores"]
        assert patch["final_score"] == patch["local_score"] == scores["final"]
        assert patch["target_probability"] == scores["target_probability"]
        assert "predicted_net_excess_pct" not in patch
        d25_patch = event_batch["v1"]["d25"]["upserts"][0]["scores"]
        assert d25_patch["target_probability"] == 0.0 and d25_patch["final_score"] == d25_patch["local_score"]
        assert retired.isdisjoint(d25_patch)
        assert event_batch["v2"]["tomorrow"]["scoring_profile"] == "v2"
        assert event_batch["v2"]["tomorrow"]["prediction_target"]["threshold_bps"] == 500
        assert "tomorrow" not in event_batch["v3"]
        assert event_batch["v5"]["tomorrow"]["prediction_target"]["threshold_bps"] == 800
        event = json.loads(next(iterator).decode().split("data: ", 1)[1])
        assert event["scoring_profile"] == "v5"
        assert "scoring_profiles" not in event
    finally:
        response.close()


def test_date_directory_distinguishes_failure_empty_month_and_recovery(monkeypatch) -> None:
    app, queries, _ = BuildWebApp()
    client = app.test_client()
    url = "/api/freezes/tomorrow/dates?year=2026&month=8"
    def fail(*_args, **_kwargs):
        raise OSError("temporary")
    with monkeypatch.context() as fault:
        fault.setattr(queries._history, "list_dates", fail)
        response = client.get(url)
        assert response.status_code == 503
        assert response.get_json()["error"]["code"] == "history_dates_unavailable"
    assert client.get(url).get_json()["dates"] == ["2026-08-08"]
    empty = client.get("/api/freezes/tomorrow/dates?year=2026&month=7")
    assert empty.status_code == 200 and empty.get_json()["dates"] == []


def test_date_directory_rejects_empty_or_incomplete_month_before_query(monkeypatch) -> None:
    app, queries, _ = BuildWebApp()
    client = app.test_client()
    url = "/api/freezes/tomorrow/dates"
    with monkeypatch.context() as guard:
        guard.setattr(queries, "dates", lambda *args, **kwargs: pytest.fail("invalid month reached the directory"))
        for params in ("year=", "month=", "year=&month=", "year=2026&month=", "year=2026", "month=8",
                       "year=2026&month=8&month="):
            invalid = client.get(f"{url}?{params}")
            assert invalid.status_code == 400 and invalid.get_json()["error"]["code"] == "invalid_month"
    assert client.get(url).get_json()["dates"] == ["2026-08-08"]
    assert client.get(f"{url}?year=2026&month=7").get_json()["dates"] == []


def test_unified_freeze_routes_validate_strategy_date_and_etag() -> None:
    app, _, _ = BuildWebApp()
    client = app.test_client()

    current = client.get("/api/freezes/tomorrow/current")
    cached = client.get(
        "/api/freezes/tomorrow/current",
        headers={"If-None-Match": current.headers["ETag"]},
    )
    dates = client.get("/api/freezes/tomorrow/dates")
    month_dates = client.get("/api/freezes/tomorrow/dates?year=2026&month=8")
    invalid_month = client.get("/api/freezes/tomorrow/dates?year=2026&month=13")
    partial_month = client.get("/api/freezes/tomorrow/dates?year=2026")
    invalid_strategy = client.get("/api/freezes/weekly/current")
    invalid_date = client.get("/api/freezes/tomorrow/history?date=2026-8-8")

    assert current.status_code == 200
    assert "schema_version" not in current.get_json()
    assert current.get_json()["draft"] is None
    assert current.get_json()["strategy"] == "tomorrow"
    assert current.get_json()["publication_id"] == current.get_json()["freeze_version"]
    assert current.get_json()["items"][0]["name"] == "浦发银行"
    assert current.get_json()["items"][0]["board"] == "main"
    assert current.get_json()["items"][0]["industry"] == "银行"
    assert current.get_json()["items"][0]["selection_rank"] == 1
    assert current.get_json()["items"][0]["scores"]["predicted_net_excess_pct"] == 1.25
    assert [item["code"] for item in current.get_json()["top_scores"]] == ["600000"]
    assert current.get_json()["input_versions"]["score_scale"] == "weighted_evidence_quality_0_100"
    assert current.get_json()["input_versions"]["score_model"] == ("daily_reconstructible_ensemble:model-hash")
    assert current.get_json()["pipeline"]["current_stage"] == "action_publish"
    assert [stage["key"] for stage in current.get_json()["pipeline"]["stages"]] == list(PIPELINE_STAGE_KEYS)
    assert current.get_json()["items"][0]["quote"] == {
        "price": 10.25,
        "pct_change": 2.5,
        "amount": 1_000_000_000.0,
        "turnover_rate": 0.8,
        "market_cap": 300_000_000_000.0,
        "source": "fixture",
        "source_time": NOW.isoformat(),
        "status": "freeze_anchor",
    }
    assert cached.status_code == 304
    assert dates.get_json()["dates"] == ["2026-08-08"]
    assert month_dates.get_json()["dates"] == ["2026-08-08"]
    assert month_dates.headers["Cache-Control"] == "no-store"
    assert invalid_month.status_code == 400
    assert invalid_month.get_json()["error"]["code"] == "invalid_month"
    assert partial_month.status_code == 400
    assert invalid_strategy.status_code == 400
    assert invalid_strategy.get_json()["error"]["code"] == "invalid_strategy"
    assert invalid_date.status_code == 400
    assert invalid_date.get_json()["error"]["code"] == "invalid_date"


def test_only_unified_product_routes_are_registered() -> None:
    client = BuildWebApp()[0].test_client()

    assert client.get("/").status_code == 200
    assert client.get("/api/status").status_code == 200
    for removed in (
        "/api/recommendations/today",
        "/api/recommendation-dates?strategy=today",
        "/api/events/stream",
        "/v2/tomorrow",
        "/api/v2/status",
        "/api/v2/tomorrow/current",
    ):
        assert client.get(removed).status_code == 404


@pytest.mark.parametrize("change", (
    {"tier": "watch"},
    {"horizon": 5},
    {"sample_count": 3},
    {"complete_count": 2},
    {"positive_count": 0},
    {"average_net_excess_pct": 2.0},
    {"freeze_dates": (date(2026, 7, 15),)},
))
def test_history_etag_tracks_outcome_summary_fields_and_availability(change):
    freeze = BuildWebFreeze()
    record = CommittedFreezeRecord(freeze, freeze.observed_at, "scheduled")
    original_hash = record.payload_hash
    summary = OutcomeTierSummary("recommend", 1, 2, 1, 1, 1.0)

    class History(WebFreezeRecords):
        def load_history(self, strategy, trade_date):
            assert strategy is freeze.strategy and trade_date == freeze.trade_date
            return HistoricalRecordFromBytes(CommittedRecordBytes(record))

    class Summaries:
        values = (summary,)
        unavailable = False

        def summaries(self, strategy, *, limit=31):
            assert strategy is freeze.strategy
            if self.unavailable:
                raise OSError("controlled summary failure")
            return self.values

    summaries = Summaries()
    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(),
        UnifiedFreezeDraftIndex(),
        History(),
        WebContractClock(),
        sources=FreezeQuerySources(outcome_summaries=summaries),
    )
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    url = f"/api/freezes/tomorrow/history?date={freeze.trade_date.isoformat()}"
    first = client.get(url)
    original_etag = first.headers["ETag"]
    assert first.status_code == 200
    assert client.get(url, headers={"If-None-Match": original_etag}).status_code == 304

    summaries.values = (replace(summary, **change),)
    changed = client.get(url, headers={"If-None-Match": original_etag})
    assert changed.status_code == 200
    changed_etag = changed.headers["ETag"]
    assert changed_etag != original_etag
    expected = {"freeze_dates": ["2026-07-15"]} if "freeze_dates" in change else change
    assert changed.get_json()["outcome_summaries"][0].items() >= expected.items()
    assert client.get(url, headers={"If-None-Match": changed_etag}).status_code == 304

    summaries.unavailable = True
    single_day = client.get(url + "&include_summary=0", headers={"If-None-Match": changed_etag})
    assert single_day.status_code == 200
    body = single_day.get_json()
    assert body["content_hash"] == freeze.content_hash
    assert body["outcome_summaries"] == [] and not body["read_reasons"]
    assert client.get(url + "&include_summary=0", headers={"If-None-Match": single_day.headers["ETag"]}).status_code == 304
    for invalid in ("", "false", "0&include_summary=1"):
        assert client.get(url + "&include_summary=" + invalid).status_code == 400
    failed = client.get(url, headers={"If-None-Match": changed_etag})
    assert failed.status_code == 200
    assert failed.headers["ETag"] != changed_etag
    assert failed.get_json()["outcome_summaries"] == []
    assert "outcome_summary_unavailable" in failed.get_json()["read_reasons"]
    assert "outcome_summary_unavailable" not in failed.get_json()["degraded_reasons"]
    assert client.get(url, headers={"If-None-Match": failed.headers["ETag"]}).status_code == 304

    summaries.unavailable = False
    recovered = client.get(url, headers={"If-None-Match": failed.headers["ETag"]})
    assert recovered.status_code == 200
    assert recovered.headers["ETag"] == changed_etag
    assert "outcome_summary_unavailable" not in recovered.get_json()["read_reasons"]
    assert failed.get_json()["degraded_reasons"] == recovered.get_json()["degraded_reasons"]
    assert client.get(url, headers={"If-None-Match": changed_etag}).status_code == 304
    assert record.payload_hash == original_hash


def test_company_evidence_links_are_bounded_read_only_and_explicitly_projected():
    calls = []

    class Links:
        def document_links(self, code, identities):
            calls.append((code, identities))
            return (
                CompanyDocumentReference("notice", "正式公告", "https://example.test/notice.pdf", NOW, "extracted"),
            )

    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(),
        UnifiedFreezeDraftIndex(),
        WebFreezeRecords(),
        WebContractClock(),
        sources=FreezeQuerySources(company_documents=Links()),
    )
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    response = client.get("/api/company/600001/documents?evidence_id=notice&evidence_id=notice")
    assert response.status_code == 200
    assert calls == [("600001", ("notice",))]
    assert response.get_json()["documents"] == [
        {
            "evidence_id": "notice",
            "title": "正式公告",
            "url": "https://example.test/notice.pdf",
            "published_at": NOW.isoformat(),
            "body_checked": True,
        }
    ]
    for query in (
        "/api/company/600001/documents",
        "/api/company/invalid/documents?evidence_id=notice",
        "/api/company/600001/documents?" + "&".join("evidence_id=" + str(i) for i in range(33)),
    ):
        assert client.get(query).status_code == 400
    assert len(calls) == 1


def test_profiled_web_selects_v2_or_v3_while_long_remains_owned_by_v2() -> None:
    _, queries, stream = BuildWebApp()

    def status_provider() -> dict[str, str]:
        return {"status": "running", "phase": "morning_main"}

    services = ProfiledWebServices(
        {
            "v2": UnifiedWebServices(queries, stream, status_provider, profile_id="v2"),
            "v3": UnifiedWebServices(queries, stream, status_provider, profile_id="v3"),
        },
        default_profile="v3",
        long_profile="v2",
    )
    client = CreateApp(services=services).test_client()

    batch_response = client.get("/api/freezes/current")
    batch = batch_response.get_json()
    assert batch_response.status_code == 200
    assert batch_response.headers["Cache-Control"] == "no-store"
    assert "schema_version" not in batch
    assert set(batch["profiles"]) == {"v2", "v3"}
    for profile, pair in batch["profiles"].items():
        assert set(pair) == {"tomorrow", "d25"}
        assert all(view["scoring_profile"] == profile for view in pair.values())

    assert client.get("/api/freezes/tomorrow/current").get_json()["scoring_profile"] == "v3"
    assert client.get("/api/freezes/tomorrow/current?profile=v2").get_json()["scoring_profile"] == "v2"
    assert client.get("/api/freezes/long/current?profile=v3").get_json()["scoring_profile"] == "v2"
    status = client.get("/api/status?profile=v3").get_json()
    assert status["selected_profile"] == "v3"
    assert status["available_profiles"] == ["v2", "v3"]
    assert client.get("/api/status?profile=v4").status_code == 400
    page = client.get("/").get_data(as_text=True)
    assert 'name="trader-default-scoring-profile" content="v3"' in page
    assert 'name="trader-long-scoring-profile" content="v2"' in page


@pytest.mark.parametrize("profiles", [("v2", "v3"), ("v3", "v2"), ("v2", "v2"), ("v2", "x")])
def test_duplicate_profile_is_rejected_before_query_or_subscription(profiles, monkeypatch):
    _, queries, stream = BuildWebApp()

    def unexpected(*args, **kwargs):
        pytest.fail("ambiguous profile reached a read or subscription")

    for method in ("current", "current_batch", "history", "dates", "company_documents"):
        monkeypatch.setattr(UnifiedFreezeQueries, method, unexpected)
    monkeypatch.setattr(stream, "open_subscription", unexpected)
    lanes = {profile: UnifiedWebServices(queries, stream, unexpected, profile_id=profile) for profile in ("v2", "v3")}
    for services in (lanes["v2"], ProfiledWebServices(lanes, default_profile="v3")):
        client = CreateApp(services=services).test_client()
        for route in (
            "status", "freezes/current", "freezes/tomorrow/current", "freezes/long/current",
            "freezes/tomorrow/history?date=2026-08-08", "freezes/d25/dates", "company/600000/documents?evidence_id=x",
            "events",
        ):
            separator = "&" if "?" in route else "?"
            response = client.get(f"/api/{route}{separator}profile={profiles[0]}&profile={profiles[1]}")
            assert response.status_code == 400
            assert response.get_json()["error"]["code"] == "invalid_profile"
        assert client.head("/api/events", query_string={"profile": profiles}).status_code == 400
        assert stream.status().subscriber_count == 0


@pytest.mark.parametrize("production_authority", (True, False), ids=("production", "legacy_shadow"))
def test_v1_lane_keeps_rank_scale_and_execution_identity_in_get_and_sse(production_authority: bool) -> None:
    _, existing_queries, existing_stream = BuildWebApp()
    source = BuildWebFreeze()
    freeze = replace(
        source,
        input_versions=(
            ("score_scale", "learned_rank_percentile_0_100"),
            ("score_model_id", "learned_rank"),
            ("score_model", "learned_rank:" + "b" * 64),
            ("score_contract_hash", "a" * 64),
            ("rank_population", "learned-rank-population:" + "c" * 64),
            ("execution_mode", "production" if production_authority else "shadow"),
            ("production_authority", "true" if production_authority else "false"),
        ),
        items=(
            replace(
                source.items[0],
                action=RecommendationAction.EXECUTABLE if production_authority else RecommendationAction.OBSERVE,
                final_score=99.5,
            ),
        ),
    )
    index = UnifiedFreezeIndex()
    assert index.publish(freeze, expected_version=None).accepted
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock())
    stream = UnifiedFreezeEventStream()
    stream.publish_committed(BuildFreezeCommitted(freeze))
    status = {
        "scoring_profile": {
            "profile_id": "v1",
            "heads": {
                "tomorrow": {
                    "score_scale": "learned_rank_percentile_0_100",
                    "production_authority": production_authority,
                    "prediction_inflight_count": 2,
                    "private_internal": "must-not-leak",
                }
            },
        }
    }
    services = ProfiledWebServices(
        {
            "v1": UnifiedWebServices(queries, stream, lambda: status, profile_id="v1"),
            "v2": UnifiedWebServices(existing_queries, existing_stream, lambda: {}, profile_id="v2"),
            "v3": UnifiedWebServices(existing_queries, existing_stream, lambda: {}, profile_id="v3"),
        },
        default_profile="v2",
        long_profile="v2",
    )
    client = CreateApp(services=services).test_client()

    response = client.get("/api/freezes/tomorrow/current?profile=v1")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["scoring_profile"] == "v1"
    assert payload["input_versions"] == dict(freeze.input_versions)
    assert payload["items"][0]["scores"]["local"] == 84.0
    assert payload["items"][0]["scores"]["final"] == 99.5
    assert payload["items"][0]["action"] == ("executable" if production_authority else "observe")
    assert client.get("/api/freezes/tomorrow/current?profile=v2").get_json()["items"][0]["scores"]["final"] == 84.0
    long = client.get("/api/freezes/long/current?profile=v1").get_json()
    assert long["scoring_profile"] == "v2"
    assert long["score_status"] == "not_applicable"
    assert "scores" not in long["items"][0]
    status_response = client.get("/api/status?profile=v1")
    head = status_response.get_json()["scoring_profile"]["heads"]["tomorrow"]
    assert head == {
        "score_scale": "learned_rank_percentile_0_100", "production_authority": production_authority,
        "prediction_inflight_count": 2,
    }
    assert "must-not-leak" not in status_response.get_data(as_text=True)
    page = client.get("/").get_data(as_text=True)
    assert 'data-profile="v1"' in page
    assert 'aria-label="V1"' in page
    assert "V1 · Shadow" not in page

    events = client.get("/api/events?profile=v1", headers={"Last-Event-ID": "0"}, buffered=False)
    iterator = iter(events.response)
    next(iterator)
    event = json.loads(next(iterator).decode().split("data: ", 1)[1])
    events.close()
    assert event["input_versions"] == payload["input_versions"]
    assert event["upserts"][0]["scores"]["local_score"] == 84.0
    assert event["upserts"][0]["scores"]["final_score"] == 99.5


def test_long_http_projection_is_current_only_and_has_no_scoring_or_freeze_fields() -> None:
    client = BuildWebApp()[0].test_client()

    current = client.get("/api/freezes/long/current")
    dates = client.get("/api/freezes/long/dates")
    history = client.get("/api/freezes/long/history?date=2026-08-11")

    assert current.status_code == 200
    payload = current.get_json()
    assert payload["strategy"] == "long"
    assert payload["view"] == "current"
    assert payload["score_status"] == "not_applicable"
    assert payload["publication_id"]
    assert payload["coverage"] == {"item_count": 1, "available_quote_count": 1}
    assert payload["long_groups"][0]["name"] == "半导体设备"
    assert payload["long_groups"][0]["codes"] == ["600001"]
    assert set(payload).isdisjoint({"frozen", "frozen_at", "freeze_kind", "top_scores", "selection_diagnostics"})
    assert set(payload["items"][0]).isdisjoint({"rank", "selection_rank", "scores", "score_status"})
    assert payload["items"][0]["selection_anchor"] == {"date": NOW.date().isoformat(), "price": 10.0}
    assert payload["items"][0]["selection_to_now_pct"] == 23.0
    assert dates.get_json() == {
        "strategy": "long",
        "scoring_profile": "v2",
        "dates": [],
    }
    assert history.get_json()["status"] == "not_applicable"
    assert history.get_json()["items"] == []


def test_long_status_and_current_report_the_published_quote_failure_and_recovery(application_feature_factory):
    close = NOW.replace(month=10, day=22, hour=15, minute=0)
    early, after = close - timedelta(seconds=1), close + timedelta(seconds=10)
    codes = ("600001", "600002", "600003")
    before = tuple(application_feature_factory(code, early) for code in codes)
    closing = tuple(application_feature_factory(code, close) for code in codes)
    runtime, index = BuildLongRuntime(LongQuotes([before, closing, OSError("offline")]), completed_at=after)

    class Clock:
        def now(self):
            return after

    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), Clock())
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    runtime.start()
    try:
        for source_time, status, reasons in (
            (early, "retained", ["long_quotes_stale", "long_quotes_partial"]),
            (close, "live", []),
            (close, "retained", ["long_quote_unavailable", "long_quotes_partial"]),
        ):
            assert runtime.offer_refresh(LongRefreshRequest(after, "after_close"))
            assert runtime.wait_idle(2)
            current = client.get("/api/freezes/long/current").get_json()
            summary = client.get("/api/status").get_json()["strategies"]["long"]
            assert current["degraded_reasons"] == summary["degraded_reasons"] == reasons
            assert tuple(reasons) == runtime.status().degraded_reasons
            assert current["coverage"]["available_quote_count"] == 3
            assert [item["quote"]["status"] for item in current["items"]] == [status] * 3
            assert [item["quote"]["source_time"] for item in current["items"]] == [source_time.isoformat()] * 3
    finally:
        runtime.stop(wait=True, deadline=ShutdownDeadline.start(2))


def test_root_injects_configured_web_snapshot_retention_margin() -> None:
    app, queries, stream = BuildWebApp()
    services = UnifiedWebServices(
        queries,
        stream,
        lambda: {"status": "running", "phase": "morning_main"},
        WebApiConfig(heartbeat_seconds=15, snapshot_retention_seconds=35),
    )

    page = CreateApp(services=services).test_client().get("/").get_data(as_text=True)

    assert 'name="trader-web-snapshot-retention-ms"' in page
    assert 'content="35000"' in page


def test_not_ready_current_keeps_observation_draft_separate_and_private_from_status() -> None:
    drafts = UnifiedFreezeDraftIndex()
    draft = replace(
        BuildWebFreeze(),
        items=(
            replace(
                BuildWebFreeze().items[0],
                action=RecommendationAction.OBSERVE,
                reason="near_score_threshold",
            ),
        ),
    )
    assert drafts.publish(draft).accepted
    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), drafts, WebFreezeRecords(), WebContractClock())
    app = CreateApp(
        services=UnifiedWebServices(
            queries,
            UnifiedFreezeEventStream(),
            lambda: {"status": "running", "phase": "morning_main"},
        )
    )
    client = app.test_client()

    current = client.get("/api/freezes/tomorrow/current")
    status = client.get("/api/status")

    assert current.status_code == 200
    assert current.get_json()["status"] == "not_ready"
    assert current.get_json()["degraded_reasons"] == []
    assert current.get_json()["read_reasons"] == ["current_freeze_unavailable"]
    assert status.get_json()["strategies"]["tomorrow"]["read_reasons"] == ["current_freeze_unavailable"]
    assert current.get_json()["items"] == []
    assert [item["code"] for item in current.get_json()["draft"]["items"]] == ["600000"]
    assert [item["code"] for item in current.get_json()["draft"]["top_scores"]] == ["600000"]
    assert current.get_json()["draft"]["input_versions"]["score_scale"] == ("weighted_evidence_quality_0_100")
    assert current.headers["ETag"] == f'"{draft.version}"'
    assert draft.version not in status.get_data(as_text=True)


@pytest.mark.parametrize("via_header", [False, True])
@pytest.mark.parametrize("raw", ["", "-1", "²", "１２", "1.0", " 0", "9223372036854775808", "0" * 20, pytest.param("9" * 5000, id="oversize")])
def test_invalid_event_cursor_is_rejected_before_subscription(via_header: bool, raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, stream = BuildWebApp()
    monkeypatch.setattr(stream, "open_subscription", lambda _: pytest.fail("invalid cursor opened an event stream"))
    with app.test_client().get(
        "/api/events", query_string={"cursor": "0" if via_header else raw}, headers={"Last-Event-ID": raw} if via_header else {},
    ) as response:
        assert response.status_code == 400
        assert response.get_json()["error"]["code"] == "invalid_cursor"
    assert stream.status().subscriber_count == 0


@pytest.mark.parametrize("via_header", [False, True])
@pytest.mark.parametrize(("raw", "reason"), [("0", "cursor_expired"), ("9223372036854775807", "cursor_ahead")])
def test_event_cursor_bounds_resync_and_release_subscription(via_header: bool, raw: str, reason: str) -> None:
    _, queries, _ = BuildWebApp()
    stream = UnifiedFreezeEventStream(history_size=1)
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {}))
    stream.publish_resync("cursor_gap")
    stream.publish_resync("cursor_gap")
    with app.test_client().get(
        "/api/events",
        query_string={"cursor": "invalid" if via_header else raw},
        headers={"Last-Event-ID": raw} if via_header else {},
        buffered=False,
    ) as response:
        assert response.status_code == 200 and stream.status().subscriber_count == 1
        iterator = iter(response.response)
        assert next(iterator).decode() == ": connected\n\n"
        event = next(iterator).decode()
        assert "event: resync_required" in event and reason in event
    assert stream.status().subscriber_count == 0


def test_sse_slow_subscriber_resyncs_once_and_releases_capacity() -> None:
    _, queries, _ = BuildWebApp()
    stream = UnifiedFreezeEventStream(client_queue_size=1, subscriber_limit=1)
    client = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {})).test_client()
    with client.get("/api/events", buffered=False) as slow:
        events = iter(slow.response)
        assert next(events) == b": connected\n\n"
        with client.get("/api/events", buffered=False) as refused:
            assert refused.status_code == 503
            assert refused.get_json()["error"]["code"] == "stream_capacity"
        stream.publish_resync("cursor_gap")
        stream.publish_resync("cursor_gap")
        assert stream.status().slow_subscriber_drops == 1
        assert stream.status().subscriber_count == 0
        event = next(events).decode()
        assert event.startswith("id: 2\nevent: resync_required\n")
        assert json.loads(event.split("data: ", 1)[1])["reason"] == "slow_subscriber"
        with pytest.raises(StopIteration):
            next(events)
    with client.get("/api/events", headers={"Last-Event-ID": "2"}, buffered=False) as resumed:
        assert resumed.status_code == 200
        assert stream.status().subscriber_count == 1
    assert stream.status().subscriber_count == 0


def test_sse_head_and_unstarted_response_release_subscriber_capacity() -> None:
    from trader.http_api.freeze_sse import FreezeEventResponse

    app, queries, stream = BuildWebApp()
    client = app.test_client()
    for _ in range(40):
        response = client.head("/api/events")
        assert response.status_code == 200 and response.data == b""
        response.close()
        assert stream.status().subscriber_count == 0
    with app.test_request_context("/api/events"):
        subscription = stream.open_subscription(None)
        response = FreezeEventResponse(stream, subscription, event_queries=lambda _: queries, heartbeat_seconds=1)
        assert stream.status().subscriber_count == 1
        response.close()
        response.close()
        assert stream.status().subscriber_count == 0
    for _ in range(40):
        response = client.get("/api/events", buffered=False)
        assert response.status_code == 200 and stream.status().subscriber_count == 1
        response.close()
        assert stream.status().subscriber_count == 0


def test_quality_counts_on_get_and_sse_come_from_the_same_publication() -> None:
    index, stream = UnifiedFreezeIndex(), UnifiedFreezeEventStream()
    counts = {"candidate_feature_count": 10, "strategy_history_total": 50, "strategy_history_eligible": 3,
              "history_window_insufficient": 47, "market_data_degraded": 0}
    freeze = replace(
        BuildWebFreeze(), degraded_reasons=("strategy_history_coverage_partial",),
        selection_diagnostics=SelectionDiagnostics(84, 78, 72, 6, 6, 1, 0, 1, quality_counts=tuple(counts.items())),
    )
    assert index.publish(freeze, expected_version=None).accepted
    stream.publish_committed(BuildFreezeCommitted(freeze))
    queries = UnifiedFreezeQueries(index, UnifiedFreezeDraftIndex(), WebFreezeRecords(), WebContractClock())
    client = CreateApp(services=UnifiedWebServices(queries, stream, lambda: {})).test_client()
    current = client.get("/api/freezes/tomorrow/current").get_json()
    with client.get("/api/events?cursor=0", buffered=False) as response:
        events = iter(response.response)
        next(events)
        patch = json.loads(next(events).decode().split("data: ", 1)[1])
    for payload in (current, patch):
        assert payload["quality_counts"] == counts
        assert payload["filter_reason_counts"] == {"hard_filter": 10}
        assert payload["read_reasons"] == []
        assert payload["degraded_reasons"] == ["strategy_history_coverage_partial"]


def test_unified_sse_replays_cursor_and_status_exposes_stream_health() -> None:
    app, queries, stream = BuildWebApp()
    stream.publish_committed(BuildFreezeCommitted(BuildWebFreeze()))
    client = app.test_client()

    response = client.get("/api/events", headers={"Last-Event-ID": "0"}, buffered=False)
    iterator = iter(response.response)
    assert next(iterator).decode() == ": connected\n\n"
    event = next(iterator).decode()
    response.close()
    status = client.get("/api/status").get_json()

    assert "schema_version" not in status and "release" not in status
    assert "event: freeze" in event
    freeze_patch = json.loads(event.split("data: ", 1)[1])
    assert freeze_patch["strategy"] == "tomorrow"
    assert freeze_patch["publication_sequence"] == BuildWebFreeze().sequence
    assert client.get("/api/freezes/current").get_json()["profiles"]["v2"]["tomorrow"]["publication_sequence"] == freeze_patch["publication_sequence"]
    assert "patch_schema_version" not in freeze_patch
    assert freeze_patch["publication_id"] == BuildWebFreeze().version
    assert freeze_patch["replace"] is True
    assert freeze_patch["coverage"] == {
        "candidate_count": 11,
        "evaluated_count": 1,
        "rejected_count": 10,
        "selected_count": 1,
        "executable_count": 1,
        "observation_count": 0,
        "unavailable_count": 0,
    }
    assert freeze_patch["coverage"] == client.get("/api/freezes/tomorrow/current").get_json()["coverage"]
    assert "filtered_count" not in freeze_patch
    assert freeze_patch["input_versions"]["score_model"] == ("daily_reconstructible_ensemble:model-hash")
    assert [item["code"] for item in freeze_patch["upserts"]] == ["600000"]
    assert freeze_patch["upserts"][0]["scores"]["predicted_net_excess_pct"] == 1.25
    assert status["events"]["sequence"] == 1
    assert status["strategies"]["tomorrow"]["status"] == queries.current(Strategy.TOMORROW).status
    assert status["runtime_version"] == "runtime:test"
    assert status["company_research"] == {
        "state": "running",
        "tracked_output_codes": 12,
        "tracked_strategies": 2,
        "trade_date": NOW.date().isoformat(),
    }
    assert status["scheduler"]["strategy_errors"] == {}
    assert status["deepseek"] == {
        "enabled": True,
        "configured": False,
        "physical_attempts": 0,
        "zero_call_reason": "api_key_missing",
    }
    assert status["deepseek_budget"]["limit"] == 168
    assert status["market_data"] == {
        "latest_source": "sina",
        "market_epoch": "market:merge-22",
        "reference_epoch": "reference:fixture",
        "candidate_quote_age": {
            "latest_source_time": NOW.isoformat(),
            "p50_seconds": 1.0,
            "p95_seconds": 2.0,
            "sample_count": 120,
        },
        "candidate_quote_cache_entries": 120,
        "candidate_quote_latest_source": "tencent",
        "history_coverage_ratio": 0.5,
        "history_covered_rows": 60,
        "history_universe_rows": 120,
        "history_error_count": 3,
        "published_history_state": "published",
        "published_history_snapshot_hash": "b" * 64,
        "published_history_data_cutoff": "2026-09-21",
        "history_maintenance_state": "already_current",
        "history_maintenance_reason": None,
        "history_maintenance_stage": "publishing_snapshot",
        "history_maintenance_completed_units": 120,
        "history_maintenance_total_units": 120,
        "history_maintenance_elapsed_seconds": 201.5,
        "issuer_eligibility": {
            "excluded_count": 3,
            "fact_count": 4,
            "integrity_ok": True,
            "last_error": None,
            "manifest_hash": "a" * 64,
            "persistence_error_count": 0,
            "pending_persistence_count": 2,
            "reason_counts": {"historical_st": 3},
        },
        "market_feature_rows": 5567,
        "market_changes": {
            "dirty": 12,
            "inserted": 1,
            "merge_epoch": "merge-22",
            "removed": 2,
            "updated": 9,
        },
        "market_quote_age": {
            "latest_source_time": NOW.isoformat(),
            "maximum_seconds": 5.0,
            "p50_seconds": 2.0,
            "p95_seconds": 4.0,
            "sample_count": 5567,
        },
        "measured_at": NOW.isoformat(),
        "latency_waterfall": {
            "pending_trace_count": 1,
            "completed_count": 40,
            "dropped_count": 0,
            "dropped_stage_count": 0,
            "failed_count": 2,
            "planned_count": 44,
            "sample_capacity": 512,
            "stage_capacity": 64,
            "stages": {
                "freeze_publish": {
                    "maximum_ms": 4.0,
                    "p50_ms": 1.0,
                    "p95_ms": 3.0,
                    "sample_count": 40,
                }
            },
            "superseded_count": 1,
            "timeout_count": 0,
            "trace_capacity": 512,
        },
        "security_master": {
            "complete_rows": 850,
            "listing_age_rows": 850,
            "listing_date_rows": 850,
            "persistence_schedule_error_count": 0,
            "provider": "free_market+production_calendar",
            "total_rows": 851,
            "tushare_required": False,
        },
        "sources": {
            "cninfo_industry": {
                "data_age_seconds": 45.0,
                "enabled": True,
                "error_count": 1,
                "invalid_rows": 331,
                "last_error_code": "TimeoutError",
                "last_latency_ms": 120000.0,
                "planned_count": 2,
                "snapshot_rows": 5219,
                "success_count": 1,
                "timeout_count": 1,
                "timeout_seconds": 120.0,
            },
            "exchange": {
                "data_age_seconds": 30.0,
                "enabled": True,
                "error_count": 1,
                "last_latency_ms": 9702.0,
                "listing_date_rows": 5212,
                "p50_latency_ms": 9702.0,
                "p95_latency_ms": 9702.0,
                "planned_count": 2,
                "snapshot_rows": 5212,
                "success_count": 1,
                "timeout_count": 0,
                "timeout_seconds": 15.0,
            },
            "sina": {
                "circuit_open": False,
                "data_age_seconds": 2.0,
                "error_count": 0,
                "last_latency_ms": 600.0,
                "p50_latency_ms": 550.0,
                "p95_latency_ms": 700.0,
                "planned_count": 4,
                "success_count": 4,
                "timeout_count": 0,
            },
            "tushare": {
                "access_points": 120,
                "process_api_attempts_last_minute": 1,
                "process_api_attempts_today": 1,
                "circuit_open": False,
                "daily_call_limit": 8000,
                "data_age_seconds": 5.0,
                "enabled": True,
                "error_count": 0,
                "history_mode": "unadjusted_daily",
                "last_latency_ms": 320.0,
                "local_rate_limit_count": 0,
                "minute_call_limit": 50,
                "p50_latency_ms": 320.0,
                "p95_latency_ms": 320.0,
                "planned_count": 1,
                "process_remaining_calls_today": 7999,
                "success_count": 1,
                "timeout_count": 0,
            },
        },
    }
    assert "canonical_snapshot" not in status["market_data"]
    assert "last_error" not in status["market_data"]["sources"]["sina"]
    assert status["health"] == {"level": "degraded", "issue_count": 1}
    assert status["recent_errors"] == [
        {
            "code": "refresh:source_unavailable",
            "severity": "degraded",
            "strategy": "tomorrow",
            "stage": "refresh",
            "task": "full_market",
            "occurred_at": NOW.isoformat(),
            "last_occurred_at": NOW.isoformat(),
            "count": 2,
            "recovery_status": "active",
            "resolved_at": None,
        }
    ]


def test_http_reads_do_not_invoke_external_io() -> None:
    app, _, _ = BuildWebApp()
    client = app.test_client()

    for path in (
        "/",
        "/api/freezes/tomorrow/current",
        "/api/freezes/tomorrow/dates",
        "/api/status",
    ):
        assert client.get(path).status_code == 200


@pytest.mark.parametrize(("trained_at", "training_expected", "training_lag"), (
    ("2026-12-07T17:00:00+00:00", "2026-12-07", 1),  # Shanghai Tuesday, after Monday's close.
    ("2026-12-05T11:00:00+08:00", "2026-12-04", 0),  # Weekend after Friday's close.
    ("2026-12-10T11:00:00+08:00", None, None),  # Beyond the published calendar.
))
def test_overview_shows_eight_loaded_heads_and_their_separate_attempt_and_calendar_age(
    trained_at, training_expected, training_lag,
):
    _, queries, stream = BuildWebApp()
    days = tuple(date(2026, 12, day) for day in (2, 3, 4, 7, 8, 9))
    quality = ModelQuality(
        datetime.fromisoformat(trained_at), days[2], days[0], ProbabilityCalibration("fixed_negative", -0.18, 0.0, 1.0, 4, 2, 0.5, False),
        days[0], days[0], 4, 0.3, 0.25, True,
    )
    attempt = TrainingAttempt(NOW, days[2], "failed", "private path must-not-leak")
    lanes = {}
    for profile in ("v1", "v2", "v3", "v5"):
        heads = []
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            loaded = ModelPublicationIdentity(profile, strategy, "a" * 64, "b" * 64, days[0], "c" * 64, "d" * 64,
                                              quality=quality)
            heads.append(HeadTrainingStatus(profile, strategy, loaded, None, loaded=loaded, owned=True, latest_attempt=attempt))
        rows = BuildModelOverview(tuple(heads), days[4], days, days[-1])
        lanes[profile] = UnifiedWebServices(queries, stream, lambda: {}, profile_id=profile, model_overview=lambda rows=rows: rows)
    status = CreateApp(services=ProfiledWebServices(lanes, "v2")).test_client().get("/api/status").get_json()
    overview = status["model_overview"]
    assert len({(row["profile_id"], row["strategy"]) for row in overview}) == 8
    for row in overview:
        assert row["loaded"]["quality"]["trained_at"] == trained_at
        assert row["loaded"]["quality"]["calibration"]["raw_slope"] == -0.18
        assert row["latest_attempt"]["source_cutoff"] == "2026-12-04" and row["latest_attempt"]["status"] == "failed"
        assert row["latest_attempt"]["reason"] is None
        assert row["expected_history_cutoff"] == "2026-12-08" and row["lag_sessions"] == 2
        assert row["training_expected_cutoff"] == training_expected and row["training_lag_sessions"] == training_lag


def test_calendar_status_reports_loaded_windows_only_and_excludes_untrusted_dates(monkeypatch):
    _, queries, stream = BuildWebApp()
    now = datetime.fromisoformat("2026-12-27T18:00:00+08:00")
    first = PreparedFixture(now, open_dates=tuple(date(2026, 12, n) for n in (25, 28, 29, 30, 31)))
    references = BuildReferenceReader({"reference": first})
    _, _, _, service = BuildStaticPopulationFixture(published_references=references, wall_clock=lambda: now)
    market = {}
    client = CreateApp(services=UnifiedWebServices(
        queries, stream, lambda: {"market_data": market or service.health()},
    )).test_client()
    monkeypatch.setattr("sqlite3.connect", lambda *a, **kw: pytest.fail("calendar status performed I/O"))
    reference = client.get("/api/status").get_json()["market_data"]["reference_publication"]
    assert reference["loaded_identity"] == first.identity
    assert reference["calendar"] == {
        "state": "d25_incomplete", "through": "2026-12-31", "signal_date": "2026-12-28",
        "remaining_sessions": 3, "tomorrow_dates": ["2026-12-29"], "d25_dates": [],
    }
    market["reference_publication"] = reference
    reference["calendar"]["private"] = "must-not-leak"
    assert "must-not-leak" not in client.get("/api/status").get_data(as_text=True)
    reference["calendar"]["tomorrow_dates"] = ["2026-12-32"]
    assert "calendar" not in client.get("/api/status").get_json()["market_data"]["reference_publication"]


def test_maintenance_status_projects_six_heads_and_restart_identity_without_io(monkeypatch):
    _, queries, stream = BuildWebApp()
    heads = []
    for profile in ("v1", "v2", "v3"):
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            loaded = ModelPublicationIdentity(profile, strategy, "a" * 64, "b" * 64, NOW.date(), "c" * 64, "d" * 64)
            disk = replace(loaded, metadata_hash="e" * 64)
            head = ProjectHeadTrainingStatus(
                HeadTrainingStatus(profile, strategy, disk, None, loaded=loaded, owned=profile == "v3")
            )
            head["private_path"] = "must-not-leak"
            head["disk"]["private_path"] = "must-not-leak"
            heads.append(head)
    runtime = {
        "scoring_profile": {"profile_id": "v3", "heads": {}, "maintenance": heads},
        "market_data": {
            "restart_required": True,
            "reference_publication": {
                "loaded_identity": "old",
                "disk_identity": "new",
                "restart_required": True,
                "private_path": "must-not-leak",
            },
        },
    }
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: runtime))

    def forbidden(*args, **kwargs):
        raise AssertionError("HTTP status must read only the memory projection")

    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("trader.training.infra.history.history_training_due.EvaluateAllHistoryTrainingDue", forbidden)
    response = app.test_client().get("/api/status")
    payload = response.get_json()
    assert "must-not-leak" not in response.get_data(as_text=True)
    projected = payload["scoring_profile"]["maintenance"]
    assert [(head["profile_id"], head["strategy"]) for head in projected] == [
        ("v1", "tomorrow"),
        ("v1", "d25"),
        ("v2", "tomorrow"),
        ("v2", "d25"),
        ("v3", "tomorrow"),
        ("v3", "d25"),
    ]
    assert [head["restart_required"] for head in projected] == [False, False, False, False, True, True]
    assert all(head["loaded"]["publication_hash"] == "b" * 64 for head in projected)
    assert all(head["disk"]["publication_hash"] == "e" * 64 for head in projected)
    assert payload["market_data"]["reference_publication"]["restart_required"] is True


@pytest.mark.parametrize(("missing_publication", "model_failure"), [
    (False, "model_observation:OSError"), (True, "d25_probability_target_mismatch"),
    (False, "tomorrow_probability_training_contract_mismatch"), (False, "publication_busy"),
])
def test_observation_failures_are_public_and_clear_on_recovery_without_io(monkeypatch, missing_publication, model_failure):
    _, queries, stream = BuildWebApp()
    failures = {
        source: f"{source}_publication_unavailable" if missing_publication and source != "model"
        else f"{source}_observation:OSError"
        for source in ("history", "reference", "company", "model")
    }
    failures["model"] = model_failure
    maintenance = {
        "profile_id": "v3", "strategy": "d25" if missing_publication else "tomorrow", "owned": True,
        "publication_observation_failure": failures["model"], "private_path": "must-not-leak",
    }
    reference = {
        "loaded_identity": "old-reference", "disk_identity": "same-reference", "restart_required": False,
        "publication_observation_failure": failures["reference"], "private_path": "must-not-leak",
    }
    company = {
        "loaded_identity": "old-company", "disk_identity": "same-company", "restart_required": False,
        "financial_scoring_observation_count": 12,
        "publication_observation_failure": failures["company"], "private_path": "must-not-leak",
    }
    market = {
        "published_history_snapshot_hash": "a" * 64,
        "published_history_observation_failure": failures["history"],
        "reference_publication": reference,
        "sources": {"company_evidence": company, "sina": {"financial_scoring_observation_count": 12}},
    }
    runtime = {
        "market_data": market,
        "scoring_profile": {"profile_id": "v3", "heads": {}, "maintenance": [maintenance]},
    }
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: runtime))

    def forbidden(*args, **kwargs):
        raise AssertionError("HTTP observation projection must not perform external I/O")

    monkeypatch.setattr("trader.training.infra.history.history_training_due.EvaluateAllHistoryTrainingDue", forbidden)
    monkeypatch.setattr("sqlite3.connect", forbidden)
    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr("builtins.open", forbidden)
    client = app.test_client()
    for recovered in (False, True):
        response = client.get("/api/status")
        assert response.status_code == 200
        assert "must-not-leak" not in response.get_data(as_text=True)
        payload = response.get_json()
        observed = payload["market_data"]
        assert observed["published_history_observation_failure"] == (None if recovered else failures["history"])
        assert observed["reference_publication"]["publication_observation_failure"] == (
            None if recovered else failures["reference"]
        )
        assert observed["sources"]["company_evidence"]["publication_observation_failure"] == (
            None if recovered else failures["company"]
        )
        assert payload["scoring_profile"]["maintenance"][0]["publication_observation_failure"] == (
            None if recovered else failures["model"]
        )
        assert observed["published_history_snapshot_hash"] == "a" * 64
        assert observed["reference_publication"]["loaded_identity"] == "old-reference"
        assert observed["sources"]["company_evidence"]["loaded_identity"] == "old-company"
        assert observed["sources"]["company_evidence"]["financial_scoring_observation_count"] == 12
        assert "financial_scoring_observation_count" not in observed["sources"]["sina"]
        market["published_history_observation_failure"] = None
        for item in (maintenance, reference, company):
            item["publication_observation_failure"] = None


class _PrivateFailure:
    def __str__(self):
        raise AssertionError("A private failure object must never be converted to text")


@pytest.mark.parametrize("failure", [
    "/private/must-not-leak: token=secret",
    "history_observation:OSError /private/must-not-leak",
    "history_observation:" + "x" * 128,
    {"message": "must-not-leak"},
    _PrivateFailure(),
    True,
])
def test_observation_projection_rejects_private_and_invalid_failure_values(failure):
    _, queries, stream = BuildWebApp()
    runtime = {
        "market_data": {
            "published_history_observation_failure": failure,
            "reference_publication": {"publication_observation_failure": failure},
            "sources": {"company_evidence": {"publication_observation_failure": failure}},
        },
        "scoring_profile": {"profile_id": "v3", "heads": {}, "maintenance": [
            {"profile_id": "v3", "strategy": "tomorrow", "publication_observation_failure": failure},
        ]},
    }
    app = CreateApp(services=UnifiedWebServices(queries, stream, lambda: runtime))
    response = app.test_client().get("/api/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert "must-not-leak" not in response.get_data(as_text=True)
    assert "published_history_observation_failure" not in payload["market_data"]
    assert "publication_observation_failure" not in payload["market_data"]["reference_publication"]
    assert "publication_observation_failure" not in payload["market_data"]["sources"]["company_evidence"]
    assert "publication_observation_failure" not in payload["scoring_profile"]["maintenance"][0]
