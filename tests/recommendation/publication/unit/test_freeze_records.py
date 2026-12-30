from __future__ import annotations

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from tests.helpers.recommendation.configuration import CompanyScoringPolicyFixture as CompanyScoringPolicy
from tests.helpers.recommendation.publication.freeze_identity import (
    NOW,
    BuildFreezePipeline,
    BuildScoredFreeze,
    BuildStageSnapshots,
)
from tests.helpers.recommendation.publication.freeze_records import (
    BuildCommittedRecord,
    BuildFreezeReadCache,
)
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.http_api.response.freeze_projection import SerializeEvent, SerializeFreezeView
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.freeze_events import BuildFreezeCommitted
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.freeze_records import (
    FreezeRecordConflictError,
    FreezeRecordUnavailableError,
    InvalidFreezeRecordError,
)
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, OutcomeTarget
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.publication.score_ledger import ScoreAdjustmentItem, ScoreLedgerPayload
from trader.recommendation.domain.scoring.company import (
    BuildScoreLedger,
    CompanyAdjustments,
    ScoreLedgerInput,
)
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, D25ScoreScale
from trader.recommendation.infra.persistence import freeze_records as freeze_records_module
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes, CommittedRecordFromBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.strategy_freeze_records import StrategyFreezeRecords


def test_retired_v5_d25_identity_only_settles_original_seats_in_their_own_profile(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    path = tmp_path / "v5.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=policy)
    owner = StrategyFreezeRecords(
        records,
        SQLiteFreezeRecords(tmp_path / "shared.sqlite3", sqlite_policy=policy),
        SQLiteFreezeRecords(tmp_path / "targets.sqlite3", sqlite_policy=policy, grouped=True),
        "v5", PredictionTarget(Strategy.TOMORROW, 500),
    )
    owner.initialize()
    model = "v5_d25_industry_tcn_bce"
    assert model not in D25_MODEL_IDS.values()
    target = PredictionTarget(Strategy.D25, 100)
    close = NOW.replace(hour=15, minute=0)
    day = close.date()
    candidate = BuildScoredFreeze(Strategy.D25)
    item = candidate.items[0]
    assert item.quote is not None
    saved = replace(
        candidate,
        _from_committed_record=True,
        observed_at=close, is_formal=True,
        input_versions=(
            ("score_scale", D25ScoreScale("v5")), ("score_model", f"{model}:{'a' * 64}"),
            ("score_model_id", model), ("score_contract_hash", "b" * 64), ("rank_population", "seats"),
            ("execution_mode", "production"), ("production_authority", "true"),
            ("native", "published-input"), ("prediction_target", target.identity),
            ("d25_close_evidence", "official-close:published-input"),
        ),
        items=(replace(item, quote=replace(item.quote, price=100.0, source_time=close), d25_probability=0.68),),
    )
    original = CommittedFreezeRecord(saved, close, "scheduled")
    payload = CommittedRecordBytes(original)
    digest = sha256(payload).digest()
    with SQLiteSession(path, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        records._insert(connection, original, payload, digest)

    restored = owner.load(Strategy.D25, day)
    assert restored == original and CommittedRecordBytes(restored) == payload
    assert owner.list_settlement_dates(Strategy.D25, after=None, limit=1) == (day,)
    assert owner.recent_history_hashes(Strategy.D25, limit=1) == ((day, digest),)
    for profile in ("v1", "v2", "v3"):
        other = replace(owner, profile=profile)
        assert not other.list_dates(Strategy.D25)
        assert not other.list_settlement_dates(Strategy.D25, after=None, limit=1)
        assert not other.recent_history_hashes(Strategy.D25, limit=1)
        for load in (other.load, other.load_history):
            with pytest.raises(InvalidFreezeRecordError, match="different scoring profile"):
                load(Strategy.D25, day)
    assert not records.list_dates(Strategy.D25, owner_profile="shared")
    with pytest.raises(ValueError, match="read-only"):
        replace(restored.freeze, sequence=2)
    for commit in (owner.commit, records.commit):
        with pytest.raises(InvalidFreezeRecordError):
            commit(restored)
    with pytest.raises(ValueError, match="matching model"):
        CommittedRecordFromBytes(payload.replace(f"{model}:".encode(), b"wrong:"))
    with pytest.raises(ValueError, match="identity mismatch"):
        CommittedRecordFromBytes(payload.replace(b"0.68", b"0.69"))

    class Market:
        def read_d25_close_evidence(
            self, targets: Sequence[OutcomeTarget], observed_at: datetime,
        ) -> tuple[D25CloseEvidence, ...]:
            assert [(t.snapshot_id, t.prediction_target) for t in targets] == [(original.version, target.identity)]
            return (D25CloseEvidence(
                item.code, day, (day + timedelta(days=2), day + timedelta(days=3),
                                 day + timedelta(days=6), day + timedelta(days=7)),
                "fixture", Decimal("100"), Decimal("100"), (Decimal("101"),) * 4,
            ),)

    index = SQLiteOutcomeEvidenceIndex(tmp_path / "outcomes", owner, sqlite_policy=policy)
    service = D25OutcomeSettlementService(Market(), index)
    assert service.settle(close + timedelta(days=7)).settled == 1
    assert service.settle(close + timedelta(days=7)).settled == 0
    assert index.target_outcomes(restored)[0].label == "hit"
    history = owner.load_history(Strategy.D25, day)
    assert history is not None and history.record_bytes == payload


def test_corrupt_trade_date_marks_history_directory_unavailable(tmp_path: Path) -> None:
    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(BuildCommittedRecord())
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("UPDATE freeze_record SET trade_date=999999999")
    with pytest.raises(FreezeRecordUnavailableError, match="date invalid"):
        records.list_dates(Strategy.TOMORROW)
    with pytest.raises(FreezeRecordUnavailableError, match="date invalid"):
        records.recent_history_hashes(Strategy.TOMORROW, limit=31)


def test_eleven_stage_audit_restarts_and_has_identical_get_sse_projections(tmp_path: Path) -> None:
    class Clock:
        def now(self) -> datetime:
            return NOW

    current = replace(BuildScoredFreeze(), pipeline=replace(BuildFreezePipeline(), stage_snapshots=BuildStageSnapshots()))
    expected = CommittedFreezeRecord(current, NOW, "scheduled")
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(expected)
    restarted = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    restored = restarted.load(Strategy.TOMORROW, current.trade_date)
    assert restored.version == expected.version and restored.payload_hash == expected.payload_hash
    assert CommittedRecordBytes(restored) == CommittedRecordBytes(expected)
    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), restarted, Clock())
    history = SerializeFreezeView(queries.history(Strategy.TOMORROW, current.trade_date))
    event = SerializeEvent(UnifiedFreezeEventStream().publish_committed(BuildFreezeCommitted(restored.freeze)))
    assert history["pipeline"] == event["pipeline"]
    assert len(history["pipeline"]["stage_snapshots"]) == 11


def test_score_ledger_survives_freeze_reload_and_get_sse_without_changing_old_records(tmp_path):
    class Clock:
        def now(self):
            return NOW

    old = BuildCommittedRecord()
    old_bytes = CommittedRecordBytes(old)
    ledger = BuildScoreLedger(
        ScoreLedgerInput(
            84,
            CompanyAdjustments(
                (ScoreAdjustmentItem("financial", "financial_bonus", "财务奖励", 0, 2, 0, "eligible"),),
                (),
                0,
                NOW.date(),
            ),
            (),
        ),
        strategy="tomorrow",
        policy=CompanyScoringPolicy(enabled=True),
        risk_cap=25,
    )
    new = CommittedFreezeRecord(
        replace(
            old.freeze,
            items=(replace(old.freeze.items[0], local_score=86.0, final_score=86.0, score_ledger=ledger),),
        ),
        NOW,
        "scheduled",
    )
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(new)
    restored = records.load(Strategy.TOMORROW, NOW.date())
    queries = UnifiedFreezeQueries(UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), records, Clock())
    get = SerializeFreezeView(queries.history(Strategy.TOMORROW, NOW.date()))
    event = SerializeEvent(UnifiedFreezeEventStream().publish_committed(BuildFreezeCommitted(restored.freeze)))
    assert get["items"][0]["scores"]["ledger"] == event["upserts"][0]["scores"]["ledger"] == ScoreLedgerPayload(ledger)
    assert CommittedRecordBytes(restored) == CommittedRecordBytes(new)
    assert CommittedRecordBytes(old) == old_bytes
    assert json.loads(old_bytes)["freeze"]["items"][0]["score_ledger"] is None


def test_formal_records_are_idempotent_and_isolated_by_strategy_and_date(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    tomorrow = BuildCommittedRecord()
    today = BuildCommittedRecord(Strategy.TOMORROW)

    records.commit(tomorrow)
    records.commit(tomorrow)
    records.commit(today)

    assert records.load(Strategy.TOMORROW, tomorrow.trade_date) == tomorrow
    assert records.load(Strategy.TOMORROW, today.trade_date) == today
    assert records.load(Strategy.D25, tomorrow.trade_date) is None


def test_formal_record_dates_are_bounded_and_newest_first(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    older_at = NOW - timedelta(days=1)
    fixture = BuildScoredFreeze()
    quote = fixture.items[0].quote
    assert quote is not None
    older_freeze = replace(
        fixture,
        trade_date=older_at.date(),
        observed_at=older_at,
        items=(replace(fixture.items[0], quote=replace(quote, source_time=older_at)),),
    )
    older = CommittedFreezeRecord(older_freeze, older_at, "scheduled")
    newest = BuildCommittedRecord()
    records.commit(older)
    records.commit(newest)

    assert records.list_dates(Strategy.TOMORROW, limit=1) == (newest.trade_date,)
    assert records.list_dates(Strategy.TOMORROW, limit=2) == (newest.trade_date, older.trade_date)
    assert records.list_dates(Strategy.D25) == ()
    with pytest.raises(ValueError, match="between 1 and 366"):
        records.list_dates(Strategy.TOMORROW, limit=0)


def test_formal_record_dates_can_be_read_for_any_calendar_month(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", cache=BuildFreezeReadCache(), sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    january = date(2025, 1, 15)
    recent_dates = tuple(date(2026, 7, day) for day in range(1, 32)) + tuple(
        date(2026, 8, day) for day in range(1, 5)
    )
    for sequence, trade_date in enumerate((january, *recent_dates), start=1):
        frozen = BuildScoredFreeze(sequence=sequence)
        quote = frozen.items[0].quote
        assert quote is not None
        observed_at = datetime.combine(trade_date, datetime.min.time(), tzinfo=NOW.tzinfo)
        item = replace(frozen.items[0], quote=replace(quote, source_time=observed_at))
        records.commit(CommittedFreezeRecord(
            replace(frozen, trade_date=trade_date, observed_at=observed_at, items=(item,)),
            observed_at,
            "scheduled",
        ))

    assert january not in records.list_dates(Strategy.TOMORROW, limit=31)
    assert records.list_dates(Strategy.TOMORROW, year=2025, month=1) == (january,)
    assert records.list_dates(Strategy.TOMORROW, year=2026, month=7) == tuple(reversed(recent_dates[:31]))
    assert records.list_dates(Strategy.TOMORROW, year=2025, month=2) == ()


def test_same_strategy_date_hash_conflict_is_rejected(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(BuildCommittedRecord())

    with pytest.raises(FreezeRecordConflictError, match="already committed"):
        records.commit(BuildCommittedRecord(sequence=2))


def test_formal_records_and_payloads_share_one_database(tmp_path):
    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        records.commit(BuildCommittedRecord(strategy))
    assert {item.name for item in tmp_path.iterdir() if not item.name.endswith(("-wal", "-shm"))} == {"freeze.sqlite3"}
    assert not tuple(tmp_path.rglob("*.json"))
    assert SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture()).load(Strategy.D25, NOW.date()) == BuildCommittedRecord(Strategy.D25)
    with SQLiteSession(path) as connection:
        tables = {row[0] for row in connection.run("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"freeze_record"}
        assert connection.run("PRAGMA user_version").require_one()[0] == 0
        persisted = connection.run("SELECT typeof(trade_date), typeof(committed_at), length(freeze_hash), length(record_hash) FROM freeze_record").require_one()
        assert tuple(persisted) == ("integer", "integer", 32, 32)


def test_unversioned_legacy_database_is_rejected(tmp_path):
    path = tmp_path / "freeze.sqlite3"
    with SQLiteSession(path) as connection:
        connection.run("CREATE TABLE legacy(value TEXT)")
    with pytest.raises(FreezeRecordUnavailableError):
        SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture()).initialize()


@pytest.mark.parametrize("cached", (False, True))
def test_failed_transaction_does_not_leave_partial_payload_or_index(tmp_path, cached):
    def fail(point):
        if point == "before_commit":
            raise KeyboardInterrupt

    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, fault_injector=fail, cache=BuildFreezeReadCache() if cached else None, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    with pytest.raises(KeyboardInterrupt):
        records.commit(BuildCommittedRecord())
    assert records.load(Strategy.TOMORROW, NOW.date()) is None
    assert records.list_dates(Strategy.TOMORROW) == ()
    SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture()).commit(BuildCommittedRecord())
    assert records.load(Strategy.TOMORROW, NOW.date()) == BuildCommittedRecord()


def test_same_record_is_idempotent_across_concurrent_record_instances(tmp_path: Path) -> None:
    first = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    second = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    first.initialize()
    expected = BuildCommittedRecord()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(lambda records: records.commit(expected), (first, second)))

    assert results == (None, None)
    assert first.load(Strategy.TOMORROW, expected.trade_date) == expected


def test_staged_half_commit_recovers_the_same_payload(tmp_path: Path) -> None:
    def fail_after_stage(point: str) -> None:
        if point == "after_commit":
            raise RuntimeError("injected")

    expected = BuildCommittedRecord()
    failing = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", fault_injector=fail_after_stage, sqlite_policy=SQLitePolicyFixture())
    failing.initialize()
    with pytest.raises(RuntimeError, match="injected"):
        failing.commit(expected)

    recovered = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    summary = recovered.recover()

    assert summary.recovered == 0
    assert recovered.load(Strategy.TOMORROW, expected.trade_date) == expected


def test_committed_load_hashes_file_bytes_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    expected = BuildCommittedRecord()
    records.commit(expected)
    original = freeze_records_module._bounded_digest
    calls = 0

    def count_hash(payload: bytes) -> str:
        nonlocal calls
        calls += 1
        return original(payload)

    monkeypatch.setattr(freeze_records_module, "_bounded_digest", count_hash)

    assert records.load(Strategy.TOMORROW, expected.trade_date) == expected
    assert calls == 1


def test_committed_recovery_hashes_each_file_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(BuildCommittedRecord())
    original = freeze_records_module._bounded_digest
    calls = 0

    def count_hash(payload: bytes) -> str:
        nonlocal calls
        calls += 1
        return original(payload)

    monkeypatch.setattr(freeze_records_module, "_bounded_digest", count_hash)

    summary = records.recover()

    assert summary.quarantined == 0
    assert calls == 1


def test_corrupted_committed_record_is_quarantined_and_fails_closed(tmp_path: Path) -> None:
    records = SQLiteFreezeRecords((tmp_path) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    expected = BuildCommittedRecord()
    records.commit(expected)
    with SQLiteSession(tmp_path / "freeze.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run("UPDATE freeze_record SET record_bytes=?", (b"corrupt",))

    summary = records.recover()

    assert summary.quarantined == 1
    with pytest.raises(FreezeRecordUnavailableError, match="quarantined"):
        records.load(Strategy.TOMORROW, expected.trade_date)
    assert not tuple(tmp_path.rglob("*.json"))


def test_invalid_index_identity_is_quarantined_without_rewriting_payload(tmp_path):
    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(BuildCommittedRecord())
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        before = connection.run("SELECT record_bytes FROM freeze_record").require_one()[0]
        connection.run("UPDATE freeze_record SET freeze_id='invalid'")
    assert records.recover().quarantined == 1
    with SQLiteSession(path) as connection:
        assert connection.run("SELECT record_bytes FROM freeze_record").require_one()[0] == before
    with pytest.raises(FreezeRecordUnavailableError):
        records.load(Strategy.TOMORROW, NOW.date())


def test_startup_skips_integrity_scan_and_historical_payload_decoding(tmp_path, monkeypatch):
    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    records.commit(BuildCommittedRecord())
    records.commit(BuildCommittedRecord(Strategy.D25))
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        connection.run("UPDATE freeze_record SET record_bytes=? WHERE strategy='d25'", (b"corrupt",))

    def unexpected(*args, **kwargs):
        pytest.fail("normal startup must not scan or decode historical records")

    restarted = SQLiteFreezeRecords(path, cache=BuildFreezeReadCache(), wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    with monkeypatch.context() as startup:
        startup.setattr(freeze_records_module, "CheckSQLiteIntegrity", unexpected)
        startup.setattr(restarted, "_load_record", unexpected)
        restarted.initialize()
    assert restarted.load(Strategy.TOMORROW, NOW.date()) == BuildCommittedRecord()
    with pytest.raises(FreezeRecordUnavailableError, match="hash mismatch"):
        restarted.load(Strategy.D25, NOW.date())
    with SQLiteSession(path) as connection:
        assert connection.run("SELECT status FROM freeze_record WHERE strategy='d25'").require_one()[0] == "committed"


def test_repeated_record_and_date_queries_reuse_memory_without_database_access(tmp_path, monkeypatch):
    cache = BuildFreezeReadCache()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", cache=cache, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    expected = BuildCommittedRecord()
    records.commit(expected)
    assert records.load(Strategy.TOMORROW, NOW.date()) == expected
    assert records.list_dates(Strategy.TOMORROW, limit=1) == (NOW.date(),)

    def unexpected(*args, **kwargs):
        pytest.fail("repeated freeze queries must not open a database or decode a payload")

    monkeypatch.setattr(freeze_records_module, "SQLiteSession", unexpected)
    monkeypatch.setattr(freeze_records_module, "CommittedRecordFromBytes", unexpected)
    for _ in range(5):
        assert records.load(Strategy.TOMORROW, NOW.date()) == expected
        assert records.list_dates(Strategy.TOMORROW, limit=366) == (NOW.date(),)
    assert sum(item.estimated_bytes for sources in cache.status().datasets.values() for item in sources.values()) > 0


def test_commit_updates_cached_dates_without_allowing_a_conflicting_winner(tmp_path):
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", cache=BuildFreezeReadCache(), wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    assert records.list_dates(Strategy.TOMORROW) == ()
    assert records.load(Strategy.TOMORROW, NOW.date()) is None
    records.commit(BuildCommittedRecord())
    assert records.list_dates(Strategy.TOMORROW) == (NOW.date(),)
    assert records.load(Strategy.TOMORROW, NOW.date()) == BuildCommittedRecord()
    with pytest.raises(FreezeRecordConflictError):
        records.commit(BuildCommittedRecord(sequence=2))
    assert records.load(Strategy.TOMORROW, NOW.date()) == BuildCommittedRecord()


@pytest.mark.parametrize("group_bytes", (100, 1_000_000))
def test_cache_capacity_and_eviction_preserve_verified_reads(tmp_path, group_bytes):
    cache = BuildFreezeReadCache(capacity=1, group_bytes=group_bytes)
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", cache=cache, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        records.commit(BuildCommittedRecord(strategy))
    for strategy in (Strategy.TOMORROW, Strategy.D25, Strategy.TOMORROW):
        assert records.load(strategy, NOW.date()) == BuildCommittedRecord(strategy)
    assert sum(item.estimated_bytes for sources in cache.status().datasets.values() for item in sources.values()) <= group_bytes


def test_shared_cache_isolates_profiles_and_recovery_invalidates_only_its_database(tmp_path):
    cache = BuildFreezeReadCache()
    first = SQLiteFreezeRecords(tmp_path / "v1.sqlite3", cache=cache, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    second = SQLiteFreezeRecords(tmp_path / "v2.sqlite3", cache=cache, wall_clock=lambda: NOW, sqlite_policy=SQLitePolicyFixture())
    for records, expected in ((first, BuildCommittedRecord()), (second, BuildCommittedRecord(sequence=2))):
        records.initialize()
        records.commit(expected)
        assert records.load(Strategy.TOMORROW, NOW.date()) == expected
        assert records.list_dates(Strategy.TOMORROW) == (NOW.date(),)
    with SQLiteSession(tmp_path / "v1.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run("UPDATE freeze_record SET record_bytes=?", (b"corrupt",))
    assert first.recover().quarantined == 1
    assert first.list_dates(Strategy.TOMORROW) == ()
    with pytest.raises(FreezeRecordUnavailableError, match="quarantined"):
        first.load(Strategy.TOMORROW, NOW.date())
    assert second.load(Strategy.TOMORROW, NOW.date()) == BuildCommittedRecord(sequence=2)
    assert second.list_dates(Strategy.TOMORROW) == (NOW.date(),)
