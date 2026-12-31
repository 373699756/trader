"""Formal D25 settlement keeps the target and the outcome independently readable."""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
from tests.helpers.recommendation.publication.freeze_records import SeedHistoricalRecord
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.http_api.response.freeze_projection import SerializeFreezeView
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeQuerySources,
    UnifiedFreezeQueries,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.freeze_records import InvalidFreezeRecordError
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, OutcomeTarget
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, FreezeModelDiagnostics
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, D25ScoreScale
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.strategy_freeze_records import StrategyFreezeRecords


def _d25_record(target, close_at, *, historical=False, profile="v2"):
    candidate = BuildScoredFreeze(Strategy.D25)
    item = candidate.items[0]
    assert item.quote is not None
    model = D25_MODEL_IDS[profile]
    versions = () if historical else (
        ("score_scale", D25ScoreScale(profile)),
        ("score_model", f"{model}:{'a' * 64}"),
        ("score_model_id", model),
        ("score_contract_hash", "b" * 64),
        ("rank_population", "seats"),
        ("execution_mode", "production"),
        ("production_authority", "true"),
    )
    committed = replace(
        candidate,
        trade_date=close_at.date(),
        observed_at=close_at,
        is_formal=True,
        input_versions=(
            *versions,
            ("native", "published-input"),
            ("prediction_target", target.identity),
            ("d25_close_evidence", "official-close:published-input"),
        ),
        items=(replace(
            item,
            quote=replace(item.quote, price=100.0, source_time=close_at),
            model_diagnostics=(
                FreezeModelDiagnostics(80.0, 1.5, 0.2, 1.3, target_probability=0.68) if historical else None
            ),
            d25_probability=None if historical else 0.68,
            downside_probability=None if historical else 0.12,
            neutral_probability=None if historical else 0.20,
        ),),
    )
    return CommittedFreezeRecord(committed, close_at, "scheduled")


@pytest.mark.parametrize("profile", ("v1", "v2", "v3", "v5"))
def test_d25_profile_checks_the_saved_model_before_committing_reading_and_settling(tmp_path, profile):
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    owner = StrategyFreezeRecords(
        records,
        SQLiteFreezeRecords(tmp_path / "shared.sqlite3", sqlite_policy=policy),
        SQLiteFreezeRecords(tmp_path / "targets.sqlite3", sqlite_policy=policy, grouped=True),
        profile, PredictionTarget(Strategy.TOMORROW, 500),
    )
    other = replace(owner, profile="v3" if profile != "v3" else "v2")
    owner.initialize()
    strategy = Strategy.D25
    close = NOW.replace(hour=15, minute=0)
    target = PredictionTarget(strategy, 100)
    record = _d25_record(target, close, profile=profile)
    seat, = record.freeze.items
    incomplete = replace(seat, downside_probability=None, neutral_probability=None)
    with pytest.raises(InvalidFreezeRecordError, match="three probabilities"):
        owner.commit(replace(record, freeze=replace(record.freeze, items=(incomplete,))))
    assert owner.load(strategy, close.date()) is None
    with pytest.raises(InvalidFreezeRecordError, match="different scoring profile"):
        other.commit(record)
    assert not owner.list_dates(strategy)
    owner.commit(record)
    assert owner.load(strategy, close.date()) == record
    assert owner.load_history(strategy, close.date()).record_bytes == CommittedRecordBytes(record)
    for load in (other.load, other.load_history):
        with pytest.raises(InvalidFreezeRecordError, match="different scoring profile"):
            load(strategy, close.date())
    assert other.list_dates(strategy, year=close.year, month=close.month) == ()
    assert other.list_settlement_dates(strategy, after=None, limit=1) == ()
    assert other.recent_history_hashes(strategy, limit=1) == ()
    index = SQLiteOutcomeEvidenceIndex(tmp_path / "research", other, sqlite_policy=policy)
    assert not index.pending_d25_targets(limit=1)

    # A historical D25 row with no profile identity keeps its original interpretation.
    legacy = _d25_record(target, close - timedelta(days=1), historical=True)
    with pytest.raises(InvalidFreezeRecordError, match="missing or different scoring profile"):
        owner.commit(legacy)
    SeedHistoricalRecord(records, legacy)
    assert other.list_dates(strategy, limit=1) == (legacy.trade_date,)
    assert other.recent_history_hashes(strategy, limit=1) == (
        (legacy.trade_date, sha256(CommittedRecordBytes(legacy)).digest()),
    )
    assert other.load_history(strategy, legacy.trade_date).record_bytes == CommittedRecordBytes(legacy)
    assert [item.snapshot_id for item in index.pending_d25_targets(limit=8)] == [legacy.version]


@pytest.mark.parametrize("historical", (False, True))
def test_frozen_d25_target_settles_without_any_benchmark_rows(tmp_path, historical):
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    records.initialize()
    target = PredictionTarget(Strategy.D25, 100)
    close_at = NOW.replace(hour=15, minute=0)
    record = _d25_record(target, close_at, historical=historical)
    committed = record.freeze
    if historical:
        SeedHistoricalRecord(records, record)
    else:
        records.commit(record)
    index = SQLiteOutcomeEvidenceIndex(tmp_path / "research", records, sqlite_policy=policy)
    last_day = close_at + timedelta(days=7)

    class Market:
        def read_d25_close_evidence(
            self, targets: Sequence[OutcomeTarget], observed_at: datetime,
        ) -> tuple[D25CloseEvidence, ...]:
            assert [item.prediction_target for item in targets] == [target.identity]
            day = date.fromisoformat(targets[0].recommend_date)
            if observed_at < last_day + (day - close_at.date()):
                return ()
            return (D25CloseEvidence(
                "600001", day,
                (day + timedelta(days=2), day + timedelta(days=3), day + timedelta(days=6), day + timedelta(days=7)),
                "published-close-prices", Decimal("100"), Decimal("100"),
                (Decimal("100"), Decimal("101"), Decimal("101"), Decimal("102")),
            ),)

    class Clock:
        def now(self):
            return last_day

    service = D25OutcomeSettlementService(Market(), index)
    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), records, Clock(), FreezeQuerySources(outcome_summaries=index)
    )
    before = queries.history(Strategy.D25, close_at.date())
    assert SerializeFreezeView(before)["items"][0]["d25_outcome"] == "pending"
    assert service.settle(last_day - timedelta(minutes=1)).settled == 0
    assert service.settle(last_day).settled == 1
    assert service.settle(last_day).settled == 0
    after = queries.history(Strategy.D25, close_at.date())
    result = SerializeFreezeView(after)
    assert result["items"][0]["d25_outcome"] == "hit"
    scores = result["items"][0]["scores"]
    assert scores["target_probability"] == 0.68
    assert ("predicted_net_excess_pct" in scores) is historical
    assert result["top_scores"] == result["items"]
    assert result["items"][0]["actual_return_pct"] == 1.0
    assert result["items"][0]["d25_returns_pct"] == [0.0, 1.0, 1.0, 2.0]
    assert result["items"][0]["scores"]["target_probability"] == 0.68
    summaries = result["outcome_summaries"]
    assert isinstance(summaries, list)
    assert summaries[0]["hit_count"] == 1
    assert summaries[0]["positive_count"] is None
    assert summaries[0]["freeze_dates"] == [close_at.date().isoformat()]
    assert before.etag != after.etag

    # Change the exact mean but retain the saved hit label and a matching digest.
    database = tmp_path / "research" / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        document = json.loads(connection.run("SELECT record_bytes FROM recommendation_outcomes").require_one()[0])
        document["future_closes"][3] = "101.99"
        payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        connection.run("UPDATE recommendation_outcomes SET record_bytes=?, record_hash=?", (payload, sha256(payload).digest()))
    with pytest.raises(OutcomeEvidenceConflictError):
        index.target_outcomes(record)
    with pytest.raises(OutcomeEvidenceConflictError):
        index.summaries(Strategy.D25)
    with pytest.raises(OutcomeEvidenceConflictError):
        service.settle(last_day)

    next_close = close_at + timedelta(days=1)
    seat = committed.items[0]
    assert seat.quote is not None
    later = replace(
        committed, trade_date=next_close.date(), observed_at=next_close,
        items=(replace(seat, quote=replace(seat.quote, source_time=next_close)),),
    )
    later_record = CommittedFreezeRecord(later, next_close, "scheduled")
    if historical:
        SeedHistoricalRecord(records, later_record)
    else:
        records.commit(later_record)
    with pytest.raises(OutcomeEvidenceConflictError):
        service.settle(last_day + timedelta(days=1))
    outcome, = index.target_outcomes(later_record)
    assert (outcome.label, outcome.actual_return_pct) == ("hit", 1.0)
    with pytest.raises(OutcomeEvidenceConflictError):
        index.target_outcomes(record)
