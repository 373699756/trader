from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.bootstrap import (
    PROJECT_ROOT,
    BuildBootstrapConfig,
    BuildStrategyProfileConfig,
    LoadD25Fixture,
    TomorrowPredictor,
)
from trader.bootstrap import BuildOpenAIClient, BuildSystem
from trader.infra.initialization import InitializeIfAvailable
from trader.infra.openai.contracts import OpenAIModel, OpenAIRequest
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.application.pipeline.data_source.source_router import MarketInputCoordinator
from trader.recommendation.application.pipeline.freeze_publish.freeze_observers import FreezeObserverStatus
from trader.recommendation.application.ports.loaded_profile import ScoringHeadRuntimeStatus, ScoringProfileRuntimeStatus
from trader.recommendation.application.ports.market_data import MarketSnapshotMetadata
from trader.recommendation.application.ports.read_only_queries import (
    InputQualityStatus,
    SupplySummary,
)
from trader.recommendation.application.ports.runtime import ResearchRuntimeStatus
from trader.recommendation.application.runtime.cadence import (
    CadencePlannerStatus,
    SchedulePointKey,
    SchedulePointState,
    SchedulePointStatus,
)
from trader.recommendation.application.runtime.schedule import MarketPhase, SchedulePoint
from trader.recommendation.application.runtime.scheduler_runtime import TradingCalendarRuntimeStatus
from trader.recommendation.application.runtime.status import SchedulerRuntimeStatus
from trader.recommendation.domain.evidence.pipeline import (
    PipelineStage,
    PipelineStageSnapshot,
    PipelineStageStatus,
    RecommendationPipelineStatus,
    SourceHealth,
    SourceHealthState,
    StageState,
    ValidateStageBatchContinuity,
)
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.preview import PreviewContext
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.market_data.reference_initialization import InitializeMarketReferences
from trader.recommendation.infra.status_projection import InputQualityPayload, RuntimeStatus
from trader.training.application.research_runtime import ResearchRuntime
from trader.training.domain.model_publication import HeadTrainingStatus, ModelPublicationIdentity


@pytest.fixture(autouse=True)
def _static_bootstrap_models(monkeypatch):
    """Use published D25 fixtures and an in-memory Tomorrow predictor."""

    monkeypatch.setattr(
        "trader.training.infra.tomorrow.probability_model.LoadTomorrowProbabilityModel",
        lambda _root, profile, _target, **_kwargs: TomorrowPredictor(profile, "a" * 64),
    )
    monkeypatch.setattr(
        "trader.training.infra.d25.probability_model.LoadD25ScoringProfile",
        lambda root, profile, _target: LoadD25Fixture(root, profile),
    )


def test_recommendation_pipeline_requires_every_canonical_stage() -> None:
    with pytest.raises(ValueError, match="pipeline stages are invalid"):
        RecommendationPipelineStatus(
            current_stage="dynamic_filter",
            stages=(PipelineStageStatus("dynamic_filter", "completed", 1, 1),),
        )


def test_missing_market_snapshot_metadata_is_explicitly_representable() -> None:
    metadata = MarketSnapshotMetadata()
    assert metadata.status == "missing"
    assert metadata.merge_epoch == ""

    with pytest.raises(ValueError, match="merge_epoch"):
        MarketSnapshotMetadata(status="stale")


def test_pipeline_batch_continuity_requires_matching_counts() -> None:
    observed_at = datetime(2026, 8, 24, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    source_health = SourceHealth(SourceHealthState.READY, 1, 1, observed_at, 0.0)
    stages = tuple(
        PipelineStageSnapshot(
            stage=stage,
            stage_order=index,
            input_batch_id=f"pipeline:{index - 1}",
            output_batch_id=f"pipeline:{index}",
            as_of=observed_at,
            state=StageState.READY,
            input_count=1,
            output_count=1,
            rejected_count=0,
            pending_count=0,
            failed_count=0,
            reasons=(),
            source_health=source_health,
            latency_ms=1,
            degraded=False,
        )
        for index, stage in enumerate(PipelineStage, start=1)
    )
    with pytest.raises(ValueError, match="counts are not continuous"):
        ValidateStageBatchContinuity((*stages[:3], replace(stages[3], input_count=2, pending_count=1), *stages[4:]))


def test_history_get_reads_published_views_without_opening_sqlite_on_http_thread(tmp_path, monkeypatch) -> None:
    from flask import has_request_context

    from trader.infra import sqlite_connection

    system = BuildSystem(BuildBootstrapConfig(tmp_path))
    system.records.initialize()
    client = system.app.test_client()
    request_thread = threading.get_ident()
    connections = []
    statements = []
    connect = sqlite_connection.OpenSQLiteConnection
    run = sqlite_connection.SQLiteConnection.run

    def observed_connect(*args, **kwargs):
        connections.append((threading.get_ident(), has_request_context()))
        return connect(*args, **kwargs)

    def observed_run(*args, **kwargs):
        statements.append((threading.get_ident(), has_request_context()))
        return run(*args, **kwargs)

    monkeypatch.setattr(sqlite_connection, "OpenSQLiteConnection", observed_connect)
    monkeypatch.setattr(sqlite_connection.SQLiteConnection, "run", observed_run)
    path = "/api/freezes/d25"
    day = f"{path}/history?date=2026-08-08"
    month = f"{path}/dates?year=2026&month=08"
    pending = client.get(month)
    assert pending.status_code == 503
    assert pending.get_json()["error"]["code"] == "history_dates_pending"
    assert client.get(day).get_json()["read_reasons"] == ["history_pending"]
    assert not connections
    worker, = system.history_runtimes
    assert worker.start()
    try:
        for _ in range(2):
            assert client.get(month).get_json()["dates"] == []
            assert client.get(day).get_json()["read_reasons"] == ["formal_freeze_unavailable"]
        assert connections and statements
        assert all(thread != request_thread and not context for thread, context in connections + statements)
    finally:
        assert worker.stop(wait=True).completed
    assert client.get(month).status_code == 503


def test_build_system_is_lazy_and_current_only(tmp_path, monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(threading.Thread, "start", lambda _thread: started.append("thread"))

    system = BuildSystem(BuildBootstrapConfig(tmp_path))

    assert started == []
    assert not (tmp_path / "runtime").exists()
    assert not (tmp_path / "data/recommendation").exists()
    assert system.scheduler is not None
    assert system.records is not None
    assert system.records.profile_records._database == tmp_path / "data/recommendation/v2/freeze.sqlite3"  # noqa: SLF001
    assert system.research_trace is not None
    assert system.workers.quote_pool.status().workers == 4
    assert system.workers.quote_pool.is_running() is False
    assert system.scheduler._dependencies.market_refresh._market.quotes.gateway._tencent._worker_pool is system.workers.quote_pool
    assert not (tmp_path / "runtime" / "research").exists()
    assert system.long_runtime is not None
    assert isinstance(system.scheduler._research, ResearchRuntime)
    assert system.scheduler.status().company_research.state == "stopped"
    assert system.app.test_client().get("/api/v2/status").status_code == 404
    status = system.app.test_client().get("/api/status")
    assert status.status_code == 200
    assert status.get_json()["phase"] == "closed"
    scoring = status.get_json()["scoring_profile"]
    assert scoring["profile_id"] == "v2"
    assert set(scoring["heads"]) == {"tomorrow", "d25"}
    tomorrow = scoring["heads"]["tomorrow"]
    assert tomorrow["is_enable"] is True
    assert "active" not in tomorrow
    assert tomorrow["profile_id"] == "v2"
    assert tomorrow["model_id"] == "a" * 64
    assert tomorrow["activation_basis"] == "trained_artifact"
    assert tomorrow["runtime_anchor"] == "15:00"
    assert scoring["heads"]["d25"]["runtime_anchor"] == "15:00"
    assert tomorrow["monitoring_mode"] == "automatic_t1_outcome_settlement"
    assert tomorrow["automatic_model_update"] is False
    assert tomorrow["computation"] == {
        "cache_hit_count": 0,
        "candidate_count": 0,
        "computed_groups": [],
        "deadline_abandon_reason": None,
        "freeze_age_ms": 0.0,
        "predictor_batch_count": 0,
        "request_count": 0,
        "reused_groups": [],
        "stage_durations": [],
    }
    assert "tomorrow_profile_comparison" not in status.get_json()
    page = system.app.test_client().get("/").get_data(as_text=True)
    assert 'name="trader-web-snapshot-retention-ms"' in page
    assert 'content="35000"' in page


@pytest.mark.parametrize(("enabled", "token", "failure"), [
    (False, "fixture", "disabled"), (True, "", "credential_missing"), (True, "fixture", "authorization_required"),
])
def test_openai_bootstrap_requires_independent_authorization(tmp_path, monkeypatch, enabled, token, failure):
    path = BuildBootstrapConfig(tmp_path)
    schedule = path.parent / "scheduler.json"
    document = json.loads(schedule.read_text(encoding="utf-8"))
    document["gpt"]["enabled"] = enabled
    schedule.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", token)
    monkeypatch.setenv("TUSHARE_TOKEN", "fixture-market")
    monkeypatch.setattr("trader.bootstrap.OpenExternalHttp", lambda: pytest.fail("Unexpected outbound request"))
    settings = LoadRuntimeSettings(path)
    client = BuildOpenAIClient(settings, lambda: False)
    request = OpenAIRequest("test", OpenAIModel.TERRA, "instructions", "input", "test", "{}", 128)
    result = client.respond(request, deadline=client.monotonic() + 1, parse=lambda value: value)
    assert result.attempts == 0 and result.error == failure
    assert not client.budget.path.exists()


def test_retired_review_switch_never_enables_outbound_calls(tmp_path, monkeypatch) -> None:
    config_path = BuildBootstrapConfig(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fixture-deepseek-key")
    default = BuildSystem(config_path)
    assert default.settings.deepseek.enabled is False
    assert default.settings.deepseek.api_key == ""
    default_payload = default.app.test_client().get("/api/status").get_json()
    assert default_payload["deepseek"]["enabled"] is False
    assert default_payload["deepseek"]["physical_attempts"] == 0
    assert default_payload["deepseek"]["zero_call_reason"] == "disabled"

    deepseek_path = config_path.parent / "deepseek.json"
    document = json.loads(deepseek_path.read_text(encoding="utf-8"))
    document["deepseek"]["enabled"] = True
    deepseek_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.warns(RuntimeWarning, match="DeepSeek is disabled"):
        enabled = BuildSystem(config_path)
    assert enabled.settings.deepseek.enabled is False
    assert enabled.settings.deepseek.api_key == ""
    assert enabled.settings.config_version != default.settings.config_version
    enabled_response = enabled.app.test_client().get("/api/status")
    assert enabled_response.status_code == 200
    assert enabled_response.get_json()["deepseek"]["enabled"] is False

    deepseek_path = config_path.parent / "deepseek.json"
    document = json.loads(deepseek_path.read_text(encoding="utf-8"))
    document["deepseek"]["enabled"] = False
    deepseek_path.write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY_FILE", str(tmp_path / "missing-deepseek-key"))

    disabled = BuildSystem(config_path)

    assert disabled.settings.config_version != enabled.settings.config_version
    assert disabled.settings.deepseek.enabled is False
    response = disabled.app.test_client().get("/api/status")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["deepseek"]["enabled"] is False
    assert payload["deepseek"]["physical_attempts"] == 0
    assert payload["deepseek"]["zero_call_reason"] == "disabled"
    assert not (tmp_path / "runtime").exists()
    assert not (tmp_path / "data/recommendation").exists()


def test_startup_restores_both_strategies_on_one_shanghai_date(tmp_path, monkeypatch):
    from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import ScoredFreezeCoordinator

    market_day = date(2026, 10, 9)
    wall = [datetime(2026, 10, 8, 16, 1, tzinfo=ZoneInfo("UTC"))]
    restored = []

    def record_restore(coordinator, trade_date):
        restored.append((coordinator._strategy.value, trade_date))
        wall[0] = datetime(2026, 10, 9, 16, 1, tzinfo=ZoneInfo("UTC"))

    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: wall[0])
    monkeypatch.setattr("trader.bootstrap.ChinaTradingCalendar.open_dates", lambda self: (market_day,))
    monkeypatch.setattr(ScoredFreezeCoordinator, "restore", record_restore)
    system = BuildSystem(BuildBootstrapConfig(tmp_path))
    system.initialize()
    assert restored == [("tomorrow", market_day), ("d25", market_day)]


def test_freeze_index_initializes_only_under_the_freeze_directory(tmp_path) -> None:
    system = BuildSystem(BuildBootstrapConfig(tmp_path))

    system.records.initialize()

    freeze_root = tmp_path / "data/recommendation/v2"
    assert {path.name for path in freeze_root.iterdir() if path.suffix == ".sqlite3"} == {"freeze.sqlite3"}
    assert not (tmp_path / "runtime" / "freezes").exists()


@pytest.mark.parametrize("runtime_scope", (None, "v2"))
def test_build_system_reads_the_same_history_owned_by_download(tmp_path, runtime_scope) -> None:
    from trader.download.infra.download_settings import LoadHistorySyncConfiguration
    from trader.recommendation.infra.market_data.published_history_cache import PublishedHistoryCache

    system = BuildSystem(BuildBootstrapConfig(tmp_path), runtime_scope=runtime_scope)
    market_inputs = system.scheduler._dependencies.market_refresh
    assert isinstance(market_inputs, MarketInputCoordinator)
    assert isinstance(market_inputs._market.history, PublishedHistoryCache)  # noqa: SLF001
    assert system.input_preloader._profiles[0][0] is market_inputs._market.history  # noqa: SLF001
    configuration = LoadHistorySyncConfiguration(system.settings.project_root, system.settings.data_paths)
    assert market_inputs._market.history._history.publication._root == system.settings.data_paths.history  # noqa: SLF001
    assert market_inputs._market.history._outcome_history.publication._root == configuration.history_root  # noqa: SLF001
    assert market_inputs._market.history._history.publication._verification_cache.directory == tmp_path / "runtime" / "sqlite-verification"
    assert not (tmp_path / "runtime").exists()


@pytest.mark.parametrize("hour,minute", ((8, 0), (10, 0), (12, 0), (14, 59), (15, 10), (20, 30)))
def test_startup_input_preloader_never_downloads_and_keeps_web_readable(
    tmp_path,
    monkeypatch,
    hour,
    minute,
) -> None:
    from trader.training.infra.history.history_training_due import PublishedTrainingState

    ready = threading.Event()
    initialize = PublishedTrainingState.initialize

    def initialized(state, cancel_requested=None):
        assert callable(cancel_requested)
        initialize(state, cancel_requested)
        ready.set()

    monkeypatch.setattr(PublishedTrainingState, "initialize", initialized)

    def unexpected_download(*_args, **_kwargs):
        pytest.fail("server startup must not construct a supplier or download")

    monkeypatch.setattr(
        "trader.download.infra.baostock_sync_supplier.BaoStockHistorySupplier.__init__", unexpected_download
    )
    monkeypatch.setattr(
        "trader.download.application.download_history.DownloadHistoryUseCase.execute", unexpected_download
    )
    monkeypatch.setattr("trader.bootstrap.ExecuteSelectedTraining", unexpected_download)
    now = datetime(2026, 10, 9, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))
    monkeypatch.setattr("trader.bootstrap._utc_now", lambda: now)
    system = BuildSystem(BuildBootstrapConfig(tmp_path))
    preloader = system.input_preloader
    assert preloader.start() is True
    try:
        assert preloader._thread is not None
        assert ready.wait(2)
        assert preloader._thread.is_alive()
        client = system.app.test_client()
        assert client.get("/").status_code == 200
        with monkeypatch.context() as scope:
            scope.setattr(sqlite3, "connect", lambda *args, **kwargs: pytest.fail("status reread a database"))
            scope.setattr(Path, "read_bytes", lambda *args, **kwargs: pytest.fail("status reread a file"))
            scope.setattr(Path, "read_text", lambda *args, **kwargs: pytest.fail("status reread a file"))
            payload = client.get("/api/status").get_json()
        assert payload["market_data"]["published_history_snapshot_hash"] is None
        maintenance = payload["scoring_profile"]["maintenance"]
        assert len(maintenance) == 3
        assert {head["strategy"] for head in maintenance} == {"tomorrow", "d25"}
        assert len([head for head in maintenance if head["owned"]]) == 2
        assert not (tmp_path / "data/history").exists()
    finally:
        assert preloader.stop(wait=True).completed is True
    assert preloader.start() is False


def test_build_system_selects_an_explicit_scoring_profile_without_rewriting_config(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(threading.Thread, "start", lambda _thread: None)

    config_path = BuildStrategyProfileConfig(tmp_path, "v2")
    strategy_path = Path(json.loads(config_path.read_text(encoding="utf-8"))["strategy_config"])
    original = strategy_path.read_bytes()
    system = BuildSystem(config_path, scoring_profile="v2")
    status = system.app.test_client().get("/api/status").get_json()["scoring_profile"]

    assert status["profile_id"] == "v2"
    assert set(status["heads"]) == {"tomorrow", "d25"}
    assert all(head["is_enable"] is True for head in status["heads"].values())
    assert status["heads"]["tomorrow"]["model_id"] == "a" * 64
    assert status["heads"]["tomorrow"]["activation_basis"] == "trained_artifact"
    assert strategy_path.read_bytes() == original


def test_build_system_passes_project_training_root_for_v3(tmp_path, monkeypatch) -> None:
    from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
    from trader.recommendation.infra.scoring.profile_factory import LoadProductionD25Profile

    observed: list[Path] = []
    config_path = BuildStrategyProfileConfig(tmp_path, "v3")
    target = PredictionTarget(Strategy.D25, 100)
    v3_profile = LoadProductionD25Profile(tmp_path / "data/train", "v3", target, history_sessions=61)

    def load(training_root, profile, prediction_target, *, history_sessions):
        assert history_sessions == 61
        assert profile == "v3" and prediction_target == target
        observed.append(training_root)
        return v3_profile

    monkeypatch.setattr("trader.bootstrap.LoadProductionD25Profile", load)

    BuildSystem(config_path)

    assert observed == [tmp_path / "data/train"]


def test_published_reference_initialization_updates_quote_merge() -> None:
    from unittest.mock import Mock

    market_data = Mock()

    InitializeMarketReferences(market_data)

    market_data.references.initialize.assert_called_once_with()
    market_data.quotes.gateway.update_reference_observations.assert_called_once_with(
        market_data.references.security_observations.return_value
    )


def test_research_trace_initialization_is_fail_open() -> None:
    from unittest.mock import Mock

    trace = Mock()
    trace.initialize.side_effect = sqlite3.OperationalError("research database unavailable")

    assert InitializeIfAvailable(trace) is False

    trace.initialize.assert_called_once_with()


@pytest.mark.parametrize("preview", (False, True))
def test_runtime_status_exposes_and_degrades_on_research_observer_failure(preview) -> None:
    from unittest.mock import Mock

    scheduler = Mock()
    point_updated_at = datetime(2026, 8, 31, 14, 50, tzinfo=ZoneInfo("Asia/Shanghai"))
    point_key = SchedulePointKey("2026-08-31", SchedulePoint.AFTERNOON_FREEZE, "tomorrow")
    scheduler.status.return_value = SimpleNamespace(
        running=True,
        phase=SimpleNamespace(value="afternoon"),
        config_version="runtime:test",
        lanes=(),
        hybrid_lanes=(),
        task_lanes=(),
        cadence=CadencePlannerStatus(
            None,
            {},
            {},
            {point_key: SchedulePointState(SchedulePointStatus.COMPLETED, 1, point_updated_at)},
            (),
        ),
        observer=FreezeObserverStatus(
            capacity=16,
            accepting=True,
            thread_alive=True,
            running=False,
            depth=0,
            accepted_count=10,
            rejected_count=0,
            completed_count=10,
            consumer_failure_count=3,
            last_error_code="ResearchTraceCapacityError",
        ),
        company_research=ResearchRuntimeStatus(state="idle"),
        session=SimpleNamespace(generation=0, discontinuity_reason="startup"),
        strategy_error_codes=(),
        recent_errors=(),
        deepseek=Mock(),
        control_running=True,
        control_inflight=0,
        control_rejected_count=0,
        refresh_failure_count=0,
        freeze_failure_count=0,
        review_failure_count=0,
        overlay_publish_count=0,
        overlay_failure_count=0,
        local_publish_count=1,
        hybrid_publish_count=0,
        publish_rejection_count=0,
        observer_rejection_count=0,
        freeze_completed_count=0,
        seal_failure_count=0,
        settlement_completed_count=0,
        settlement_failure_count=0,
        last_error_code="",
        input_quality=(),
        publication_io=(),
        recommendation_round=None,
        last_finished_recommendation_round=None,
        preview_context=PreviewContext("status-preview", date(2026, 8, 28), point_updated_at) if preview else None,
        preview_state="failed" if preview else None,
        preview_error="production_model_contract_conflict" if preview else None,
        calendar=TradingCalendarRuntimeStatus(
            state="unknown",
            trade_date=None,
            is_trading_day=None,
            consecutive_failure_count=0,
            next_retry_at=None,
        ),
    )
    reviewer = Mock()
    reviewer.status.return_value = {
        "status": "ready",
        "budget": {"limit": 168, "used": 0, "remaining": 168},
    }
    market_health = Mock(
        return_value={
            "latest_source": "sina",
            "market_feature_rows": 5567,
            "market_quote_age": {"sample_count": 5567, "latest_source_time": "2026-08-24T09:40:00+08:00"},
        }
    )

    payload = RuntimeStatus(scheduler, reviewer, market_health)

    if preview:
        assert payload["run_mode"] == "preview"
        assert payload["market_trade_date"] == "2026-08-28"
        assert payload["market_as_of"] == "2026-08-28T15:00:00+08:00"
        assert payload["preview_started_at"] == point_updated_at.isoformat()
        assert payload["preview_state"] == "failed"
        assert payload["preview_error"] == "production_model_contract_conflict"
    else:
        assert {"run_mode", "market_trade_date", "market_as_of", "preview_state", "preview_error"}.isdisjoint(payload)
    assert payload["observer"]["consumer_failure_count"] == 3
    assert payload["company_research"]["state"] == "idle"
    assert payload["health"] == {"level": "degraded", "issue_count": 2 if preview else 1}
    assert payload["degraded_reasons"] == [
        "observer:ResearchTraceCapacityError",
        *(["preview:production_model_contract_conflict"] if preview else []),
    ]
    assert payload["last_error"] == "observer:ResearchTraceCapacityError"
    assert payload["scheduler"]["settlement_completed_count"] == 0
    assert payload["scheduler"]["settlement_failure_count"] == 0
    assert payload["scheduler"]["overlay_publish_count"] == 0
    assert payload["scheduler"]["overlay_failure_count"] == 0
    assert payload["scheduler"]["hybrid_lanes"] == []
    assert payload["scheduler"]["cadence"]["started_at"] is None
    assert payload["scheduler"]["calendar"] == {
        "state": "unknown",
        "trade_date": None,
        "is_trading_day": None,
        "consecutive_failure_count": 0,
        "next_retry_at": None,
        "generation": 0,
        "discontinuity_reason": "startup",
    }
    assert payload["scheduler"]["cadence"]["schedule_points"] == [
        {
            "trade_date": "2026-08-31",
            "schedule_point": "afternoon_freeze",
            "strategy": "tomorrow",
            "status": "completed",
            "attempt_count": 1,
            "updated_at": point_updated_at.isoformat(),
            "next_retry_at": None,
        }
    ]
    assert payload["scheduler"]["input_quality"] == {}
    assert payload["market_data"]["latest_source"] == "sina"
    assert payload["market_data"]["market_feature_rows"] == 5567
    market_health.assert_called_once_with()

    scheduler.status.return_value.observer = replace(scheduler.status.return_value.observer, last_error_code=None)
    for market_payload, input_failures in (
        ({"sources": {"company_evidence": {"last_error_code": "company_snapshot:sqlite_schema_unsupported"}}},
         ["company_snapshot:sqlite_schema_unsupported"]),
        ({"issuer_eligibility": {"integrity_ok": False}}, ["company_exclusions_unavailable"]),
        ({"history_maintenance_state": "failed"}, ["history_inputs_unavailable"]),
        ({"reference_publication": {"failure": "reference_unavailable"}}, ["reference_inputs_unavailable"]),
        ({"published_history_observation_failure": "private-cause"}, ["history_publication_observation_failed"]),
        ({"reference_publication": {"publication_observation_failure": "private-cause"}},
         ["reference_publication_observation_failed"]),
        ({"sources": {"company_evidence": {"publication_observation_failure": "private-cause"}}},
         ["company_publication_observation_failed"]),
        ({"status": "unavailable"}, ["market_health_unavailable"]),
        ({"sources": {"company_evidence": {"last_error_code": None}},
          "issuer_eligibility": {"integrity_ok": True}, "history_maintenance_state": "ready"}, []),
    ):
        market_health.return_value = market_payload
        payload = RuntimeStatus(scheduler, reviewer, market_health)
        assert payload["health"] == {
            "level": "degraded" if input_failures or preview else "normal",
            "issue_count": len(input_failures) + int(preview),
        }
        assert payload["degraded_reasons"] == [
            *(["preview:production_model_contract_conflict"] if preview else []), *input_failures,
        ]
        assert payload["last_error"] == next(iter(input_failures), None)
        assert "private-cause" not in str(payload["degraded_reasons"])


@pytest.mark.parametrize("profile_id", ("v1", "v2", "v3", "v5"))
@pytest.mark.parametrize("other_failure", (False, True))
def test_model_observation_health_is_owned_deduplicated_and_recovers_without_io(
    monkeypatch, profile_id: ScoringProfileId, other_failure: bool,
) -> None:
    from unittest.mock import Mock

    scheduler = Mock()
    scheduler.status.return_value = SchedulerRuntimeStatus(
        running=True, phase=MarketPhase.BEFORE_CLOSE, config_version="runtime:test",
        lanes=(), hybrid_lanes=(), task_lanes=(), cadence=CadencePlannerStatus(None, {}, {}, {}, ()),
        observer=FreezeObserverStatus(8, True, False, False, 0, 0, 0, 0, 0, ""),
        deepseek=Mock(), company_research=ResearchRuntimeStatus(state="idle"),
        control_running=True, control_inflight=0, control_rejected_count=0,
        refresh_failure_count=0, freeze_failure_count=0, review_failure_count=0,
        overlay_publish_count=0, overlay_failure_count=0, local_publish_count=0, hybrid_publish_count=0,
        publish_rejection_count=0, observer_rejection_count=0, freeze_completed_count=0, seal_failure_count=0,
        settlement_completed_count=0, settlement_failure_count=0, last_error_code="", strategy_error_codes=(),
        recent_errors=(), input_quality=(),
    )
    reviewer = Mock()
    reviewer.status.return_value = {"budget": {"available": True}}
    market = {"issuer_eligibility": {"integrity_ok": not other_failure}}
    head = ScoringHeadRuntimeStatus(
        is_enabled=True, profile_id=profile_id, model_id="test", model_hash="model-test", scoring_version="test",
        activation_basis="trained_artifact", historical_status="historical_unavailable", historical_failure_reasons=(),
        monitoring_mode="automatic_t1_outcome_settlement", automatic_model_update=False,
        loss_probability_status="not_modeled",
    )
    loaded = ModelPublicationIdentity(
        profile_id, Strategy.TOMORROW, "a" * 64, "b" * 64, date(2026, 11, 6), "c" * 64, "d" * 64,
    )
    failed = HeadTrainingStatus(
        profile_id, Strategy.TOMORROW, loaded, None, loaded=loaded, owned=True,
        publication_observation_failure="model_observation:RuntimeError private-payload",
    )
    d25_failed = replace(failed, strategy=Strategy.D25)
    foreign: ScoringProfileId = "v2" if profile_id != "v2" else "v3"
    ignored = (
        replace(failed, profile_id=foreign), replace(failed, owned=False),
        replace(failed, strategy=Strategy.LONG),
    )
    profile = ScoringProfileRuntimeStatus(
        profile_id, {Strategy.TOMORROW: head, Strategy.D25: head},
        (failed, *ignored, d25_failed, failed, replace(failed, publication_observation_failure=None)),
    )

    def forbidden_io(*_args, **_kwargs):
        pytest.fail("status must consume the in-memory observation only")

    monkeypatch.setattr("builtins.open", forbidden_io)
    monkeypatch.setattr(Path, "open", forbidden_io)
    monkeypatch.setattr(sqlite3, "connect", forbidden_io)
    other_reasons = ["company_exclusions_unavailable"] if other_failure else []
    payload = RuntimeStatus(scheduler, reviewer, lambda: market, profile)
    assert payload["health"] == {"level": "degraded", "issue_count": 2 + int(other_failure)}
    assert payload["degraded_reasons"] == [
        *other_reasons, "tomorrow:model_publication_observation_failed", "d25:model_publication_observation_failed",
    ]
    assert payload["last_error"] == next(iter(other_reasons), "tomorrow:model_publication_observation_failed")
    assert "private-payload" not in str(payload["degraded_reasons"])
    assert all(not item.restart_required for item in profile.maintenance if item.owned and item.profile_id == profile_id)

    partial = replace(profile, maintenance=(
        replace(failed, publication_observation_failure=None), *ignored, d25_failed,
    ))
    payload = RuntimeStatus(scheduler, reviewer, lambda: market, partial)
    assert payload["health"] == {"level": "degraded", "issue_count": 1 + int(other_failure)}
    assert payload["degraded_reasons"] == [*other_reasons, "d25:model_publication_observation_failed"]
    recovered = replace(partial, maintenance=tuple(
        replace(item, publication_observation_failure=None)
        if item.owned and item.profile_id == profile_id else item for item in partial.maintenance
    ))
    payload = RuntimeStatus(scheduler, reviewer, lambda: market, recovered)
    assert payload["health"] == {
        "level": "degraded" if other_failure else "normal", "issue_count": int(other_failure),
    }
    assert payload["degraded_reasons"] == other_reasons
    assert payload["last_error"] == next(iter(other_reasons), None)
    assert all(
        item.loaded == item.disk == loaded
        for item in recovered.maintenance if item.owned and item.profile_id == profile_id
    )
    assert (
        payload["scoring_profile"]["maintenance"][1]["publication_observation_failure"]
        == failed.publication_observation_failure
    )


def test_runtime_status_serializes_typed_input_quality_for_web_cards() -> None:
    source_time = datetime(2026, 8, 24, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    stage_snapshots = tuple(
        PipelineStageSnapshot(
            stage=stage,
            stage_order=index,
            input_batch_id="pipeline:test",
            output_batch_id="pipeline:test",
            as_of=source_time,
            state=StageState.READY,
            input_count=1,
            output_count=1,
            rejected_count=0,
            pending_count=0,
            failed_count=0,
            reasons=(),
            source_health=SourceHealth(SourceHealthState.READY, 1, 1, source_time, 0.0),
            latency_ms=1,
            degraded=False,
        )
        for index, stage in enumerate(PipelineStage, start=1)
    )
    status = InputQualityStatus(
        strategy=Strategy.TOMORROW,
        status="not_ready",
        publishable=False,
        summary=SupplySummary(
            trade_date=date(2026, 8, 24),
            quote_total_count=360,
            quote_covered_count=352,
            quote_missing_count=8,
            security_identity_missing_count=286,
            latest_quote_source="tencent",
            latest_quote_source_time=source_time,
            highest_final_score=74.25,
        ),
        pipeline=RecommendationPipelineStatus(
            current_stage="action_publish",
            stages=tuple(
                PipelineStageStatus(
                    stage.value,
                    "completed",
                    1,
                    1,
                    duration_ms=135,
                    rejected_count=0,
                    pending_count=0,
                    failed_count=0,
                    not_selected_count=0,
                )
                for stage in PipelineStage
            ),
            stage_snapshots=stage_snapshots,
            elapsed_ms=1250,
        ),
        stage_snapshots=stage_snapshots,
        population_count=500,
        candidate_count=360,
        candidate_feature_count=352,
        security_master_covered_count=74,
        strategy_history_total=400,
        history_covered_count=370,
        history_coverage_ratio=370 / 400,
        history_required_sessions=61,
        candidate_feature_coverage_ratio=352 / 360,
        security_master_coverage_ratio=74 / 360,
        candidate_optional_reason_counts=(("missing_listing_date", 221), ("missing_listing_age_sessions", 65)),
        primary_blocker="security_master_coverage_incomplete",
    )

    payload = InputQualityPayload((status,))

    assert payload["tomorrow"]["summary"] == {
        "trade_date": "2026-08-24",
        "quote_total_count": 360,
        "quote_covered_count": 352,
        "quote_missing_count": 8,
        "security_identity_missing_count": 286,
        "latest_quote_source": "tencent",
        "latest_quote_source_time": source_time.isoformat(),
        "highest_final_score": 74.25,
    }
    pipeline = payload["tomorrow"]["pipeline"]
    assert pipeline["current_stage"] == "action_publish"
    assert pipeline["elapsed_ms"] == 1250
    stages = {stage["key"]: stage for stage in pipeline["stages"]}
    assert tuple(stages) == tuple(stage.value for stage in PipelineStage)
    assert stages["local_data"]["duration_ms"] == 135
    assert stages["fixed_selection"]["not_selected_count"] == 0
    assert payload["tomorrow"]["history_required_sessions"] == 61
    assert payload["tomorrow"]["strategy_history_total"] == 400
    assert payload["tomorrow"]["history_covered_count"] == 370
    snapshots = payload["tomorrow"]["stage_snapshots"]
    assert [stage["stage"] for stage in snapshots] == [stage.value for stage in PipelineStage]
    assert snapshots[-1]["stage"] == "action_publish"
    assert payload["tomorrow"]["candidate_optional_reason_counts"] == {
        "missing_listing_age_sessions": 65,
        "missing_listing_date": 221,
    }
    assert "supply_funnel" not in payload["tomorrow"]
    assert "asdict(status.pipeline)" not in (
        PROJECT_ROOT / "src/trader/recommendation/infra/status_projection.py"
    ).read_text(encoding="utf-8")


def test_bootstrap_wires_real_outcome_settlement_without_eager_database_write(tmp_path) -> None:
    system = BuildSystem(BuildBootstrapConfig(tmp_path))

    assert type(system.scheduler._dependencies.settlement).__name__ == "OutcomeSettlementAdapter"
    assert not (tmp_path / "runtime" / "research" / "outcomes.sqlite3").exists()
