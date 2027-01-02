"""Recent formal outcomes stay separate from the selected board and live quotes."""

import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from werkzeug.test import TestResponse

from tests.helpers.recommendation.runtime.scheduler import FixedClock
from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import WriteBaselineFreeze
from trader.http_api.route_services import ProfiledWebServices, UnifiedWebServices
from trader.infra.serialization.canonical_codec import CanonicalDigest
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_codec import EncodeHash
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_observation import SQLiteActivity, SQLiteObservation
from trader.recommendation.application.pipeline.freeze_publish.draft_index import UnifiedFreezeDraftIndex
from trader.recommendation.application.pipeline.freeze_publish.event_stream import UnifiedFreezeEventStream
from trader.recommendation.application.pipeline.freeze_publish.history_views import HistoryReadViews
from trader.recommendation.application.pipeline.freeze_publish.read_only_queries import (
    FreezeQuerySources,
    OutcomeTierSummary,
    TargetOutcomeView,
    UnifiedFreezeQueries,
)
from trader.recommendation.application.pipeline.freeze_publish.snapshot_publisher import UnifiedFreezeIndex
from trader.recommendation.application.ports.runtime import TradingCalendarUnavailableError
from trader.recommendation.domain.outcomes.models import (
    OutcomeTarget,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.historical_freeze import HistoricalFreezeRecord
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS, ScoringProfileId
from trader.recommendation.infra.persistence.freeze_record_codec import CommittedRecordBytes
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.persistence.outcome_evidence_index import SQLiteOutcomeEvidenceIndex
from trader.web.app import CreateApp


def _read(client: FlaskClient, url: str) -> TestResponse:
    for _ in range(40):
        response = client.get(url)
        if response.status_code != 503 or response.get_json()["error"]["code"] != "outcome_summary_pending":
            return response
    pytest.fail("background outcome summaries did not finish")


def test_effects_use_only_settled_labels_and_priced_changes_in_the_requested_lane(tmp_path: Path) -> None:
    first, second, latest = date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23)
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    WriteBaselineFreeze(tmp_path, "v2", tomorrow, first)
    pending = (TargetOutcome.PENDING, TargetOutcome.PENDING)
    record = WriteBaselineFreeze(tmp_path, "v2", tomorrow, second, outcomes=pending)
    WriteBaselineFreeze(tmp_path, "v2", tomorrow, latest, target=PredictionTarget(tomorrow, 800), outcomes=pending)
    WriteBaselineFreeze(tmp_path, "v2", d25, first)
    WriteBaselineFreeze(tmp_path, "v3", tomorrow, first, outcomes=(TargetOutcome.MISS, TargetOutcome.MISS))
    clock = FixedClock(record.committed_at + timedelta(days=7))
    paths = DataPaths(tmp_path)
    readers: list[HistoryReadViews] = []

    def lane(profile: ScoringProfileId) -> UnifiedWebServices:
        policy = SQLitePolicyFixture()
        freezes = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=policy)
        outcomes = SQLiteOutcomeEvidenceIndex(
            paths.research(profile), freezes, sqlite_policy=policy,
            tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
        )
        if profile == "v2":
            target = OutcomeTarget(
                record.version, tomorrow, second.isoformat(), "600001", 100, None,
                prediction_target=PredictionTarget(tomorrow, 500).identity,
            )
            evidence = TomorrowCloseEvidence(
                "600001", second, latest, "suspended", Decimal(100), Decimal(100), None, True,
            )
            outcomes.save_tomorrow_outcomes((TomorrowRecommendationOutcome(target, evidence, TargetOutcome.MISS, clock.now()),))
        views = HistoryReadViews(freezes, outcomes, monotonic=clock.monotonic)
        readers.append(views)
        queries = UnifiedFreezeQueries(
            UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), views, clock, FreezeQuerySources(outcome_summaries=views),
        )
        return UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {}, profile_id=profile)

    client = CreateApp(services=ProfiledWebServices({"v2": lane("v2"), "v3": lane("v3")}, "v2")).test_client()
    url = "/api/freezes/tomorrow/outcomes"
    cold = client.get(url)
    assert cold.status_code == 503 and cold.get_json()["error"]["code"] == "outcome_summary_pending"
    assert cold.headers["Cache-Control"] == "no-store"
    not_ready = CreateApp().test_client().get(url)
    assert not_ready.status_code == 503 and not_ready.headers["Cache-Control"] == "no-store"
    activity = SQLiteObservation()
    try:
        for reader in readers:
            assert reader.start()
        with activity.bind():
            assert client.get("/api/freezes/long/outcomes").status_code == 400
            for query in ("?profile=v5", "?profile=v2&profile=v3", "?date=2026-12-21"):
                assert client.get(url + query).status_code == 400
            result = _read(client, url)
            other = _read(client, url + "?profile=v3").get_json()
            multi = _read(client, "/api/freezes/d25/outcomes").get_json()
    finally:
        for reader in readers:
            assert reader.stop().completed
    assert activity.snapshot() == SQLiteActivity()
    assert result.status_code == 200 and result.headers["Cache-Control"] == "no-store"
    body = result.get_json()
    assert body["scoring_profile"] == "v2" and body["strategy"] == "tomorrow"
    assert body["comparison_status"] == "unavailable" and body["return_leaders"] == []
    rows = {(row["target"]["threshold_bps"], row["tier"]): row for row in body["outcome_summaries"]}
    assert len(rows) == 4
    all_seats = rows[500, "selected"]
    assert all_seats["settled_dates"] == all_seats["freeze_dates"] == [second.isoformat(), first.isoformat()]
    assert (all_seats["sample_count"], all_seats["complete_count"], all_seats["pending_count"]) == (4, 3, 1)
    assert all_seats["hit_count"] == 1 and all_seats["hit_rate_pct"] == pytest.approx(100 / 3)
    assert (all_seats["priced_count"], all_seats["unpriced_count"]) == (2, 1)
    assert (all_seats["rise_count"], all_seats["rise_rate_pct"]) == (1, 50)
    assert all_seats["mean_return_pct"] == 0 and all_seats["worst_return_pct"] == -5
    assert all_seats["decline_count"] == all_seats["drop_5_count"] == 1
    assert all_seats["decline_rate_pct"] == all_seats["drop_5_rate_pct"] == 50
    assert all_seats["positive_count"] is None and all_seats["average_net_excess_pct"] is None
    executable = rows[500, "recommend"]
    assert (executable["sample_count"], executable["hit_rate_pct"], executable["mean_return_pct"]) == (2, 50, 5)
    assert executable["drop_5_rate_pct"] == 0
    assert (executable["rise_count"], executable["rise_rate_pct"]) == (1, 100)
    waiting = rows[800, "selected"]
    assert waiting["freeze_dates"] == [latest.isoformat()] and waiting["settled_dates"] == []
    assert waiting["pending_count"] == 2 and waiting["complete_count"] == 0
    assert all(waiting[key] is None for key in (
        "hit_rate_pct", "mean_return_pct", "worst_return_pct", "rise_rate_pct", "drop_5_rate_pct", "decline_rate_pct",
    ))
    assert other["scoring_profile"] == "v3" and len(other["outcome_summaries"]) == 2
    assert other["outcome_summaries"][1]["hit_rate_pct"] == 0
    assert other["outcome_summaries"][1]["rise_rate_pct"] == 0
    assert multi["strategy"] == "d25" and multi["outcome_summaries"][1]["mean_return_pct"] == -2
    assert multi["outcome_summaries"][1]["rise_rate_pct"] == 50


def test_previous_session_selects_one_formal_day_even_when_today_is_frozen(tmp_path: Path) -> None:
    friday = date(2026, 12, 18)
    monday, tuesday, wednesday = (friday + timedelta(days=i) for i in (3, 4, 5))
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    pending = (TargetOutcome.PENDING,) * 2
    thursday = friday - timedelta(days=1)
    WriteBaselineFreeze(tmp_path, "v2", tomorrow, thursday, outcomes=(TargetOutcome.MISS,) * 2)
    WriteBaselineFreeze(tmp_path, "v2", tomorrow, friday)
    record = WriteBaselineFreeze(tmp_path, "v2", tomorrow, monday, target=PredictionTarget(tomorrow, 800), outcomes=pending)
    WriteBaselineFreeze(tmp_path, "v2", d25, friday, outcomes=pending)
    paths = DataPaths(tmp_path)
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(paths.recommendation("v2") / "freeze.sqlite3", sqlite_policy=policy)
    outcomes = SQLiteOutcomeEvidenceIndex(
        paths.research("v2"), records, sqlite_policy=policy, tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
    )
    clock = FixedClock(record.committed_at)
    sessions = (thursday, friday, monday, tuesday, wednesday)

    def calendar() -> tuple[date, ...]:
        if not sessions:
            raise TradingCalendarUnavailableError("unavailable")
        return sessions

    views = HistoryReadViews(records, outcomes, monotonic=clock.monotonic)
    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), views, clock,
        FreezeQuerySources(outcome_summaries=views, open_dates=calendar),
    )
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    url = "/api/freezes/tomorrow/outcomes"
    activity = SQLiteObservation()
    assert views.start()
    try:
        with activity.bind():
            first = _read(client, url).get_json()
            multiple = _read(client, "/api/freezes/d25/outcomes").get_json()
            clock.current += timedelta(days=1)
            second = _read(client, url).get_json()
            clock.current += timedelta(days=1)
            missing = _read(client, url).get_json()
            sessions = ()
            unavailable = _read(client, url).get_json()
    finally:
        assert views.stop().completed
    assert activity.snapshot() == SQLiteActivity()
    assert first["previous_trade_date"] == friday.isoformat()
    selected = first["previous_selected"]
    assert selected["tier"] == "selected" and selected["freeze_dates"] == [friday.isoformat()]
    assert selected["sample_count"] == 2 and selected["complete_count"] == 2
    assert selected["hit_rate_pct"] == selected["rise_rate_pct"] == selected["decline_rate_pct"] == 50
    assert selected["mean_return_pct"] == 0 and selected["worst_return_pct"] == -5
    window = next(row for row in first["outcome_summaries"] if row["tier"] == "selected"
                  and row["prediction_target"] == selected["prediction_target"])
    assert window["sample_count"] == 4 and window["rise_rate_pct"] == 25
    assert "daily" not in window
    assert multiple["previous_selected"]["pending_count"] == 2
    assert multiple["previous_selected"]["rise_rate_pct"] is None
    assert second["previous_trade_date"] == monday.isoformat()
    assert second["previous_selected"]["target"]["threshold_bps"] == 800
    assert second["previous_selected"]["pending_count"] == 2 and second["previous_selected"]["hit_rate_pct"] is None
    assert missing["previous_trade_date"] == tuesday.isoformat() and missing["previous_selected"] is None
    assert unavailable["previous_trade_date"] is None and unavailable["previous_selected"] is None
    for response in (second, missing, unavailable):
        assert response["outcome_summaries"] == first["outcome_summaries"]


def test_return_leaders_separate_strategy_tier_date_and_target(tmp_path: Path) -> None:
    first, yesterday, today = (date(2026, 12, day) for day in (21, 22, 23))
    hit, miss, pending = TargetOutcome.HIT, TargetOutcome.MISS, TargetOutcome.PENDING
    tomorrow, d25 = Strategy.TOMORROW, Strategy.D25
    policy = SQLitePolicyFixture()
    paths = DataPaths(tmp_path)
    lanes = {}
    readers = []
    for profile in SCORING_PROFILE_IDS:
        pair = {
            "v1": ((hit, hit), (miss, pending)),
            "v2": ((hit, miss), (miss, hit)),
            "v3": ((miss, miss), (hit, pending)),
            "v5": ((miss, miss), (miss, miss)),
        }[profile]
        WriteBaselineFreeze(tmp_path, profile, tomorrow, first, outcomes=pair[0])
        record = WriteBaselineFreeze(tmp_path, profile, tomorrow, yesterday, outcomes=pair[1])
        # An extra date with a different V1 target must not contribute to any comparison.
        WriteBaselineFreeze(tmp_path, profile, tomorrow, first - timedelta(days=3),
                            target=PredictionTarget(tomorrow, 800 if profile == "v1" else 500),
                            outcomes=(hit, hit))
        WriteBaselineFreeze(tmp_path, profile, d25, first,
                            outcomes=(hit, miss) if profile in ("v2", "v5") else (miss, miss))
        clock = FixedClock(record.committed_at + timedelta(days=1))
        records = SQLiteFreezeRecords(paths.recommendation(profile) / "freeze.sqlite3", sqlite_policy=policy)
        evidence = SQLiteOutcomeEvidenceIndex(
            paths.research(profile), records, sqlite_policy=policy,
            tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
        )
        views = HistoryReadViews(records, evidence, monotonic=clock.monotonic)
        readers.append(views)
        queries = UnifiedFreezeQueries(
            UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), views, clock,
            FreezeQuerySources(outcome_summaries=views, open_dates=lambda: (first, yesterday, today)),
        )
        lanes[profile] = UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {}, profile_id=profile)
    client = CreateApp(services=ProfiledWebServices(lanes, "v2")).test_client()

    def read(strategy: str, profile: str) -> dict[str, dict[str, object]]:
        for _ in range(40):
            data = _read(client, f"/api/freezes/{strategy}/outcomes?profile={profile}").get_json()
            if data["comparison_status"] == "ready":
                return {item["scope"]: item for item in data["return_leaders"]}
        pytest.fail("comparison did not finish")

    activity = SQLiteObservation()
    try:
        for reader in readers[:-1]:
            assert reader.start()
        with activity.bind():
            cold = _read(client, "/api/freezes/tomorrow/outcomes").get_json()
            assert cold["comparison_status"] == "pending" and cold["return_leaders"] == []
            assert cold["outcome_summaries"]
        assert readers[-1].start()
        with activity.bind():
            next_day = read("tomorrow", "v2")
            assert read("tomorrow", "v5") == next_day
            later = read("d25", "v2")
    finally:
        for reader in readers:
            assert reader.stop().completed
    assert activity.snapshot() == SQLiteActivity()
    assert next_day["selected"]["profiles"] == ["v1"]
    assert next_day["selected"]["mean_return_pct"] == pytest.approx(5 / 3)
    assert next_day["selected"]["freeze_dates"] == [yesterday.isoformat(), first.isoformat()]
    assert next_day["previous"]["profiles"] == ["v3"]
    assert next_day["previous"]["mean_return_pct"] == 5
    assert next_day["recommend"]["profiles"] == ["v1", "v2", "v3"]
    assert next_day["recommend"]["mean_return_pct"] == 0
    assert "previous" not in later
    assert later["selected"]["profiles"] == ["v2", "v5"]
    assert later["selected"]["mean_return_pct"] == -2
    assert later["recommend"]["mean_return_pct"] == 1


def test_flat_is_priced_and_a_gain_below_the_target_is_still_a_rise(tmp_path: Path) -> None:
    day = date(2026, 12, 21)
    record = WriteBaselineFreeze(tmp_path, "v2", Strategy.TOMORROW, day, outcomes=(TargetOutcome.PENDING,) * 2)
    paths = DataPaths(tmp_path)
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(paths.recommendation("v2") / "freeze.sqlite3", sqlite_policy=policy)
    outcomes = SQLiteOutcomeEvidenceIndex(
        paths.research("v2"), records, sqlite_policy=policy, tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
    )
    settled = record.committed_at + timedelta(days=1)
    for code, close in (("600001", 101), ("600002", 100)):
        target = OutcomeTarget(
            record.version, Strategy.TOMORROW, day.isoformat(), code, 100, None,
            prediction_target=PredictionTarget(Strategy.TOMORROW, 500).identity,
        )
        evidence = TomorrowCloseEvidence(code, day, settled.date(), "fixture", Decimal(100), Decimal(100), Decimal(close), False)
        outcomes.save_tomorrow_outcomes((TomorrowRecommendationOutcome(target, evidence, TargetOutcome.MISS, settled),))
    selected = next(row for row in outcomes.summaries(Strategy.TOMORROW) if row.tier == "selected")
    assert (selected.priced_count, selected.rise_count, selected.decline_count, selected.hit_count) == (2, 1, 0, 0)


def test_history_etag_tracks_settled_price_changes_and_outage_does_not_look_like_no_samples(tmp_path: Path) -> None:
    day = date(2026, 12, 21)
    record = WriteBaselineFreeze(tmp_path, "v2", Strategy.TOMORROW, day)
    records = SQLiteFreezeRecords(DataPaths(tmp_path).recommendation("v2") / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())

    class Reader:
        summary = OutcomeTierSummary(
            "selected", 1, 2, 2, None, None, PredictionTarget(Strategy.TOMORROW, 500).identity, 1,
            (day,), (day,), priced_count=2, rise_count=1, decline_count=1, drop_5_count=1,
            mean_return_pct=0, worst_return_pct=-5,
        )
        broken = False

        def summaries(self, strategy: Strategy, *, limit: int = 31) -> tuple[OutcomeTierSummary, ...]:
            if self.broken:
                raise OSError("summary unavailable")
            return self.summary, OutcomeTierSummary("watch", 1, 1, 1, 1, 2)

        def target_outcomes(self, record: HistoricalFreezeRecord) -> tuple[TargetOutcomeView, ...]:
            return ()

    reader = Reader()
    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), records, FixedClock(record.committed_at),
        FreezeQuerySources(outcome_summaries=reader),
    )
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    url = "/api/freezes/tomorrow/outcomes"
    history = f"/api/freezes/tomorrow/history?date={day}"
    original = client.get(history)
    groups = original.get_json()["outcome_summaries"]
    assert len(groups) == 2 and client.get(url).get_json()["outcome_summaries"] == groups[:1]
    reader.summary = replace(reader.summary, mean_return_pct=1)
    changed = client.get(history, headers={"If-None-Match": original.headers["ETag"]})
    assert changed.status_code == 200 and changed.headers["ETag"] != original.headers["ETag"]
    reader.summary = replace(reader.summary, rise_count=0)
    changed_rises = client.get(history, headers={"If-None-Match": changed.headers["ETag"]})
    assert changed_rises.status_code == 200 and changed_rises.headers["ETag"] != changed.headers["ETag"]
    reader.broken = True
    unavailable = client.get(url)
    assert unavailable.status_code == 503 and unavailable.get_json()["error"]["code"] == "outcome_summary_unavailable"
    assert unavailable.headers["Cache-Control"] == "no-store"
    assert client.get(history + "&include_summary=0").get_json()["read_reasons"] == []


@pytest.mark.parametrize("identity", ("unknown_close_target", PredictionTarget(Strategy.TOMORROW, 500).identity))
def test_unsettled_original_target_cannot_corrupt_a_mixed_summary(tmp_path: Path, identity: str) -> None:
    day, valid_day = date(2026, 12, 21), date(2026, 12, 22)
    pending = WriteBaselineFreeze(tmp_path, "v2", Strategy.D25, day, outcomes=(TargetOutcome.PENDING,) * 2)
    valid = WriteBaselineFreeze(tmp_path, "v2", Strategy.D25, valid_day)
    # Preserve consistent historical hashes for a target the current writer would reject.
    raw = json.loads(CommittedRecordBytes(pending))
    for pair in raw["freeze"]["input_versions"]:
        if pair[0] == "prediction_target":
            pair[1] = identity
    raw["freeze_hash"] = CanonicalDigest(raw["freeze"])
    raw["freeze_version"] = pending.freeze.version.split(":target:")[0] + ":" + raw["freeze_hash"][:16]
    raw["payload_hash"] = CanonicalDigest({k: v for k, v in raw.items() if k not in {"version", "payload_hash"}})
    raw["version"] = f"record:d25:{day}:" + raw["payload_hash"][:16]
    payload = json.dumps(raw).encode()
    paths = DataPaths(tmp_path)
    path = paths.recommendation("v2") / "freeze.sqlite3"
    policy = SQLitePolicyFixture()
    with SQLiteSession(path, sqlite_policy=policy) as connection, SQLiteTransaction(connection):
        connection.run(
            "UPDATE freeze_record SET freeze_id=?, freeze_hash=?, record_hash=?, record_bytes=? WHERE freeze_id=?",
            (raw["version"], EncodeHash(raw["payload_hash"]), sha256(payload).digest(), payload, pending.version),
        )
    records = SQLiteFreezeRecords(path, sqlite_policy=policy)
    outcomes = SQLiteOutcomeEvidenceIndex(paths.research("v2"), records, sqlite_policy=policy)
    assert outcomes.summaries(Strategy.D25, limit=1)[1].hit_count == 1
    with pytest.raises(ValueError, match="outcome target is incompatible"):
        outcomes.summaries(Strategy.D25)
    views = HistoryReadViews(records, outcomes)
    queries = UnifiedFreezeQueries(
        UnifiedFreezeIndex(), UnifiedFreezeDraftIndex(), views, FixedClock(valid.committed_at + timedelta(days=7)),
        FreezeQuerySources(outcome_summaries=views),
    )
    client = CreateApp(services=UnifiedWebServices(queries, UnifiedFreezeEventStream(), lambda: {})).test_client()
    assert views.start()
    try:
        response = _read(client, "/api/freezes/d25/outcomes")
        assert response.status_code == 503 and response.headers["Cache-Control"] == "no-store"
        assert response.get_json()["error"]["code"] == "outcome_summary_unavailable"
        for selected in (day, valid_day):
            for _ in range(40):
                page = client.get(f"/api/freezes/d25/history?date={selected}")
                body = page.get_json()
                if page.status_code == 200 and not any(reason.endswith("_pending") for reason in body["read_reasons"]):
                    break
            assert page.status_code == 200 and body["outcome_summaries"] == []
            assert "outcome_summary_unavailable" in body["read_reasons"]
            if selected == day:
                assert body["input_versions"]["prediction_target"] == identity and body["prediction_target"] is None
                assert "settlement_unavailable" in body["read_reasons"]
            else:
                assert body["items"][0]["d25_outcome"] == "hit"
                assert "settlement_unavailable" not in body["read_reasons"]
    finally:
        assert views.stop().completed
