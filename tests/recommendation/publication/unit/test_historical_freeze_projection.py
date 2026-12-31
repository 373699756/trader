"""Original baseline bytes remain historical evidence, without current adoption."""

import base64
import hashlib
import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest

from tests.helpers.recommendation.publication.freeze_identity import BuildFreezePipeline
from tests.helpers.recommendation.publication.freeze_records import BuildCommittedRecord
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.http_api.response.freeze_projection import SerializeEvent
from trader.http_api.route_services import UnifiedWebServices
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import HistoricalFreezeObservation
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import (
    UnifiedFreezeIndex,
    UnifiedProfilePair,
)
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, FreezeOverlay
from trader.recommendation.domain.publication.historical_pipeline import HistoricalPipelineAudit, HistoricalStageStatus
from trader.recommendation.domain.publication.model_use import ModelUse, PredictionDates
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import WEIGHTED_EVIDENCE_SCORE_SCALE
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes, CommittedRecordFromBytes
from trader.recommendation.infra.persistence.freeze_records import ReportSettlementHistory, SQLiteFreezeRecords
from trader.recommendation.infra.persistence.freeze_trace_index import SQLiteFreezeTraceIndex, _observation_from_bytes
from trader.recommendation.infra.persistence.historical_freeze_codec import HistoricalRecordFromBytes
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.training.application.research_audit import (
    CommittedResearchAudit,
    HasCompleteResearchEvidence,
    HistoricalResearchAudit,
)
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.web import CreateApp

_FIXTURE = Path(__file__).parents[3] / "fixtures/recommendation/history_553e9cc0.json"


def _saved():
    return json.loads(_FIXTURE.read_text())


def test_original_writer_bytes_hashes_and_missing_fields_are_not_rebuilt():
    saved = _saved()
    original = base64.b64decode(saved["record_base64"])
    assert hashlib.sha256(original).hexdigest() == saved["record_sha256"]
    projection = HistoricalRecordFromBytes(original)
    raw = json.loads(original)
    assert "score_ledger" not in raw["freeze"]["items"][0]
    assert projection.record_bytes == original
    assert projection.freeze.version == raw["freeze_version"]
    assert projection.freeze.content_hash == raw["freeze_hash"]
    assert projection.payload_hash == raw["payload_hash"] and projection.version == raw["version"]
    assert projection.freeze.pipeline is None
    assert not isinstance(projection, CommittedFreezeRecord)
    with pytest.raises(ValueError):
        CommittedRecordFromBytes(original)
    with pytest.raises(ValueError, match="historical"):
        CommittedFreezeRecord(projection.freeze, projection.committed_at, projection.commit_kind)


def test_settlement_scans_past_original_writer_bytes_on_every_pass(tmp_path, caplog):
    policy = SQLitePolicyFixture()
    path = tmp_path / "freeze.sqlite3"
    freezes = SQLiteFreezeRecords(path, sqlite_policy=policy)
    freezes.initialize()
    saved = _saved()
    original = base64.b64decode(saved["record_base64"])
    historical = HistoricalRecordFromBytes(original)
    with SQLiteSession(path, sqlite_policy=policy) as connection:
        connection.run(next(line for line in saved["freeze_sql_dump"].splitlines()
                            if line.startswith('INSERT INTO "freeze_record"')))
    template = BuildCommittedRecord()
    day = template.committed_at.replace(hour=15, minute=0) + timedelta(days=1)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    item = template.freeze.items[0]
    current = CommittedFreezeRecord(replace(
        template.freeze, trade_date=day.date(), observed_at=day, is_formal=True,
        input_versions=(
            ("prediction_target", target.identity), ("native", "current"),
            ("scoring_profile", "v1"), ("score_scale", WEIGHTED_EVIDENCE_SCORE_SCALE),
            ("score_model", "current"), ("score_model_id", "current"), ("score_contract_hash", "current"),
            ("tomorrow_close_evidence", "official-close:current"),
        ),
        items=(replace(
            item,
            quote=replace(item.quote, source_time=day),
            tomorrow_probability=0.0,
            downside_probability=0.75,
            neutral_probability=0.25,
        ),),
    ), day, "scheduled")
    freezes.commit(current)
    index = SQLiteOutcomeEvidenceIndex(tmp_path / "outcomes", freezes, sqlite_policy=policy)
    ReportSettlementHistory((freezes, freezes), lambda: False)
    for _ in range(2):
        assert [item.snapshot_id for item in index.pending_tomorrow_targets(limit=10)] == [current.version]
        assert not index.pending_outcome_targets(limit=10)
    assert caplog.text.count("1 条历史记录仅供查看") == 1
    assert historical.trade_date.isoformat() not in caplog.text
    assert saved["record_sha256"] not in caplog.text
    with pytest.raises(FreezeRecordUnavailableError):
        freezes.load(Strategy.TOMORROW, historical.trade_date)
    assert freezes.load_history(Strategy.TOMORROW, historical.trade_date).record_bytes == original

    with SQLiteSession(path, sqlite_policy=policy) as connection:
        connection.run("UPDATE freeze_record SET record_bytes=? WHERE freeze_id=?", (b"broken", historical.version))
    assert [item.snapshot_id for item in index.pending_tomorrow_targets(limit=10)] == [current.version]
    assert "冻结记录校验失败" in caplog.text and historical.trade_date.isoformat() in caplog.text
    with SQLiteSession(path, sqlite_policy=policy) as connection:
        connection.run("DROP TABLE freeze_record")
    with pytest.raises(FreezeRecordUnavailableError):
        index.pending_tomorrow_targets(limit=10)


def test_old_file_is_read_only_and_current_writer_refuses_before_mutation(tmp_path):
    saved = _saved()
    path = tmp_path / "history.sqlite3"
    with SQLiteSession(path, sqlite_policy=SQLitePolicyFixture()) as connection:
        for statement in saved["freeze_sql_dump"].splitlines():
            connection.run(statement)
    before = path.read_bytes()
    reader = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    projection = reader.load_history(Strategy.TOMORROW, date(2026, 8, 11))
    assert projection is not None and projection.record_bytes == base64.b64decode(saved["record_base64"])
    assert reader.list_dates(Strategy.TOMORROW) == (date(2026, 8, 11),)
    with pytest.raises(FreezeRecordUnavailableError):
        reader.initialize()
    assert path.read_bytes() == before
    assert reader.load_history(Strategy.TOMORROW, date(2026, 8, 11)) == projection


@pytest.mark.parametrize("field", ["freeze_hash", "payload_hash", "freeze_version", "version"])
def test_original_identity_or_hash_corruption_is_rejected(field):
    raw = json.loads(base64.b64decode(_saved()["record_base64"]))
    raw[field] = "corrupt"
    with pytest.raises(ValueError):
        HistoricalRecordFromBytes(json.dumps(raw).encode())


def test_current_bytes_are_strict_and_history_cannot_be_committed(tmp_path):
    original = BuildCommittedRecord()
    current = replace(original, freeze=replace(original.freeze, pipeline=BuildFreezePipeline()))
    payload = CommittedRecordBytes(current)
    assert CommittedRecordBytes(CommittedRecordFromBytes(payload)) == payload
    raw = json.loads(payload)
    assert "schema_version" not in raw and "schema_version" not in raw["freeze"] and "fusion_version" not in raw["freeze"]
    historical = HistoricalRecordFromBytes(payload)
    target = SQLiteFreezeRecords(tmp_path / "current.sqlite3", sqlite_policy=SQLitePolicyFixture())
    target.initialize()
    with pytest.raises(ValueError, match="history"):
        target.commit(historical)
    assert target.load(Strategy.TOMORROW, current.trade_date) is None
    target.commit(current)
    assert target.recover().quarantined == 0


def _old_stage_graph():
    stages = ("input_readiness", "dynamic_filter", "board_cross_section", "strategy_history", "model_input",
              "candidate_score", "board_limit", "candidate_refresh", "input_coverage", "evidence_score",
              "model_cost_gate", "local_score", "deepseek_review", "fusion", "action_gate", "concentration")
    return HistoricalPipelineAudit("concentration", tuple(
        HistoricalStageStatus(key, "completed", 1, 1, (), None, (), ()) for key in stages
    ))


def test_saved_old_stage_graph_cannot_be_attached_to_a_current_freeze():
    with pytest.raises(ValueError, match="current pipeline stage graph"):
        replace(BuildCommittedRecord().freeze, pipeline=_old_stage_graph())


def test_resigning_an_old_stage_graph_does_not_make_it_a_current_payload():
    raw = json.loads(CommittedRecordBytes(BuildCommittedRecord()))
    graph = _old_stage_graph()
    raw["freeze"]["pipeline"] = {
        "current_stage": graph.current_stage,
        "stages": [{"key": item.key, "state": item.state, "input_count": 1, "output_count": 1,
                    "metric_ranges": [], "threshold": None, "facets": [], "reason_counts": []} for item in graph.stages],
    }
    raw["freeze_hash"] = CanonicalDigest(raw["freeze"])
    raw["payload_hash"] = CanonicalDigest({key: value for key, value in raw.items() if key not in {"payload_hash", "version"}})
    with pytest.raises(ValueError, match="current pipeline stage graph"):
        CommittedRecordFromBytes(json.dumps(raw).encode())


@pytest.mark.parametrize("field", ["is_formal", "risk_details", "score_ledger"])
def test_current_payload_cannot_omit_saved_empty_fields_while_retaining_its_complete_hash(field):
    raw = json.loads(CommittedRecordBytes(BuildCommittedRecord()))
    target = raw["freeze"] if field == "is_formal" else raw["freeze"]["items"][0]
    target.pop(field)
    with pytest.raises(ValueError, match="complete canonical structure"):
        CommittedRecordFromBytes(json.dumps(raw).encode())


def test_real_history_get_preserves_missing_statistics_as_unknown(tmp_path):
    saved = _saved()
    path = tmp_path / "history.sqlite3"
    with SQLiteSession(path, sqlite_policy=SQLitePolicyFixture()) as connection:
        for statement in saved["freeze_sql_dump"].splitlines():
            connection.run(statement)
    before = path.read_bytes()
    history = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    historical = HistoricalRecordFromBytes(base64.b64decode(saved["record_base64"]))

    class Clock:
        def now(self):
            return historical.committed_at + timedelta(days=1)

    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), history, Clock())
    app = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {}))
    response = app.test_client().get("/api/freezes/tomorrow/history?date=2026-08-11")
    assert response.status_code == 200
    body = response.get_json()
    assert body["coverage"]["candidate_count"] is None
    assert body["coverage"]["evaluated_count"] is None
    assert body["coverage"]["rejected_count"] is None
    assert body["selection_diagnostics"] is None
    assert body["coverage"]["selected_count"] == 1
    assert body["items"][0]["rank"] == 1
    assert body["model_quality"] is None and body["prediction_dates"] == []
    assert path.read_bytes() == before


def test_fixed_slope_and_weak_validation_follow_ranked_seats_into_formal_history(tmp_path):
    template = BuildCommittedRecord(Strategy.D25)
    at = template.freeze.observed_at
    calendar = (at.date(), *(at.date() + timedelta(days=n) for n in (1, 2, 3, 6, 7)))
    assert PredictionDates(Strategy.TOMORROW, at.date(), calendar) == calendar[1:2]
    assert PredictionDates(Strategy.D25, at.date(), calendar[:-1]) == ()
    model = ModelUse(
        "b" * 64, ModelQuality(
            at - timedelta(days=1), at.date() - timedelta(days=2), at.date() - timedelta(days=7),
            ProbabilityCalibration("fixed_negative", -0.18, -1.2, 1.0, 100, 25, 0.25, False),
            at.date() - timedelta(days=30), at.date() - timedelta(days=7), 100, 0.26, 0.20, True,
        ), at, at, template.freeze.items[0].quote.source_time, PredictionDates(Strategy.D25, at.date(), calendar),
    )
    first = replace(template.freeze, input_versions=(("score_model", f"fixture:{model.model_hash}"),), model_use=model)
    index = UnifiedFreezeIndex()
    drafts = UnifiedFreezeDraftIndex()

    def publish_batch(candidate, expected):
        overlay = FreezeOverlay(candidate.strategy, candidate.trade_date, candidate.version, candidate.observed_at,
                                tuple(item.quote for item in candidate.items), sequence=1)
        pair = UnifiedProfilePair("v3", index, (candidate,), (overlay,), (expected,))
        return UnifiedFreezeIndex.publish_scored_batch((pair,))

    assert publish_batch(first, None).accepted
    later = at + timedelta(minutes=1)
    competing = replace(first, observed_at=later, sequence=first.sequence + 1,
                        model_use=replace(model, generated_at=later, adopted_at=later))
    assert publish_batch(competing, first.version).reason == "cas_mismatch"
    adopted = index.model_adopted_at(Strategy.D25, model.model_hash)
    assert adopted == at
    next_round = replace(competing, model_use=replace(model, generated_at=later, adopted_at=adopted))
    assert drafts.publish(next_round).accepted
    second = publish_batch(next_round, first.version)
    assert second.accepted and second.events[0][1][0].projection is next_round
    streamed = SerializeEvent(UnifiedFreezeEventStream().publish_batch(2, second.events))["profiles"]["v3"]["d25"]
    assert streamed["model_hash"] == model.model_hash and streamed["model_adopted_at"] == at.isoformat()
    assert streamed["generated_at"] == later.isoformat()
    assert index.snapshot(Strategy.D25).current is drafts.snapshot(Strategy.D25)
    hybrid = replace(next_round, stage="hybrid", sequence=next_round.sequence + 1, parent_version=next_round.version)
    overlay = FreezeOverlay(Strategy.D25, hybrid.trade_date, hybrid.version, later, (hybrid.items[0].quote,), sequence=1)
    reviewed = index.publish_scored(hybrid, overlay, expected_version=next_round.version)
    assert reviewed.accepted and reviewed.event.projection is hybrid
    assert index.snapshot(Strategy.D25).current.model_use is next_round.model_use
    close = at.replace(hour=15, minute=0)
    seal = index.seal_for_freeze(Strategy.D25, boundary_at=close)
    assert seal.accepted and seal.freeze.model_use.adopted_at == at
    assert seal.freeze.model_use.generated_at == later
    assert seal.freeze.items == first.items
    saved = CommittedFreezeRecord(seal.freeze, close, "scheduled")
    assert CommittedRecordFromBytes(CommittedRecordBytes(saved)) == saved
    restarted = UnifiedFreezeIndex()
    assert restarted.restore_formal(saved)
    assert restarted.model_adopted_at(Strategy.D25, model.model_hash) == at
    history = SQLiteFreezeRecords(tmp_path / "history.sqlite3", sqlite_policy=SQLitePolicyFixture())
    history.initialize()
    history.commit(saved)

    class Clock:
        def now(self):
            return close + timedelta(days=1)

    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), history, Clock())
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    body = client.get(f"/api/freezes/d25/history?date={at.date().isoformat()}").get_json()
    assert body["frozen"] and body["items"][0]["rank"] == 1
    assert body["prediction_dates"] == [d.isoformat() for d in calendar[2:]]
    assert body["model_quality"]["calibration"]["method"] == "fixed_negative"
    assert body["model_hash"] == model.model_hash
    assert body["model_quality"] == streamed["model_quality"]
    assert body["model_quality"]["brier"] > body["model_quality"]["baseline_brier"]
    assert body["model_adopted_at"] == at.isoformat() and body["generated_at"] == later.isoformat()
    assert body["quote_as_of"] == model.quote_as_of.isoformat()


def test_historical_row_identity_mismatch_is_rejected_without_quarantine(tmp_path):
    saved = _saved()
    path = tmp_path / "history.sqlite3"
    with SQLiteSession(path, sqlite_policy=SQLitePolicyFixture()) as connection:
        for statement in saved["freeze_sql_dump"].splitlines():
            connection.run(statement)
        connection.run("UPDATE freeze_record SET freeze_id='mismatched_original_index'")
    before = path.read_bytes()
    reader = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    with pytest.raises(FreezeRecordUnavailableError, match="identity mismatch"):
        reader.load_history(Strategy.TOMORROW, date(2026, 8, 11))
    assert path.read_bytes() == before
    with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=SQLitePolicyFixture()) as connection:
        row = connection.run("SELECT status,record_bytes FROM freeze_record").require_one()
        assert row[0] == "committed" and row[1] == base64.b64decode(saved["record_base64"])


def test_original_complete_research_evidence_is_verified_without_a_new_audit_hash():
    saved = _saved()
    payload = base64.b64decode(saved["event_base64"])
    historical = _observation_from_bytes(payload, saved["event_hash"])
    assert isinstance(historical, HistoricalFreezeObservation)
    assert isinstance(historical.research_audit, HistoricalResearchAudit)
    assert not isinstance(historical.research_audit, CommittedResearchAudit)
    assert historical.event_bytes == payload and historical.event_hash == saved["event_hash"]
    assert HasCompleteResearchEvidence(historical.research_audit)


def test_original_missing_research_population_stays_unrecorded_and_unwritable(tmp_path):
    saved = _saved()
    payload = base64.b64decode(saved["legacy_event_base64"])
    historical = _observation_from_bytes(payload, saved["legacy_event_hash"])
    audit = historical.research_audit
    assert isinstance(audit, HistoricalResearchAudit)
    assert audit.input_observed_at is None and audit.point_in_time_population is None
    assert audit.point_in_time_population_hash is None and not HasCompleteResearchEvidence(audit)
    with pytest.raises(ValueError, match="read-only"):
        SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture()).record(historical)
    assert not tuple(tmp_path.iterdir())
