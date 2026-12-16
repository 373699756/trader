"""Formal D25 settlement keeps the target and the outcome independently readable."""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256

import pytest

from trader.http_api.response.freeze_projection import SerializeFreezeView
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.application.d25_outcome_settlement import D25OutcomeSettlementService
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import FreezeQuerySources, UnifiedFreezeQueries
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.domain.outcomes.models import D25CloseEvidence, OutcomeTarget
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord, FreezeModelDiagnostics
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import D25_MODEL_IDS, D25ScoreScale
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
from tests.helpers.shared.configuration import SQLitePolicyFixture


@pytest.mark.parametrize("historical", (False, True))
def test_frozen_d25_target_settles_without_any_benchmark_rows(tmp_path, historical):
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    records.initialize()
    target = PredictionTarget(Strategy.D25, 100)
    candidate = BuildScoredFreeze(Strategy.D25)
    item = candidate.items[0]
    assert item.quote is not None
    close_at = NOW.replace(hour=15, minute=0)
    model = D25_MODEL_IDS["v2"]
    versions = () if historical else (
        ("score_scale", D25ScoreScale("v2")),
        ("score_model", f"{model}:{'a' * 64}"),
        ("score_model_id", model),
        ("score_contract_hash", "b" * 64),
        ("rank_population", "seats"),
        ("execution_mode", "production"),
        ("production_authority", "true"),
    )
    committed = replace(
        candidate,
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
        ),),
    )
    record = CommittedFreezeRecord(committed, close_at, "scheduled")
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
    assert result["outcome_summaries"][0]["hit_count"] == 1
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
    records.commit(later_record)
    with pytest.raises(OutcomeEvidenceConflictError):
        service.settle(last_day + timedelta(days=1))
    outcome, = index.target_outcomes(later_record)
    assert (outcome.label, outcome.actual_return_pct) == ("hit", 1.0)
    with pytest.raises(OutcomeEvidenceConflictError):
        index.target_outcomes(record)
