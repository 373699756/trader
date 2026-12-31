import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from tests.helpers.recommendation.publication.freeze_identity import NOW, BuildScoredFreeze
from tests.helpers.recommendation.publication.tomorrow_projection import (
    EVALUATED_AT,
    PROJECT_ROOT,
    _native_input,
    _verified_feature,
)
from tests.helpers.recommendation.runtime.scheduler import FixedClock
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.http_api.response.freeze_projection import SerializeFreezeView
from trader.infra.sqlite_codec import EncodeDate, EncodeHash, EncodeTime
from trader.infra.sqlite_connection import EnsureSQLiteSchema, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_observation import SQLiteActivity, SQLiteObservation
from trader.recommendation.application.pipeline.final_selection.freeze_projection import (
    BuildScoredLocal,
    ScoredProjectionInputs,
    _official_close_evidence,
)
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.freeze_coordinator import (
    FreezeRuntimeIdentity,
    ScoredFreezeCoordinator,
)
from trader.recommendation.application.pipeline.freeze_publish.history_views import HistoryReadViews
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeQuerySources,
    FreezeView,
    HistoryPendingError,
    UnifiedFreezeQueries,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.pipeline.local_score.model_router import ModelScoringRouter
from trader.recommendation.application.pipeline.local_score.tomorrow_probability import (
    TomorrowProbabilityCapability,
    TomorrowScoringPlan,
)
from trader.recommendation.application.ports.freeze_records import (
    FreezeRecordConflictError,
    FreezeRecordUnavailableError,
    InvalidFreezeRecordError,
)
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.application.ports.runtime import SettlementUnavailableError
from trader.recommendation.application.ports.scoring import TomorrowNativeInput
from trader.recommendation.application.tomorrow.v1.plan import V1_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v2.plan import V2_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v3.plan import V3_TOMORROW_PLAN
from trader.recommendation.application.tomorrow.v5.plan import V5_TOMORROW_PLAN
from trader.recommendation.application.tomorrow_outcome_settlement import TomorrowOutcomeSettlementService
from trader.recommendation.domain.market.history_alignment import ModelHistoryQuality
from trader.recommendation.domain.market.models import Board, Evidence, FeatureSnapshot
from trader.recommendation.domain.market.return_probabilities import ReturnProbabilities
from trader.recommendation.domain.market.tomorrow_probability import BuildTomorrowFeatures
from trader.recommendation.domain.market.v5.features import ModelPriceVolumeSequence
from trader.recommendation.domain.outcomes.models import OutcomeTarget, TomorrowCloseEvidence
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.tomorrow_target import TOMORROW_CLOSE_GAIN_TARGET
from trader.recommendation.domain.publication.freeze_identity import CommittedFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    TOMORROW_PROBABILITY_SCORE_SCALE,
    WEIGHTED_EVIDENCE_SCORE_SCALE,
)
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes, CommittedRecordFromBytes
from trader.recommendation.infra.persistence.freeze_records import _GROUPED_SCHEMA, SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.recommendation.infra.persistence.strategy_freeze_records import StrategyFreezeRecords
from trader.recommendation.infra.policy_settings import BuildRecommendationPolicy
from trader.recommendation.infra.settings.loading import LoadStrategySettings


def _current(*, close_evidence: bool, quote_time, target=None, profile=None):
    current = BuildScoredFreeze()
    versions = (
        ("native", "published_input"),
        ("score_scale", TOMORROW_PROBABILITY_SCORE_SCALE),
        ("score_model", "model_digest"),
        ("score_model_id", "model_digest" if target is not None else TOMORROW_CLOSE_GAIN_TARGET),
        ("prediction_target", target.identity if target is not None else TOMORROW_CLOSE_GAIN_TARGET),
        ("score_contract_hash", "model_digest"),
    )
    if close_evidence:
        versions += (("tomorrow_close_evidence", "official-close:published_input"),)
    if profile is not None:
        versions += (("scoring_profile", profile),)
    item = current.items[0]
    assert item.quote is not None
    return replace(
        current,
        observed_at=quote_time.replace(hour=15, minute=1),
        trade_date=quote_time.date(),
        input_versions=versions,
        items=(replace(
            item,
            quote=replace(item.quote, source_time=quote_time, price=100.0),
            final_score=25.0,
            tomorrow_probability=0.25,
            downside_probability=0.0,
            neutral_probability=0.75,
        ),),
    )


def test_formal_tomorrow_rejects_an_intraday_quote_even_with_a_claimed_close():
    current = _current(close_evidence=True, quote_time=NOW, target=PredictionTarget(Strategy.TOMORROW, 800))
    with pytest.raises(ValueError, match="closing evidence"):
        replace(current, is_formal=True)


def test_profile_write_rejects_intraday_and_restores_only_the_matching_formal_record(tmp_path):
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    shared = SQLiteFreezeRecords(tmp_path / "shared.sqlite3", sqlite_policy=policy)
    grouped = SQLiteFreezeRecords(tmp_path / "targets.sqlite3", sqlite_policy=policy, grouped=True)
    strategy = Strategy.TOMORROW
    target = PredictionTarget(strategy, 500)
    owner = StrategyFreezeRecords(records, shared, grouped, "v2", target)
    other = StrategyFreezeRecords(records, shared, grouped, "v3", target)
    owner.initialize()
    day = NOW.date()
    draft = _current(close_evidence=False, quote_time=NOW, target=target, profile="v2")
    draft = replace(draft, observed_at=NOW)
    close = NOW.replace(hour=15, minute=0)
    for timestamp in (NOW, close):
        with pytest.raises(ValueError, match="formal closing"):
            owner.commit(CommittedFreezeRecord(draft, timestamp, "close_fallback"))
    assert owner.list_dates(strategy) == ()
    assert owner.tomorrow_settlement_records(day) == ()
    formal = replace(
        _current(close_evidence=True, quote_time=close, target=target, profile="v2"),
        observed_at=close, is_formal=True,
    )
    with pytest.raises(ValueError, match="closing evidence"):
        replace(formal, items=(replace(formal.items[0], quote=None),))
    assert CommittedFreezeRecord(replace(formal, items=()), close, "scheduled").freeze.items == ()
    with pytest.raises(ValueError, match="15:00"):
        CommittedFreezeRecord(formal, close + timedelta(seconds=1), "scheduled")
    record = CommittedFreezeRecord(formal, close, "close_fallback")
    incomplete = replace(formal.items[0], downside_probability=None, neutral_probability=None)
    with pytest.raises(InvalidFreezeRecordError, match="three probabilities"):
        owner.commit(replace(record, freeze=replace(formal, items=(incomplete,))))
    assert owner.load(strategy, day) is None
    owner.commit(record)
    assert owner.load(strategy, day) == record
    assert owner.list_dates(strategy) == (day,)
    assert owner.tomorrow_settlement_records(day) == (record,)
    for load in (other.load, other.load_history):
        with pytest.raises(FreezeRecordUnavailableError, match="different scoring profile"):
            load(strategy, day)
    assert other.list_dates(strategy) == other.list_dates(strategy, year=day.year, month=day.month) == ()
    assert other.list_settlement_dates(strategy, after=None, limit=64) == ()
    assert other.recent_history_hashes(strategy, limit=31) == ()
    assert other.tomorrow_settlement_records(day) == ()
    for route, status in ((other, "persistence_failed"), (owner, "already_frozen")):
        coordinator = ScoredFreezeCoordinator(
            UnifiedFreezeIndex(), route, FixedClock(close + timedelta(minutes=10)),
            runtime_identity=FreezeRuntimeIdentity(formal.config_version, formal.strategy_version), strategy=strategy,
        )
        assert coordinator.restore(day).status == status
    assert replace(owner, target=PredictionTarget(strategy, 800)).load(strategy, day) == record


def test_independent_record_in_shared_history_neither_shadows_nor_blocks_a_profile(tmp_path, caplog):
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(tmp_path / "v3.sqlite3", sqlite_policy=policy)
    shared = SQLiteFreezeRecords(tmp_path / "shared.sqlite3", sqlite_policy=policy)
    grouped = SQLiteFreezeRecords(tmp_path / "targets.sqlite3", sqlite_policy=policy, grouped=True)
    strategy = Strategy.TOMORROW
    target = PredictionTarget(strategy, 500)
    owner = StrategyFreezeRecords(records, shared, grouped, "v3", target, owns_legacy_settlement=True)
    owner.initialize()
    shared.initialize()
    close = NOW.replace(hour=15, minute=0)
    day = close.date()

    def formal(at, profile):
        freeze = _current(close_evidence=True, quote_time=at, target=target, profile=profile)
        return CommittedFreezeRecord(replace(freeze, is_formal=True, observed_at=at), at, "scheduled")

    legacy = formal(close - timedelta(days=1), None)
    shared.commit(legacy)
    foreign = formal(close, "v2")
    shared.commit(foreign)
    assert owner.load(strategy, day) is None and owner.load_history(strategy, day) is None
    assert "共享历史库含独立档位冻结" in caplog.text
    assert owner.tomorrow_settlement_records(day) == ()
    for route in (owner, replace(owner, profile="v1"), replace(owner, profile="v2")):
        assert route.list_dates(strategy, limit=1) == (legacy.trade_date,)
        assert route.list_dates(strategy, year=day.year, month=day.month) == (legacy.trade_date,)
        assert route.list_settlement_dates(strategy, after=None, limit=64) == (legacy.trade_date,)
        assert route.recent_history_hashes(strategy, limit=1) == (
            (legacy.trade_date, sha256(CommittedRecordBytes(legacy)).digest()),
        )
        assert route.load_history(strategy, legacy.trade_date).record_bytes == CommittedRecordBytes(legacy)
        assert route.tomorrow_settlement_records(legacy.trade_date) == (legacy,)
    correct = formal(close, "v3")
    owner.commit(correct)
    assert owner.load(strategy, day) == correct
    assert owner.load_history(strategy, day).version == correct.version
    assert owner.tomorrow_settlement_records(day) == (correct,)
    assert shared.load(strategy, day) == foreign


def test_independent_tomorrow_freezes_preserve_read_only_grouped_history_and_its_hit_rate(tmp_path):
    policy = SQLitePolicyFixture()
    shared = SQLiteFreezeRecords(tmp_path / "shared" / "freeze.sqlite3", sqlite_policy=policy)
    grouped_path = tmp_path / "shared" / "targets.sqlite3"
    grouped = SQLiteFreezeRecords(grouped_path, sqlite_policy=policy, grouped=True)
    profile_a = SQLiteFreezeRecords(tmp_path / "v2" / "freeze.sqlite3", sqlite_policy=policy)
    profile_b = SQLiteFreezeRecords(tmp_path / "v3" / "freeze.sqlite3", sqlite_policy=policy)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    owner_a = StrategyFreezeRecords(profile_a, shared, grouped, "v2", target, owns_legacy_settlement=True)
    owner_b = StrategyFreezeRecords(profile_b, shared, grouped, "v3", target)
    owner_a.initialize()
    owner_b.initialize()
    assert not grouped_path.exists()
    close = NOW.replace(hour=15, minute=0)
    legacy = _current(close_evidence=True, quote_time=close, target=target)
    legacy_record = CommittedFreezeRecord(replace(legacy, is_formal=True), legacy.observed_at, "close_fallback")
    legacy_bytes = CommittedRecordBytes(legacy_record)
    grouped_path.parent.mkdir()
    with (
        SQLiteSession(grouped_path, SQLiteConnectionOptions(), sqlite_policy=policy) as connection,
        SQLiteTransaction(connection, immediate=True),
    ):
        EnsureSQLiteSchema(connection, _GROUPED_SCHEMA, allow_create=True, exact=True)
        connection.run(
            "INSERT INTO freeze_record VALUES (?,?,?,?,?,?,?,?,'committed',NULL,?)",
            (
                Strategy.TOMORROW.value, EncodeDate(legacy_record.trade_date), legacy_record.version,
                EncodeHash(legacy_record.payload_hash), sha256(legacy_bytes).digest(), legacy_bytes,
                EncodeTime(legacy_record.committed_at), legacy_record.commit_kind, target.identity,
            ),
        )
        connection.run(
            "INSERT INTO tomorrow_profile_day VALUES (?,?,?),(?,?,?),(?,?,?)",
            ("v1", EncodeDate(legacy_record.trade_date), legacy_record.version,
             "v2", EncodeDate(legacy_record.trade_date), legacy_record.version,
             "v3", EncodeDate(legacy_record.trade_date), legacy_record.version),
        )
        # A second target on the same day has unreadable bytes. The first target must still settle.
        connection.run(
            "INSERT INTO freeze_record SELECT strategy,trade_date,?,freeze_hash,record_hash,?,"
            "committed_at,commit_kind,status,failure_code,? FROM freeze_record WHERE freeze_id=?",
            ("damaged-target", b"damaged", PredictionTarget(Strategy.TOMORROW, 800).identity, legacy_record.version),
        )
    archived_database = grouped_path.read_bytes()
    with pytest.raises(FreezeRecordUnavailableError, match="read-only"):
        grouped.initialize()
    assert owner_a.load(Strategy.TOMORROW, close.date()) == legacy_record
    assert owner_b.load_history(Strategy.TOMORROW, close.date()).version == legacy_record.version
    v1 = replace(owner_a, profile="v1", owns_legacy_settlement=False)
    assert v1.load_history(Strategy.TOMORROW, close.date()).record_bytes == legacy_bytes
    assert v1.list_dates(Strategy.TOMORROW) == (close.date(),)
    assert v1.recent_history_hashes(Strategy.TOMORROW, limit=1) == ((close.date(), sha256(legacy_bytes).digest()),)
    assert v1.tomorrow_settlement_records(close.date()) == ()

    current = _current(close_evidence=True, quote_time=close, target=target, profile="v2")
    with pytest.raises(FreezeRecordConflictError):
        owner_a.commit(CommittedFreezeRecord(replace(current, is_formal=True), current.observed_at, "close_fallback"))
    next_close = close + timedelta(days=1)
    records = []
    for lane, profile in ((owner_a, "v2"), (owner_b, "v3")):
        current = _current(close_evidence=True, quote_time=next_close, target=target, profile=profile)
        record = CommittedFreezeRecord(replace(current, is_formal=True), current.observed_at, "close_fallback")
        lane.commit(record)
        assert lane.load(Strategy.TOMORROW, next_close.date()) == record
        assert lane.load_history(Strategy.TOMORROW, next_close.date()).version == record.version
        records.append(record)
    assert len({item.version for item in records}) == len(records)
    assert owner_a.tomorrow_settlement_records(close.date()) == (legacy_record,)
    assert owner_b.tomorrow_settlement_records(close.date()) == ()
    assert grouped_path.read_bytes() == archived_database

    shared_outcome_path = tmp_path / "research" / "tomorrow" / "outcomes.sqlite3"
    first = SQLiteOutcomeEvidenceIndex(
        tmp_path / "research" / "v2", owner_a, sqlite_policy=policy, tomorrow_database=shared_outcome_path,
        tomorrow_settlement_records=owner_a.tomorrow_settlement_records,
    )
    second = SQLiteOutcomeEvidenceIndex(
        tmp_path / "research" / "v3", owner_b, sqlite_policy=policy, tomorrow_database=shared_outcome_path,
        tomorrow_settlement_records=owner_b.tomorrow_settlement_records,
    )

    class Market:
        publication_available = False

        def read_tomorrow_close_evidence(self, targets, observed_at):
            if not self.publication_available:
                return ()
            assert observed_at.date() == next_close.date() + timedelta(days=1)
            return tuple(
                TomorrowCloseEvidence(
                    "600001", day, day + timedelta(days=1), "publication-after-close",
                    Decimal("100"), Decimal("100"), Decimal("105"), False, Decimal("100"), Decimal("105"),
                )
                for day in (close.date(), next_close.date())
            )

    market = Market()
    service = TomorrowOutcomeSettlementService(market, first)
    observed = next_close + timedelta(days=1)

    class Clock:
        def now(self):
            return observed

    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), owner_b, Clock(),
        FreezeQuerySources(outcome_summaries=second),
    )
    before = queries.history(Strategy.TOMORROW, close.date())
    assert SerializeFreezeView(before)["items"][0]["tomorrow_outcome"] == "pending"

    class LoadingOutcomes:
        def summaries(self, strategy, *, limit=31):
            raise HistoryPendingError("history_views_busy")

        def target_outcomes(self, record):
            raise HistoryPendingError("history_views_busy")

    loading = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), owner_b, Clock(),
        FreezeQuerySources(outcome_summaries=LoadingOutcomes()),
    ).history(Strategy.TOMORROW, close.date())
    assert loading.freeze_version == before.freeze_version
    assert loading.etag != before.etag
    assert loading.read_reasons == ("outcome_summary_pending", "settlement_pending")
    assert before.read_reasons == ()
    assert loading.degraded_reasons == before.degraded_reasons
    assert SerializeFreezeView(loading)["read_reasons"] == ["outcome_summary_pending", "settlement_pending"]

    assert service.settle(observed).settled == 0
    market.publication_available = True
    assert service.settle(observed).settled == 2
    assert service.settle(observed).settled == 0
    assert TomorrowOutcomeSettlementService(market, second).settle(observed).settled == 1
    recommend, selected = second.summaries(Strategy.TOMORROW)
    assert recommend.prediction_target == target.identity
    assert (recommend.sample_count, recommend.complete_count, recommend.hit_count) == (2, 2, 2)
    assert (selected.sample_count, selected.complete_count, selected.hit_count) == (2, 2, 2)
    assert selected.positive_count is None and recommend.positive_count is None
    assert selected.freeze_dates == recommend.freeze_dates == (next_close.date(), close.date())
    assert second.summaries(Strategy.TOMORROW, limit=1)[1].freeze_dates == (next_close.date(),)
    for record in (*records, legacy_record):
        hit, = second.target_outcomes(record)
        assert (hit.code, hit.label, hit.actual_return_pct) == ("600001", "hit", 5.0)
    after = queries.history(Strategy.TOMORROW, close.date())
    single_day = queries.history(Strategy.TOMORROW, close.date(), include_summary=False)
    assert single_day.items == after.items
    assert not single_day.outcome_summaries and not single_day.read_reasons
    assert single_day.etag != after.etag
    assert SerializeFreezeView(after)["items"][0]["tomorrow_outcome"] == "hit"
    assert SerializeFreezeView(after)["items"][0]["actual_return_pct"] == 5.0
    assert before.etag != after.etag


def test_background_history_reloads_formal_outcome_and_summary_after_restart(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    path = tmp_path / "freeze.sqlite3"
    records = SQLiteFreezeRecords(path, sqlite_policy=policy)
    records.initialize()
    target = PredictionTarget(Strategy.TOMORROW, 500)
    close = NOW.replace(hour=15, minute=0)
    freeze = _current(close_evidence=True, quote_time=close, target=target, profile="v2")
    record = CommittedFreezeRecord(replace(freeze, is_formal=True), freeze.observed_at, "close_fallback")
    records.commit(record)
    observed = close + timedelta(days=1)
    clock = FixedClock(observed)
    request_sql = SQLiteObservation()

    class Market:
        def read_tomorrow_close_evidence(
            self, targets: Sequence[OutcomeTarget], observed_at: datetime,
        ) -> tuple[TomorrowCloseEvidence, ...]:
            assert [item.snapshot_id for item in targets] == [record.version]
            return (TomorrowCloseEvidence(
                "600001", record.trade_date, observed_at.date(), "published",
                Decimal(100), Decimal(100), Decimal(105), False, Decimal(100), Decimal(105),
            ),)

    def history(views: HistoryReadViews) -> FreezeView:
        queries = UnifiedFreezeQueries(
            UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), views, clock, FreezeQuerySources(outcome_summaries=views),
        )
        pending_reasons = {"history_pending", "outcome_summary_pending", "settlement_pending"}
        with request_sql.bind():
            for _ in range(40):
                try:
                    dates = queries.dates(Strategy.TOMORROW, year=close.year, month=close.month)
                except HistoryPendingError:
                    continue
                result = queries.history(Strategy.TOMORROW, record.trade_date)
                if pending_reasons.intersection(result.read_reasons):
                    continue
                assert dates == (record.trade_date,)
                assert result.frozen and result.freeze_version == record.freeze.version
                assert result.status == "ready" and result.etag
                return result
        pytest.fail("background history did not finish within the retry budget")

    outcomes = SQLiteOutcomeEvidenceIndex(tmp_path, records, sqlite_policy=policy)
    views = HistoryReadViews(records, outcomes, monotonic=clock.monotonic)
    assert views.start()
    try:
        pending = history(views)
        assert pending.items[0].tomorrow_outcome == "pending"
        assert [summary.complete_count for summary in pending.outcome_summaries] == [0, 0]
        assert TomorrowOutcomeSettlementService(Market(), outcomes).settle(observed).settled == 1
        clock.current += timedelta(seconds=2)
        settled = history(views)
        assert (settled.items[0].tomorrow_outcome, settled.items[0].actual_return_pct) == ("hit", 5.0)
        assert [
            (summary.tier, summary.sample_count, summary.complete_count, summary.hit_count)
            for summary in settled.outcome_summaries
        ] == [("recommend", 1, 1, 1), ("selected", 1, 1, 1)]
        assert settled.etag != pending.etag
    finally:
        assert views.stop().completed

    reopened = SQLiteFreezeRecords(path, sqlite_policy=policy)
    reloaded = SQLiteOutcomeEvidenceIndex(tmp_path, reopened, sqlite_policy=policy)
    restarted = HistoryReadViews(reopened, reloaded, monotonic=clock.monotonic)
    assert restarted.start()
    try:
        assert history(restarted) == settled
    finally:
        assert restarted.stop().completed
    assert request_sql.snapshot() == SQLiteActivity()


@pytest.mark.parametrize("mutation", ("other_day", "other_stock", "label", "next_close", "raw", "horizon", "strategy"))
def test_conflicting_tomorrow_evidence_is_never_published_counted_or_resettled(tmp_path: Path, mutation: str) -> None:
    policy = SQLitePolicyFixture()
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    target = PredictionTarget(Strategy.TOMORROW, 500)
    close = NOW.replace(hour=15, minute=0)
    records: list[CommittedFreezeRecord] = []
    for day in (close, close + timedelta(days=1)):
        freeze = _current(close_evidence=True, quote_time=day, target=target, profile="v2")
        record = CommittedFreezeRecord(replace(freeze, is_formal=True), freeze.observed_at, "close_fallback")
        freezes.commit(record)
        records.append(record)

    class Market:
        def read_tomorrow_close_evidence(
            self, targets: Sequence[OutcomeTarget], observed_at: datetime,
        ) -> tuple[TomorrowCloseEvidence, ...]:
            return tuple(
                TomorrowCloseEvidence(
                    "600001", record.trade_date, record.trade_date + timedelta(days=1), "published",
                    Decimal(100), Decimal(100), Decimal(price), False, Decimal(100), Decimal(price),
                )
                for record, price in zip(records, (105, 95), strict=True)
            )

    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    service = TomorrowOutcomeSettlementService(Market(), index)
    observed = close + timedelta(days=2)
    assert service.settle(observed).settled == 2
    first, second = records
    selected = index.summaries(Strategy.TOMORROW)[1]
    assert (selected.hit_count, selected.complete_count) == (1, 2)
    database = tmp_path / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        if mutation in ("horizon", "strategy"):
            query = (
                "UPDATE recommendation_outcomes SET horizon=5 WHERE snapshot_id=?"
                if mutation == "horizon" else "UPDATE recommendation_outcomes SET strategy='d25' WHERE snapshot_id=?"
            )
            connection.run(query, (second.version,))
        else:
            payload = connection.run(
                "SELECT record_bytes FROM recommendation_outcomes WHERE snapshot_id=?",
                (first.version if mutation == "other_day" else second.version,),
            ).require_one()[0]
            if mutation != "other_day":
                document = json.loads(payload)
                field, value = {
                    "other_stock": ("stock_code", "600002"), "label": ("label", "hit"),
                    "next_close": ("next_close", "105"), "raw": ("signal_raw_close", "101"),
                }[mutation]
                document[field] = value
                payload = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
            connection.run(
                "UPDATE recommendation_outcomes SET record_bytes=?, record_hash=? WHERE snapshot_id=?",
                (payload, sha256(payload).digest(), second.version),
            )
    before = database.read_bytes()
    assert index.target_outcomes(first)[0].actual_return_pct == 5.0
    history = freezes.load_history(Strategy.TOMORROW, second.trade_date)
    assert history is not None
    with pytest.raises(OutcomeEvidenceConflictError):
        index.target_outcomes(history)
    with pytest.raises(OutcomeEvidenceConflictError):
        index.summaries(Strategy.TOMORROW)
    with pytest.raises(OutcomeEvidenceConflictError):
        service.settle(observed)
    assert database.read_bytes() == before


def test_failed_outcome_database_read_keeps_the_same_scan_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    policy = SQLitePolicyFixture()
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    close = NOW.replace(hour=15, minute=0)
    target = PredictionTarget(Strategy.TOMORROW, 500)
    for offset in range(2):
        freeze = _current(close_evidence=True, quote_time=close + timedelta(days=offset), target=target, profile="v2")
        freezes.commit(CommittedFreezeRecord(replace(freeze, is_formal=True), freeze.observed_at, "close_fallback"))
    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    index.initialize()
    attempts = []

    def unavailable(*args: object, **kwargs: object) -> None:
        attempts.append(1)
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr("trader.recommendation.infra.persistence.outcome_evidence_index.SQLiteSession", unavailable)
        with pytest.raises(SettlementUnavailableError):
            index.pending_tomorrow_targets(limit=2)
    assert len(attempts) == 1
    assert index.settlement_scan_at_start(Strategy.TOMORROW)
    first, = index.pending_tomorrow_targets(limit=1)
    assert first.recommend_date == close.date().isoformat()
    assert not index.settlement_scan_at_start(Strategy.TOMORROW)
    assert index.settlement_scan_at_start(Strategy.D25)
    assert len(index.pending_tomorrow_targets(limit=2)) == 1
    assert index.settlement_scan_at_start(Strategy.TOMORROW)


def test_bad_tomorrow_date_cannot_block_later_pages_or_be_cleared_by_a_clean_page(tmp_path: Path) -> None:
    policy = SQLitePolicyFixture()
    freezes = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=policy)
    freezes.initialize()
    target = PredictionTarget(Strategy.TOMORROW, 500)
    close = NOW.replace(hour=15, minute=0)
    observed = close + timedelta(days=4)
    calls: list[tuple[str, ...]] = []

    def commit(offset: int) -> CommittedFreezeRecord:
        freeze = _current(close_evidence=True, quote_time=close + timedelta(days=offset), target=target, profile="v2")
        record = CommittedFreezeRecord(replace(freeze, is_formal=True), freeze.observed_at, "close_fallback")
        freezes.commit(record)
        return record

    class Market:
        def read_tomorrow_close_evidence(
            self, targets: Sequence[OutcomeTarget], observed_at: datetime,
        ) -> tuple[TomorrowCloseEvidence, ...]:
            calls.append(tuple(item.snapshot_id for item in targets))
            return tuple(
                TomorrowCloseEvidence(
                    "600001", day, day + timedelta(days=1), "published",
                    Decimal(100), Decimal(100), Decimal(106), False, Decimal(100), Decimal(106),
                )
                for day in (close.date() + timedelta(days=offset) for offset in range(4))
            )

    first, second = commit(0), commit(1)
    index = SQLiteOutcomeEvidenceIndex(tmp_path, freezes, sqlite_policy=policy)
    assert TomorrowOutcomeSettlementService(Market(), index).settle(observed).settled == 2
    database = tmp_path / "outcomes.sqlite3"
    with SQLiteSession(database, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        connection.run(
            "UPDATE recommendation_outcomes SET (record_hash,record_bytes)="
            "(SELECT record_hash,record_bytes FROM recommendation_outcomes WHERE snapshot_id=?) WHERE snapshot_id=?",
            (first.version, second.version),
        )
    third, fourth = commit(2), commit(3)
    service = TomorrowOutcomeSettlementService(Market(), index, target_limit=1)
    for valid in (third, fourth):
        with pytest.raises(OutcomeEvidenceConflictError):
            service.settle(observed)
        outcome, = index.target_outcomes(valid)
        assert (outcome.label, outcome.actual_return_pct) == ("hit", 6.0)
    with pytest.raises(OutcomeEvidenceConflictError):
        service.settle(observed)
    assert calls == [(first.version, second.version), (third.version,), (fourth.version,)]
    with pytest.raises(OutcomeEvidenceConflictError):
        index.target_outcomes(second)


def test_probability_feature_contract_distinguishes_actual_volume_and_invalid_bars():
    assert BuildTomorrowFeatures(10.0, 10.0, 10.0, 10.0, 500.0, Board.MAIN)[2] == 0.5
    assert BuildTomorrowFeatures(10.0, 10.0, 10.0, 11.0, 500.0, Board.MAIN) is None
    assert BuildTomorrowFeatures(10.0, 10.0, 10.0, 10.0, 0.0, Board.MAIN) is None


def test_scoring_uses_shared_probability_to_rank_without_a_net_return_gate(application_feature_factory):
    class Predictor:
        identity = "a" * 64

        def predict_probabilities(self, rows):
            return tuple(ReturnProbabilities(0.2, 0.7 - index * 0.1, 0.10 + index * 0.10) for index in range(len(rows)))

    source_time = EVALUATED_AT - timedelta(seconds=5)
    features = []
    for index in range(3):
        feature = _verified_feature(application_feature_factory(f"60000{index}", source_time))
        features.append(
            replace(
                feature, history_days=61,
                quote=replace(feature.quote, volume=1_000_000.0),
                model_history_quality=ModelHistoryQuality("history_window_insufficient"),
            )
        )
    policy = BuildRecommendationPolicy(LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json"))
    policy = replace(policy, selection=replace(policy.selection, thresholds={"tomorrow": 0.0, "d25": 0.0}))
    scorer = ModelScoringRouter("v2", {Strategy.TOMORROW: TomorrowProbabilityCapability(V2_TOMORROW_PLAN, Predictor())})
    projection = BuildScoredLocal(
        _native_input(tuple(features)),
        policy,
        sequence=1,
        runtime=ScoredProjectionInputs(model_scoring=scorer),
    )
    ranked = sorted((item for item in projection.local.items if item.selected), key=lambda item: item.rank)
    assert [item.code for item in ranked] == ["600002", "600001", "600000"], projection.local.filter_aggregates
    assert [item.final_score for item in ranked] == pytest.approx([30.0, 20.0, 10.0])
    assert all(item.model_diagnostics is None for item in ranked)
    assert dict(projection.local.input_versions)["prediction_target"] == TOMORROW_CLOSE_GAIN_TARGET


@pytest.mark.parametrize("plan", (V2_TOMORROW_PLAN, V3_TOMORROW_PLAN, V5_TOMORROW_PLAN))
@pytest.mark.parametrize("case", ("board_limit", "both_seated", "actual_tie"))
def test_tomorrow_uses_exact_probabilities_through_frozen_history(
    tmp_path: Path, application_feature_factory: Callable[[str, datetime], FeatureSnapshot],
    plan: TomorrowScoringPlan, case: str,
) -> None:
    lower, higher = 0.32010267291462835, 0.3201026729146284
    assert lower < higher and lower * 100 == higher * 100
    values, expected = {
        "board_limit": ((0.9, 0.8, 0.7, lower, higher), (1, 2, 3, 5)),
        "both_seated": ((0.9, 0.8, lower, higher, 0.1), (1, 2, 4, 3)),
        "actual_tie": ((0.9, 0.8, 0.7, higher, higher), (1, 2, 3, 4)),
    }[case]

    class Predictor:
        identity = "b" * 64

        def predict_probability(self, features: tuple[float, ...]) -> float:
            raise AssertionError("selection must use the same prediction batch")

        def predict_probabilities(self, rows: tuple[tuple[float, ...], ...]) -> tuple[ReturnProbabilities, ...]:
            assert len(rows) == len(values)
            return tuple(ReturnProbabilities(0.05, 0.95 - value, value) for value in values)

    close = EVALUATED_AT.replace(hour=15, minute=0)
    dates = tuple(close.date() - timedelta(days=61 - index) for index in range(61))
    features = []
    for index in range(1, 6):
        code = f"60000{index}"
        feature = _verified_feature(application_feature_factory(code, close))
        features.append(replace(
            feature, quote=replace(feature.quote, volume=100000.0), history_days=61,
            model_sequence=ModelPriceVolumeSequence(code, dates, (0.01,) * 360, "fixture"),
        ))
    native = TomorrowNativeInput(
        trade_date=close.date(), phase="close_fallback", evaluated_at=close,
        data_version="close-input", config_version="test-config", preselect_max_age_seconds=30, score_max_age_seconds=30,
        market_features=tuple(features), candidate_features=tuple(features), requested_codes=tuple(f.quote.code for f in features),
    )
    policy = BuildRecommendationPolicy(LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json"))
    capability = TomorrowProbabilityCapability(plan, Predictor(), PredictionTarget(Strategy.TOMORROW, 500))
    scorer = ModelScoringRouter(plan.profile_id, {Strategy.TOMORROW: capability})
    projection = BuildScoredLocal(native, policy, sequence=1, runtime=ScoredProjectionInputs(model_scoring=scorer))
    codes = [f"60000{index}" for index in expected]
    assert [item.code for item in projection.stages.fixed_selection.records] == codes
    records = SQLiteFreezeRecords(tmp_path / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    record = CommittedFreezeRecord(replace(projection.local, is_formal=True), close, "close_fallback")
    records.commit(record)
    history = records.load_history(Strategy.TOMORROW, close.date())
    assert history is not None
    for freeze in (projection.local, history.freeze):
        ranked = sorted(freeze.items, key=lambda item: item.rank)
        assert [item.code for item in ranked] == codes
        assert [item.target_probability for item in ranked] == [values[index - 1] for index in expected]
        assert all(item.downside_probability == 0.05 for item in ranked)
        assert [item.neutral_probability for item in ranked] == [0.95 - values[index - 1] for index in expected]
        assert [item.final_score for item in ranked] == [values[index - 1] * 100 for index in expected]


def test_v1_local_order_keeps_probability_separate_through_formal_freeze(application_feature_factory):
    class Predictor:
        identity = "c" * 64

        def predict_probabilities(self, rows):
            assert len(rows) == 4
            return (
                ReturnProbabilities(0.55, 0.45, 0), ReturnProbabilities(0.1, 0.1, 0.8),
                ReturnProbabilities(0.0, 0.01, 0.99), None,
            )

    close = EVALUATED_AT.replace(hour=15, minute=0)
    features = []
    for index, score in enumerate((93.0, 93.0, 81.0, 100.0)):
        feature = _verified_feature(application_feature_factory(f"60000{index}", close))
        features.append(replace(
            feature, quote=replace(feature.quote, volume=1_000_000.0),
            values={**feature.values, "entry_quality": score},
            model_history_quality=ModelHistoryQuality("history_window_insufficient"),
        ))
    policy = BuildRecommendationPolicy(LoadStrategySettings(PROJECT_ROOT / "config" / "strategy.json"))
    weights = {
        board: {name: float(name == "entry_quality") for name in components}
        for board, components in policy.board_local_strategy_weights[Strategy.TOMORROW].items()
    }
    policy = replace(policy, board_local_strategy_weights={**policy.board_local_strategy_weights, Strategy.TOMORROW: weights})
    capability = TomorrowProbabilityCapability(V1_TOMORROW_PLAN, Predictor(), PredictionTarget(Strategy.TOMORROW, 500))
    scorer = ModelScoringRouter("v1", {Strategy.TOMORROW: capability})
    closing = tuple(reversed(features))
    native = TomorrowNativeInput(
        trade_date=close.date(), phase="close_fallback", evaluated_at=close,
        data_version="close-input", config_version="test-config", preselect_max_age_seconds=30, score_max_age_seconds=30,
        market_features=closing, candidate_features=closing, requested_codes=tuple(item.quote.code for item in closing),
    )
    local = BuildScoredLocal(native, policy, sequence=1, runtime=ScoredProjectionInputs(model_scoring=scorer)).local
    assert dict(local.input_versions)["score_scale"] == WEIGHTED_EVIDENCE_SCORE_SCALE
    formal = CommittedFreezeRecord(replace(local, is_formal=True), close, "close_fallback")
    restored = CommittedRecordFromBytes(CommittedRecordBytes(formal))
    ranked = sorted((item for item in restored.freeze.items if item.selected), key=lambda item: item.rank)
    assert [item.code for item in ranked] == ["600000", "600001", "600002"]
    assert [item.target_probability for item in ranked] == [0.0, 0.8, 0.99]
    assert [item.final_score for item in ranked] == [93.0, 93.0, 81.0]
    assert all(item.final_score == item.local_score and item.model_diagnostics is None for item in ranked)
    with pytest.raises(ValueError, match="valid seat probabilities"):
        replace(local, items=tuple(
            replace(item, tomorrow_probability=None, downside_probability=None, neutral_probability=None)
            for item in ranked
        ))


def test_close_allows_final_quote_compilation_but_rejects_late_company_evidence(application_feature_factory):
    original = application_feature_factory("600001", EVALUATED_AT)
    native = _native_input((original,))
    cutoff = EVALUATED_AT.replace(hour=15, minute=0)
    received = cutoff + timedelta(seconds=5)
    quote = replace(original.quote, source_time=cutoff, received_time=received)
    evidence = Evidence("market", "structured_point_in_time", "closing quote", "fixture", received, received)
    final = replace(original, quote=quote, observed_at=received, evidence=(evidence,))
    native = replace(
        native, phase="close_fallback", evaluated_at=received, market_features=(final,), candidate_features=(final,),
    )
    assert _official_close_evidence(native, (final,)) == f"official-close:{native.input_version}"
    late_filing = replace(evidence, evidence_type="regulatory_filing")
    contaminated = replace(final, evidence=(evidence, late_filing))
    assert _official_close_evidence(native, (contaminated,)) is None
