from __future__ import annotations

import base64
import json
from dataclasses import fields, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.publication.freeze_identity import BuildScoredFreeze
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord
from trader.entrypoints.cli import Main
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import (
    SQLiteConnectionOptions,
    SQLiteParameters,
    SQLiteResult,
    SQLiteSession,
    SQLiteTransaction,
)
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import (
    BuildFreezeCommitted,
    FreezeCommitted,
    FreezeObservation,
    HistoricalFreezeObservation,
)
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import (
    CommitKind,
    CommittedFreezeRecord,
    FormalScoredFreeze,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.freeze_trace_index import (
    ResearchTraceConflictError,
    ResearchTraceLimits,
    SQLiteFreezeTraceIndex,
    _observation_from_bytes,
)
from trader.recommendation.infra.persistence.historical_freeze_codec import HistoricalRecordFromBytes
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.trace_capacity import ResearchTraceCapacityError
from trader.recommendation.infra.persistence.trace_codec import (
    DEFAULT_DECODED_PAYLOAD_BYTES,
    DecodedPayloadBytes,
    PersistedPayloadBytes,
)
from trader.recommendation.infra.persistence.trace_projection import ObservationBytes
from trader.training.application.company_replay import CompanyReplayInputAudit
from trader.training.application.freeze_selection_audit import ReviewFrozenSelection
from trader.training.application.research_audit import (
    CommittedResearchAudit,
    HasCompleteResearchEvidence,
    HistoricalResearchAudit,
    PointInTimePopulationHash,
    ResearchCandidateAudit,
    ResearchDecisionAudit,
    ResearchFreezeCandidateAudit,
    ResearchFreezeSetAudit,
    ResearchPopulationAudit,
)
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.infra.research.baseline_freezes import CheckedBaselineFreeze
from trader.training.infra.research.company_replay_evidence import CompanyReplayEvidenceReader
from trader.training.infra.research.company_replay_freezes import ReadReplayBaseline, _formal_evidence
from trader.training.infra.research.research_trace_index import ResearchTraceIndex


def _assert_original_observation(
    saved: HistoricalFreezeObservation | None, original: FreezeObservation,
) -> HistoricalFreezeObservation:
    assert isinstance(saved, HistoricalFreezeObservation)
    for field in fields(saved.event):
        assert getattr(saved.event, field.name) == getattr(original.event, field.name)
    if original.research_audit is None:
        assert saved.research_audit is None
    else:
        assert isinstance(saved.research_audit, HistoricalResearchAudit)
        for field in fields(saved.research_audit):
            assert getattr(saved.research_audit, field.name) == getattr(original.research_audit, field.name)
    assert saved.event_hash == sha256(ObservationBytes(original)).hexdigest()
    return saved


def _original_historical_observation(key: str) -> HistoricalFreezeObservation:
    path = Path(__file__).parents[3] / "fixtures/recommendation/history_553e9cc0.json"
    fixture = json.loads(path.read_text(encoding="utf-8"))
    payload = base64.b64decode(fixture[f"{key}_base64"])
    observation = _observation_from_bytes(payload, fixture[f"{key}_hash"])
    assert observation.event_bytes == payload
    assert observation.event_hash == fixture[f"{key}_hash"]
    original = json.loads(DecodedPayloadBytes(payload, maximum_bytes=DEFAULT_DECODED_PAYLOAD_BYTES))
    assert isinstance(observation.research_audit, HistoricalResearchAudit)
    assert observation.research_audit.content_hash == original["research_audit"]["content_hash"]
    return observation


def _persistent_event(value: ScoredFreeze) -> FreezeCommitted:
    return FreezeObservation(BuildFreezeCommitted(value), None).materialize().event


def test_summary_reuses_unchanged_partition_and_observes_external_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from trader.infra.sqlite_connection import SQLiteConnection

    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.record(FreezeObservation(_persistent_event(BuildScoredFreeze()), None))
    assert evidence.status().retained == 1
    statements: list[str] = []
    original = SQLiteConnection.run

    def observe(connection: SQLiteConnection, sql: str, parameters: SQLiteParameters = ()) -> SQLiteResult:
        statements.append(sql)
        return original(connection, sql, parameters)

    monkeypatch.setattr(SQLiteConnection, "run", observe)
    assert evidence.status().retained == 1
    assert not any("FROM committed_events" in sql for sql in statements)
    external = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    external.record(FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=2)), None))
    statements.clear()
    assert evidence.status().retained == 2
    assert sum("GROUP BY trade_date" in sql for sql in statements) == 1


@pytest.mark.parametrize("limit", ("physical_trade_date_bytes", "physical_total_bytes"))
def test_physical_capacity_rejection_preserves_old_audit_and_allows_duplicate(tmp_path: Path, limit: str) -> None:
    first = FreezeObservation(_persistent_event(BuildScoredFreeze()), None)
    existing = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    existing.record(first)
    restricted = SQLiteFreezeTraceIndex(tmp_path, limits=replace(ResearchTraceLimits(), **{limit: 1}), sqlite_policy=SQLitePolicyFixture())
    restricted.record(first)
    with pytest.raises(ResearchTraceCapacityError, match="physical"):
        restricted.record(FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=2)), None))
    _assert_original_observation(existing.get(first.event.freeze_version), first)
    assert existing.status().retained == 1


def test_physical_capacity_counts_wal_and_rejects_before_partition_creation(tmp_path: Path) -> None:
    from trader.recommendation.infra.persistence.trace_capacity import TracePhysicalBudget

    database = tmp_path / "audit.sqlite3"
    database.write_bytes(b"a" * 4096)
    wal = tmp_path / "audit.sqlite3-wal"
    wal.write_bytes(b"b" * 16384)
    with pytest.raises(ResearchTraceCapacityError, match="physical partition"):
        TracePhysicalBudget(8192, 65536).require((database,), database)
    hardlink = tmp_path / "same.sqlite3"
    hardlink.hardlink_to(database)
    physical = sum(max(path.stat().st_size, getattr(path.stat(), "st_blocks", 0) * 512) for path in (database, wal))
    TracePhysicalBudget(physical, physical).require((database, hardlink), database)
    limited = SQLiteFreezeTraceIndex(tmp_path / "limited", limits=ResearchTraceLimits(physical_total_bytes=1), sqlite_policy=SQLitePolicyFixture())
    with pytest.raises(ResearchTraceCapacityError, match="physical total"):
        limited.record(FreezeObservation(_persistent_event(BuildScoredFreeze()), None))
    assert not tuple((tmp_path / "limited").rglob("*.sqlite3"))


def test_physical_commit_admission_rolls_back_index_and_payload_growth(tmp_path: Path) -> None:
    from trader.recommendation.infra.persistence.trace_capacity import TracePhysicalBudget

    database = tmp_path / "audit.sqlite3"
    with SQLiteSession(database, SQLiteConnectionOptions(journal_mode="WAL")) as conn, SQLiteTransaction(conn):
        conn.run("CREATE TABLE audit (id INTEGER PRIMARY KEY, event_bytes BLOB)")
        conn.run("CREATE INDEX payload_idx ON audit(event_bytes)")
        conn.run("INSERT INTO audit VALUES(1, 'old')")
    size_before = database.stat().st_size
    with pytest.raises(ResearchTraceCapacityError, match="physical"):
        with SQLiteSession(database) as conn, SQLiteTransaction(conn, immediate=True):
            conn.run("PRAGMA cache_spill=OFF")
            conn.run("INSERT INTO audit VALUES(2, zeroblob(262144))")
            TracePhysicalBudget(131072, 131072).require_commit(conn, (database,), database)
    with SQLiteSession(database, SQLiteConnectionOptions(read_only=True)) as conn:
        row = conn.run("SELECT COUNT(*) FROM audit").fetchone()
        assert row is not None and row[0] == 1
    assert database.stat().st_size == size_before


def test_committed_event_trace_survives_restart_and_replays_idempotently(tmp_path: Path) -> None:
    event = _persistent_event(BuildScoredFreeze())
    audit = _audit(event.freeze_version, event.freeze_hash)
    observation = FreezeObservation(event, audit)
    first = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    first.initialize()

    first.record(observation)
    first.record(observation)

    reopened = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    reopened.initialize()
    saved = _assert_original_observation(reopened.get(event.freeze_version), observation)
    assert reopened.list_trade_dates(limit=4) == (event.trade_date,)
    assert reopened.list_by_trade_date(event.trade_date) == (saved,)
    assert reopened.status().retained == 1
    assert first.status().duplicate == 1


def test_hybrid_audit_requires_matching_persisted_parent_on_write_and_read(tmp_path: Path) -> None:
    local, hybrid = _paired_observations()
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.record(local)
    evidence.record(hybrid)
    evidence.record(hybrid)

    reopened = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    original = _assert_original_observation(reopened.get(hybrid.event.freeze_version), hybrid)
    assert isinstance(original.research_audit, HistoricalResearchAudit)
    assert not HasCompleteResearchEvidence(original.research_audit)
    assert original in reopened.list_by_trade_date(local.event.trade_date)
    assert evidence.status().duplicate == 1

    database = tmp_path / "traces" / f"{local.event.trade_date.isoformat()}.sqlite3"
    with SQLiteSession(database) as connection, SQLiteTransaction(connection):
        connection.run("DELETE FROM committed_events WHERE freeze_id = ?", (local.event.freeze_version,))

    without_parent = replace(original, research_audit=None)
    assert reopened.get(hybrid.event.freeze_version) == without_parent
    assert reopened.list_by_trade_date(hybrid.event.trade_date) == (without_parent,)


@pytest.mark.parametrize("parent_state", ("missing", "without_audit", "different_population", "different_candidates"))
def test_hybrid_event_survives_unverified_parent_and_repeats_first_wins(tmp_path: Path, parent_state: str) -> None:
    local, hybrid = _paired_observations()
    assert isinstance(local.research_audit, CommittedResearchAudit)
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    if parent_state == "without_audit":
        evidence.record(replace(local, research_audit=None))
    elif parent_state == "different_population":
        population = (replace(local.research_audit.point_in_time_population[0], data_version="other-input"),)
        evidence.record(replace(local, research_audit=replace(
            local.research_audit, point_in_time_population=population,
            point_in_time_population_hash=PointInTimePopulationHash(population),
        )))
    elif parent_state == "different_candidates":
        candidates = (replace(local.research_audit.passed_candidates[0], candidate_score=85.0),)
        evidence.record(replace(local, research_audit=replace(local.research_audit, passed_candidates=candidates)))

    evidence.record(hybrid)
    original = _assert_original_observation(
        evidence.get(hybrid.event.freeze_version), replace(hybrid, research_audit=None),
    )
    if parent_state == "missing":
        evidence.record(local)
    evidence.record(hybrid)
    assert evidence.get(hybrid.event.freeze_version) == original
    assert evidence.status().duplicate == 1


def _paired_observations() -> tuple[FreezeObservation, FreezeObservation]:
    local = _persistent_event(BuildScoredFreeze())
    local_audit = _point_in_time_audit(local.freeze_version, local.freeze_hash, local.observed_at)
    hybrid = _persistent_event(BuildScoredFreeze(sequence=2, stage="hybrid", parent_version=local.freeze_version))
    assert hybrid.freeze_hash is not None
    hybrid_audit = replace(
        local_audit,
        freeze_version=hybrid.freeze_version,
        freeze_hash=hybrid.freeze_hash,
        research_shadow=replace(local_audit.research_shadow, freeze_version=hybrid.freeze_version),
        shadow_mode="reused_facts",
        point_in_time_population=(),
    )
    return FreezeObservation(local, local_audit), FreezeObservation(hybrid, hybrid_audit)


def test_saved_missing_population_is_read_only_and_ineligible_for_current_training(tmp_path: Path) -> None:
    historical = _original_historical_observation("legacy_event")
    audit = historical.research_audit
    assert isinstance(audit, HistoricalResearchAudit)
    assert audit.input_observed_at is None
    assert audit.point_in_time_population is None
    assert audit.point_in_time_population_hash is None
    assert not HasCompleteResearchEvidence(audit)
    assert ResearchTraceIndex(lambda _day: (historical,)).latest_point_in_time_observation(
        historical.event.trade_date, historical.event.strategy
    ) is None
    index = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    pytest.raises(ValueError, index.record, historical).match("read-only")
    assert not tuple(tmp_path.iterdir())


def test_saved_complete_population_is_available_at_its_original_cutoff_and_hash() -> None:
    historical = _original_historical_observation("event")
    assert isinstance(historical.research_audit, HistoricalResearchAudit)
    assert HasCompleteResearchEvidence(historical.research_audit)
    selected = ResearchTraceIndex(lambda _day: (historical,)).latest_point_in_time_observation(
        historical.event.trade_date, historical.event.strategy
    )
    assert selected == historical
    assert not isinstance(selected, FreezeObservation)


def test_point_in_time_population_survives_restart_and_obeys_cutoff(tmp_path: Path) -> None:
    before = replace(
        BuildScoredFreeze(sequence=1),
        observed_at=datetime(2026, 8, 11, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    before_event = _persistent_event(before)
    before_audit = _point_in_time_audit(before_event.freeze_version, before_event.freeze_hash, before.observed_at)
    before_observation = FreezeObservation(before_event, before_audit)
    late = replace(
        before,
        sequence=2,
        observed_at=datetime(2026, 8, 11, 15, 0, 1, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    late_event = _persistent_event(late)
    late_observation = FreezeObservation(
        late_event,
        _point_in_time_audit(late_event.freeze_version, late_event.freeze_hash, late.observed_at),
    )
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.record(before_observation)
    evidence.record(late_observation)

    reopened = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())

    saved = _assert_original_observation(reopened.get(before_event.freeze_version), before_observation)
    assert (
        ResearchTraceIndex(reopened.list_by_trade_date).latest_point_in_time_observation(
            before.trade_date, before.strategy
        )
        == saved
    )


def test_committed_event_trace_reports_first_observation_per_trade_date(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    base = BuildScoredFreeze()
    late = replace(base, sequence=2, observed_at=datetime(2026, 8, 11, 15, 1, tzinfo=ZoneInfo("Asia/Shanghai")))
    following = replace(
        base,
        sequence=3,
        trade_date=base.trade_date + timedelta(days=1),
        observed_at=datetime(2026, 8, 12, 14, 45, tzinfo=ZoneInfo("Asia/Shanghai")),
    )
    for item in (late, base, following):
        event = _persistent_event(item)
        evidence.record(FreezeObservation(event, None))

    observations = evidence.inspect_first_observations(limit=4)

    assert tuple(item.trade_date for item in observations) == (following.trade_date, base.trade_date)
    assert observations[0].observed_at == following.observed_at
    assert observations[1].observed_at == base.observed_at


def test_committed_event_trace_rejects_same_identity_with_different_payload(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.initialize()
    event = _persistent_event(BuildScoredFreeze())
    evidence.record(FreezeObservation(event, _audit(event.freeze_version, event.freeze_hash)))

    with pytest.raises(ResearchTraceConflictError):
        evidence.record(FreezeObservation(replace(event, degraded_reasons=("conflicting_trace",)), None))


def test_trace_reads_preserve_corrupt_bytes_and_writer_quarantines(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.initialize()
    event = _persistent_event(BuildScoredFreeze())
    evidence.record(FreezeObservation(event, _audit(event.freeze_version, event.freeze_hash)))
    database = tmp_path / "traces" / f"{event.trade_date.isoformat()}.sqlite3"
    with SQLiteSession(database) as connection, SQLiteTransaction(connection):
        connection.run(
            "UPDATE committed_events SET event_bytes = ? WHERE freeze_id = ?",
            (b"{}", event.freeze_version),
        )

    reopened = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    reopened.initialize()

    before = database.read_bytes()
    with pytest.raises(ResearchTraceConflictError, match="verification"):
        reopened.get(event.freeze_version)
    assert database.read_bytes() == before
    assert reopened.status().quarantined == 0
    next_event = _persistent_event(BuildScoredFreeze(sequence=2))
    reopened.record(FreezeObservation(next_event, None))
    assert reopened.get(event.freeze_version) is None
    assert reopened.status().quarantined == 1


def test_committed_event_trace_refuses_capacity_without_deleting_immutable_rows(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(tmp_path, limits=ResearchTraceLimits(events_per_trade_date=1), sqlite_policy=SQLitePolicyFixture())
    evidence.initialize()
    first = _persistent_event(BuildScoredFreeze(sequence=1))
    evidence.record(FreezeObservation(first, _audit(first.freeze_version, first.freeze_hash)))

    with pytest.raises(RuntimeError, match="capacity"):
        second = _persistent_event(BuildScoredFreeze(sequence=2))
        evidence.record(FreezeObservation(second, _audit(second.freeze_version, second.freeze_hash)))

    assert evidence.status().retained == 1


def test_committed_event_trace_rejects_payload_over_byte_limit(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(
        tmp_path,
        limits=ResearchTraceLimits(payload_bytes=64, trade_date_bytes=128), sqlite_policy=SQLitePolicyFixture(),
    )

    with pytest.raises(RuntimeError, match="payload capacity"):
        evidence.record(FreezeObservation(_persistent_event(BuildScoredFreeze()), None))

    assert evidence.status().retained == 0


def test_full_market_research_audit_is_compressed_and_survives_restart(tmp_path: Path) -> None:
    event = _persistent_event(BuildScoredFreeze())
    audit = _point_in_time_audit(event.freeze_version, event.freeze_hash, event.observed_at)
    template = audit.point_in_time_population[0]
    population = tuple(
        sorted(
            (
                template,
                *(
                    replace(template, code=f"{100000 + index:06d}", requested_for_refresh=index < 360)
                    for index in range(5_290)
                ),
            ),
            key=lambda item: item.code,
        )
    )
    expanded_audit = replace(
        audit,
        point_in_time_population=population,
        point_in_time_population_hash=PointInTimePopulationHash(population),
    )
    observation = FreezeObservation(event, expanded_audit)
    logical_payload = ObservationBytes(observation)
    assert len(logical_payload) > 4 * 1024 * 1024

    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.record(observation)

    assert 0 < evidence.status().retained_bytes < 4 * 1024 * 1024
    _assert_original_observation(
        SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture()).get(event.freeze_version), observation
    )


def test_research_trace_rejects_compressed_payload_over_decoded_limit(tmp_path: Path) -> None:
    evidence = SQLiteFreezeTraceIndex(
        tmp_path,
        limits=ResearchTraceLimits(
            payload_bytes=4096,
            decoded_payload_bytes=64,
            trade_date_bytes=8192,
        ), sqlite_policy=SQLitePolicyFixture(),
    )

    with pytest.raises(ResearchTraceCapacityError, match="decoded payload capacity"):
        evidence.record(FreezeObservation(_persistent_event(BuildScoredFreeze()), None))


def test_committed_event_trace_rejects_total_bytes_without_deleting_rows(tmp_path: Path) -> None:
    first = FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=1)), None)
    second = FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=2)), None)
    probe = SQLiteFreezeTraceIndex(tmp_path / "probe", sqlite_policy=SQLitePolicyFixture())
    probe.record(first)
    first_bytes = probe.status().retained_bytes
    evidence = SQLiteFreezeTraceIndex(
        tmp_path / "bounded",
        limits=ResearchTraceLimits(payload_bytes=first_bytes + 1, trade_date_bytes=first_bytes + 1), sqlite_policy=SQLitePolicyFixture(),
    )
    evidence.record(first)

    with pytest.raises(RuntimeError, match="capacity"):
        evidence.record(second)

    _assert_original_observation(evidence.get(first.event.freeze_version), first)
    assert evidence.status().retained == 1


def test_committed_event_trace_rotates_by_trade_date_and_preserves_previous_partition(tmp_path: Path) -> None:
    first = FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=1)), None)
    legacy = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    legacy.record(first)
    legacy_path = tmp_path / "traces" / f"{first.event.trade_date.isoformat()}.sqlite3"
    legacy_bytes = legacy_path.read_bytes()

    second_identity = BuildScoredFreeze(sequence=2)
    second_identity = replace(
        second_identity,
        trade_date=second_identity.trade_date + timedelta(days=1),
        observed_at=second_identity.observed_at + timedelta(days=1),
    )
    second = FreezeObservation(_persistent_event(second_identity), None)
    partitioned = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    partitioned.record(second)

    assert legacy_path.read_bytes() == legacy_bytes
    _assert_original_observation(partitioned.get(first.event.freeze_version), first)
    _assert_original_observation(partitioned.get(second.event.freeze_version), second)
    assert partitioned.list_trade_dates(limit=4) == (second.event.trade_date, first.event.trade_date)
    assert partitioned.status().trade_dates == 2
    assert partitioned.status().trade_date_capacity == 120


def test_full_previous_partition_does_not_block_a_new_trade_date(tmp_path: Path) -> None:
    first = FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=1)), None)
    next_identity = replace(
        BuildScoredFreeze(sequence=2),
        trade_date=first.event.trade_date + timedelta(days=1),
        observed_at=first.event.observed_at + timedelta(days=1),
    )
    second = FreezeObservation(_persistent_event(next_identity), None)
    payload_bytes = max(len(PersistedPayloadBytes(ObservationBytes(item))) for item in (first, second))
    limits = ResearchTraceLimits(
        events_per_trade_date=1, payload_bytes=payload_bytes,
        trade_date_bytes=payload_bytes, total_bytes=payload_bytes * 3,
    )
    previous = SQLiteFreezeTraceIndex(tmp_path, limits=limits, sqlite_policy=SQLitePolicyFixture())
    previous.record(first)
    partitioned = SQLiteFreezeTraceIndex(tmp_path, limits=limits, sqlite_policy=SQLitePolicyFixture())
    partitioned.record(second)

    assert partitioned.status().retained == 2
    assert partitioned.status().remaining_bytes > 0
    assert partitioned.list_by_trade_date(first.event.trade_date) == (previous.get(first.event.freeze_version),)


def test_evidence_capacity_rejects_a_new_partition_without_creating_an_empty_database(tmp_path: Path) -> None:
    first = FreezeObservation(_persistent_event(BuildScoredFreeze(sequence=1)), None)
    next_identity = replace(
        BuildScoredFreeze(sequence=2),
        trade_date=first.event.trade_date + timedelta(days=1),
        observed_at=first.event.observed_at + timedelta(days=1),
    )
    second = FreezeObservation(_persistent_event(next_identity), None)
    sizes = tuple(len(PersistedPayloadBytes(ObservationBytes(item))) for item in (first, second))
    payload_bytes = max(sizes)
    assert payload_bytes < sum(sizes)
    evidence = SQLiteFreezeTraceIndex(
        tmp_path,
        limits=ResearchTraceLimits(
            payload_bytes=payload_bytes, trade_date_bytes=payload_bytes, total_bytes=payload_bytes,
        ), sqlite_policy=SQLitePolicyFixture(),
    )
    evidence.record(first)

    with pytest.raises(ResearchTraceCapacityError, match="total capacity"):
        evidence.record(second)

    rejected_partition = tmp_path / "traces" / f"{next_identity.trade_date.isoformat()}.sqlite3"
    assert not rejected_partition.exists()
    assert evidence.status().retained == 1


def test_formal_replay_without_audit_preserves_existing_committed_audit(tmp_path: Path) -> None:
    event = _persistent_event(BuildScoredFreeze())
    audit = _audit(event.freeze_version, event.freeze_hash)
    evidence = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    evidence.initialize()
    evidence.record(FreezeObservation(event, audit))
    original = evidence.get(event.freeze_version)

    evidence.record(FreezeObservation(event, None))

    _assert_original_observation(evidence.get(event.freeze_version), FreezeObservation(event, audit))
    assert evidence.get(event.freeze_version) == original
    assert evidence.status().duplicate == 1


def test_committed_research_audit_rejects_freezes_outside_passed_population() -> None:
    event = _persistent_event(BuildScoredFreeze())
    audit = _audit(event.freeze_version, event.freeze_hash)

    with pytest.raises(ValueError, match="hard-filter passed population"):
        replace(audit, passed_candidates=())


@pytest.mark.parametrize("database", ("recommendation/v1/freeze.sqlite3", "research/v1/traces/2026-08-17.sqlite3"))
@pytest.mark.parametrize("link", ("parent", "database", "wal"))
def test_replay_rejects_indirect_signal_files_before_opening_either_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: str, link: str,
) -> None:
    root = tmp_path / "copy"
    day = date(2026, 8, 17)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    policy = SQLitePolicyFixture()
    reader = CompanyReplayEvidenceReader(root, sqlite_policy=policy, cancel_requested=lambda: False)
    audit = reader.inspect_input(day, "v1", target)
    assert audit.failure_reasons == ("freeze_missing",) and not root.exists()
    path = root / database
    other = tmp_path / "other"
    if link == "parent":
        path = path.parent
        other.mkdir()
    else:
        if link == "wal":
            path = Path(f"{path}-wal")
        other.touch()
    path.parent.mkdir(parents=True)
    path.symlink_to(other, target_is_directory=link == "parent")

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("replay opened a freeze before checking both database paths")

    monkeypatch.setattr(SQLiteFreezeRecords, "load_history", forbidden)
    with pytest.raises(ValueError, match="replay_history_unsafe_file"):
        reader.inspect_input(day, "v1", target)
    with pytest.raises(ValueError, match="replay_history_unsafe_file"):
        ReadReplayBaseline(root, target, audit, sqlite_policy=policy)


@pytest.mark.parametrize(
    ("case", "seat_gap"),
    [
        ("scheduled", None),
        ("late_receipt", None),
        ("fallback_receipt", None),
        ("late_commit", None),
        ("late_input", None),
        ("different_seat", None),
        ("missing_trace", None),
        ("different_score", "research_shadow_seat_mismatch"),
        ("different_action", "research_shadow_seat_mismatch"),
        ("different_board", "research_seat_board_mismatch"),
        ("different_version", "research_seat_quote_mismatch"),
        ("different_source", "research_seat_quote_mismatch"),
        ("late_quote_mismatch", "research_seat_quote_mismatch"),
    ],
)
def test_company_audit_binds_formal_seats_to_original_inputs_without_outcomes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    case: str,
    seat_gap: str | None,
) -> None:
    day = date(2026, 8, 17)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    record = BuildBaselineRecord("v1", target, day, "a" * 64, (0.75,))
    close = record.committed_at
    late = case in {"late_input", "late_quote_mismatch"}
    received = close + timedelta(seconds=36) if late or case in {"late_commit", "fallback_receipt"} else close
    receipt = close + timedelta(seconds=30 if case == "fallback_receipt" else 1)
    seat = record.freeze.items[0]
    assert seat.quote is not None
    # Match the research fixture except for the single field under test.
    score = seat.local_score if case == "different_score" else 88.0
    seat = replace(
        seat,
        local_score=score,
        final_score=score,
        action=RecommendationAction.OBSERVE if case == "different_action" else seat.action,
        quote=replace(
            seat.quote,
            source="other" if case == "different_source" else seat.quote.source,
            source_time=received if case == "late_input" else close,
            data_version=seat.quote.data_version if case == "different_version" else "market-input",
        ),
    )
    local = replace(
        record.freeze,
        is_formal=False,
        observed_at=received,
        population_count=1,
        rejected_count=0,
        items=(seat,),
    )
    if received != close:
        formal = FormalScoredFreeze(local, input_versions=(("official_close", "official-close:fixture"),))
        record = CommittedFreezeRecord(formal, received, "close_fallback")
    else:
        record = CommittedFreezeRecord(FormalScoredFreeze(local), close, "scheduled")
    paths, policy = DataPaths(tmp_path), SQLitePolicyFixture()
    records = SQLiteFreezeRecords(paths.recommendation("v1") / "freeze.sqlite3", sqlite_policy=policy)
    records.initialize()
    records.commit(record)
    if case != "missing_trace":
        if case == "different_seat":
            local = replace(local, items=(replace(local.items[0], reason="other"),))
        event = BuildFreezeCommitted(local)
        audit = _point_in_time_audit(local.version, local.content_hash, received if late else close)
        if case in {"late_receipt", "fallback_receipt"}:
            assert seat.quote is not None
            decision = ResearchDecisionAudit(
                receipt, seat.quote.price, seat.quote.amount, seat.local_score,
                None, seat.tomorrow_probability, None, None,
            )
            population = (replace(audit.point_in_time_population[0], decision=decision, disposition="pass"),)
            audit = replace(
                audit, passed_candidates=(replace(audit.passed_candidates[0], full_population_scored=True),),
                input_observed_at=received,
                point_in_time_population=population, point_in_time_population_hash=PointInTimePopulationHash(population),
            )
        if case == "different_board":
            population = (replace(audit.point_in_time_population[0], board=Board.STAR.value),)
            audit = replace(
                audit, point_in_time_population=population, point_in_time_population_hash=PointInTimePopulationHash(population),
            )
        traces = SQLiteFreezeTraceIndex(paths.research("v1"), sqlite_policy=policy)
        traces.record(FreezeObservation(event, replace(audit, input_version="fixture")))

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("input audit must not read replay plans, replay rows or outcomes")

    monkeypatch.setattr(SQLiteOutcomeEvidenceIndex, "__init__", forbidden)
    monkeypatch.setattr(CompanyReplayEvidenceReader, "_read_document", forbidden)
    monkeypatch.setattr(CompanyReplayEvidenceReader, "_read_lines", forbidden)
    config = Path(__file__).resolve().parents[4] / "config/runtime.json"
    args = ["--config", str(config), "research-company-replay", "--evidence-dir", str(tmp_path)]
    assert Main([*args, "--audit-dates", day.isoformat()]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "historical_data_insufficient"
    assert "independent_point_in_time_replay_proof_unavailable" in report["failure_reasons"]
    assert report["diagnostics"] is None and not report["terminal_holdout_opened"]
    first, *missing = report["input_audits"]
    assert len(missing) == 7 and all(row["failure_reasons"] == ["freeze_missing"] for row in missing)
    assert first["seats"] == 1
    saved = records.load_history(Strategy.TOMORROW, day)
    assert saved is not None
    assert first["freeze_hash"] == record.freeze.content_hash
    assert first["record_hash"] == sha256(saved.record_bytes).hexdigest()
    assert first["committed_at"] == record.committed_at.isoformat()
    assert first["model_hash"] == "a" * 64 and first["missing_probabilities"] == 0
    assert first["model_evidence_gaps"] == ["model_use_missing"]
    assert "model_use_missing" in report["failure_reasons"]
    if case in {"missing_trace", "different_seat"}:
        assert first["failure_reasons"] == ["research_trace_missing" if case == "missing_trace" else "research_trace_mismatch"]
        assert first["features_after_close"] is None
    else:
        assert first["population_count"] == 1 and first["rejected_count"] == 0
        assert first["replay_issue"] == "replay_inputs_not_recorded" and first["replay_quotes"] is None
        assert "replay_inputs_not_recorded" in report["failure_reasons"]
        assert first["features_after_close"] == first["quotes_after_close"] == int(late)
        reasons = ["input_time_mismatch", "features_after_close", "quotes_after_close"] if late else []
        if seat_gap:
            reasons.append(seat_gap)
        if case == "different_board":
            reasons.append("research_candidate_identity_mismatch")
        if case == "fallback_receipt":
            reasons.append("input_time_mismatch")
        if case in {"late_receipt", "fallback_receipt"}:
            reasons.append("quotes_received_after_close")
        if case == "late_receipt":
            reasons.append("quotes_received_after_input")
        assert first["failure_reasons"] == reasons
    if case in {"scheduled", "late_receipt", "fallback_receipt"}:
        assert first["selection"]["stage_counts"] == {"fixed": 1}
        assert "rows" not in first["selection"]
        assert Main([*args, "--audit-dates", day.isoformat(), "--audit-population", "v1", "tomorrow"]) == 1
        detail, = json.loads(capsys.readouterr().out)["input_audits"]
        row, = detail["selection"]["rows"]
        assert (row["code"], row["rank"], row["action"]) == (seat.code, 1, seat.action.value)
        selected = detail["selection"]["selected_quotes"]
        assert selected["source_at_close"] == 1 and detail["selection"]["unselected_quotes"]["source_at_close"] == 0
        if case == "scheduled":
            assert row["received_at"] is row["tied_for_seat"] is detail["selection"]["rankable"] is None
            assert selected["receipt_unknown"] == 1
            assert selected["first_receipt"] is selected["last_receipt"] is selected["received_after_close"] is None
        else:
            assert row["received_at"] == receipt.isoformat()
            assert selected["first_receipt"] == selected["last_receipt"] == row["received_at"]
            assert selected["received_after_input"] == int(case == "late_receipt")
            assert selected["close_source_received_late"] == 1 and selected["receipt_unknown"] == 0
            assert row["target_probability"] == 0.75
            assert detail["selection"]["received_after_close"] == detail["selection"]["rankable"] == 1


@pytest.mark.parametrize("kind", ("scheduled", "close_fallback"))
@pytest.mark.parametrize("seconds", (0, 60))
def test_replay_checks_model_generation_against_both_commit_kinds(kind: CommitKind, seconds: int) -> None:
    day = date(2026, 12, 17)
    quality = ModelQuality(
        datetime(2026, 12, 17, 9, tzinfo=ZoneInfo("Asia/Shanghai")), day, day,
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
        day, day, 200, 0.14, 0.16, True,
    )
    target = PredictionTarget(Strategy.TOMORROW, 500)
    source = BuildBaselineRecord("v1", target, day, "a" * 64, (0.75,), quality)
    close = source.committed_at
    assert source.freeze.model_use is not None
    model = replace(source.freeze.model_use, generated_at=close + timedelta(seconds=seconds))
    freeze = replace(source.freeze, model_use=model)
    record = HistoricalRecordFromBytes(CommittedRecordBytes(replace(source, freeze=freeze, commit_kind=kind)))
    checked = CheckedBaselineFreeze(record, model.model_hash, record.freeze.items, (0.75,))
    audit = _formal_evidence(CompanyReplayInputAudit(day, "v1", target.strategy, ()), checked, close)
    assert audit.model_evidence_gaps == (("model_generated_after_commit",) if seconds else ())


@pytest.mark.parametrize("amount", (100, 100.0, 0))
def test_rejected_quote_numbers_round_trip_as_the_same_research_population(tmp_path: Path, amount: float) -> None:
    freeze = replace(BuildScoredFreeze(), items=())
    audit = _point_in_time_audit(freeze.version, freeze.content_hash, freeze.observed_at)
    empty = ResearchFreezeSetAudit(freeze.version, ())
    item = replace(
        audit.point_in_time_population[0], disposition="reject", filter_reasons=("invalid_amount",),
        decision=ResearchDecisionAudit(freeze.observed_at, 4.0, amount, None, None, None, None, None),
    )
    audit = replace(
        audit, production_local=empty, research_shadow=empty, passed_candidates=(),
        point_in_time_population=(item,), point_in_time_population_hash=PointInTimePopulationHash((item,)),
    )
    traces = SQLiteFreezeTraceIndex(tmp_path, sqlite_policy=SQLitePolicyFixture())
    observation = FreezeObservation(_persistent_event(freeze), audit)
    traces.record(observation)
    _assert_original_observation(traces.get(freeze.version, trade_date=freeze.trade_date), observation)


@pytest.mark.parametrize(
    ("profile", "last_probability", "issue"),
    (
        ("v2", 0.30, None), ("v5", 0.30, None),
        ("v2", 0.99, "research_d25_percentile_mismatch"),
        ("v5", 0.99, "research_d25_percentile_mismatch"),
        ("v3", 0.30, "research_d25_raw_rank_unavailable"),
    ),
)
def test_d25_lost_seat_requires_full_percentile_evidence(
    profile: ScoringProfileId, last_probability: float, issue: str | None,
) -> None:
    record = BuildBaselineRecord(
        profile, PredictionTarget(Strategy.D25, 100), date(2026, 12, 17), "a" * 64,
        (0.90, 0.80, 0.70, 0.60, 0.50, 0.40, 0.30),
    )
    close = record.committed_at
    all_rows = record.freeze.items
    freeze = replace(record.freeze, items=all_rows[:6], is_formal=False)
    source = _point_in_time_audit(freeze.version, freeze.content_hash, close)
    observations = []
    for item in all_rows:
        assert item.quote is not None
        observations.append(replace(
            source.point_in_time_population[0], code=item.code, board=item.board.value, disposition="pass",
            decision=ResearchDecisionAudit(
                close, item.quote.price, item.quote.amount, item.local_score, item.final_score,
                item.d25_probability if item.rank < 7 else last_probability, None, None,
            ),
        ))
    population = tuple(observations)
    passed = tuple(
        replace(source.passed_candidates[0], code=item.code, board=item.board, full_population_scored=True)
        for item in population
    )
    fixed = ResearchFreezeSetAudit(freeze.version, tuple(
        replace(
            source.production_local.candidates[0], code=item.code, rank=item.rank, local_score=item.local_score,
            final_score=item.final_score, action=item.action.value, skip_reason=item.reason,
        )
        for item in freeze.items
    ))
    audit = replace(
        source, point_in_time_population=population, point_in_time_population_hash=PointInTimePopulationHash(population),
        passed_candidates=passed, production_local=fixed, research_shadow=fixed,
    )
    payload = ObservationBytes(FreezeObservation(_persistent_event(freeze), audit))
    saved = _observation_from_bytes(payload, sha256(payload).hexdigest())
    assert isinstance(saved.research_audit, HistoricalResearchAudit)
    selection = ReviewFrozenSelection(
        saved.research_audit, freeze.items, profile=profile, strategy=Strategy.D25, cutoff=close, include_rows=True,
    )
    assert selection.issues == ((issue,) if issue else ())
    assert selection.rankable == (None if issue else 7)
    assert selection.rows[-1].stage == ("scored_reason_unknown" if issue else "below_top_six")


def _audit(freeze_version: str, freeze_hash: str | None) -> CommittedResearchAudit:
    return _point_in_time_audit(
        freeze_version,
        freeze_hash,
        datetime(2026, 8, 11, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai")),
    )


def _audit_components(freeze_version: str) -> tuple[ResearchFreezeSetAudit, tuple[ResearchCandidateAudit, ...]]:
    freeze_set = ResearchFreezeSetAudit(
        freeze_version=freeze_version,
        candidates=(
            ResearchFreezeCandidateAudit(
                code="600001",
                components=(("trend", 88.0),),
                component_coverage_ratio=1.0,
                base_score=88.0,
                local_risk_codes=(),
                local_risk_penalty=0.0,
                local_score=88.0,
                reused_deepseek_facts=False,
                fusion_applied=False,
                deepseek_risk_codes=(),
                deepseek_risk_penalty=0.0,
                final_score=88.0,
                action="executable",
                selected=True,
                rank=1,
                board_rank=1,
                skip_reason="selected",
            ),
        ),
    )
    passed_candidates = (
        ResearchCandidateAudit(
            code="600001",
            board="main",
            industry="equipment",
            candidate_components=(("liquidity", 80.0),),
            missing_mask=(),
            coverage_ratio=1.0,
            board_reliability=1.0,
            candidate_score=84.0,
            candidate_rank=1,
            production_top120=True,
            preselection_status="selected_for_full_scoring",
        ),
    )
    return freeze_set, passed_candidates


def _point_in_time_audit(freeze_version: str, freeze_hash: str | None, observed_at: datetime) -> CommittedResearchAudit:
    assert freeze_hash is not None
    freeze_set, passed_candidates = _audit_components(freeze_version)
    population = (
        ResearchPopulationAudit(
            code="600001",
            board="main",
            industry="equipment",
            feature_observed_at=observed_at,
            quote_source_time=observed_at,
            quote_source="tencent",
            data_version="market-input",
            is_st=False,
            listing_date=date(2010, 1, 1),
            is_relisted_first_session=False,
            is_delisting_period_first_session=False,
            has_delisting_name=False,
            structured_risk_values=tuple(
                (name, None)
                for name in (
                    "major_shareholder_reduction",
                    "financial_fraud_history",
                    "official_investigation_history",
                    "major_illegal_history",
                    "fund_occupation_history",
                    "illegal_guarantee_history",
                    "forced_delisting_risk",
                    "unlock_risk",
                    "pledge_risk",
                    "financial_deterioration",
                )
            ),
            external_risk_facts=(),
            filter_reasons=(),
            disposition="candidate",
            requested_for_refresh=True,
        ),
    )
    return CommittedResearchAudit(
        freeze_version=freeze_version,
        freeze_hash=freeze_hash,
        input_version="native-input",
        hard_filter_aggregates=(("main:st_or_delisting", 2),),
        passed_candidates=passed_candidates,
        production_local=freeze_set,
        research_shadow=freeze_set,
        shadow_mode="control_copy",
        input_observed_at=observed_at,
        point_in_time_population=population,
        point_in_time_population_hash=PointInTimePopulationHash(population),
    )
