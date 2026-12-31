"""Only independent, formal C-group records enter the comparison."""

import json
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.recommendation.publication.freeze_records import SeedHistoricalRecord
from tests.helpers.shared.configuration import RuntimeSettingsFixture, SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import BuildBaselineRecord, WriteBaselineFreeze
from tests.helpers.training.research.baseline_training import BaselineModelIdentity, WriteBaselineTraining
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction
from trader.infra.sqlite_policy import SQLiteIoPolicy
from trader.recommendation.application.ports.freeze_records import FreezeRecordUnavailableError
from trader.recommendation.application.ports.outcomes import OutcomeEvidenceConflictError
from trader.recommendation.domain.market.models import Board
from trader.recommendation.domain.outcomes.models import (
    D25CloseEvidence,
    D25RecommendationOutcome,
    OutcomeTarget,
    TomorrowCloseEvidence,
    TomorrowRecommendationOutcome,
)
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.freeze_identity import (
    CommittedFreezeRecord,
    FreezeDownside,
    FreezeModelDiagnostics,
    FreezeRiskDisclosure,
)
from trader.recommendation.domain.publication.models import RecommendationAction, Strategy
from trader.recommendation.domain.scoring.profile_identity import (
    SCORING_PROFILE_IDS,
    TOMORROW_PROBABILITY_SCORE_SCALE,
    ScoringProfileId,
)
from trader.recommendation.infra.persistence import freeze_records, outcome_evidence_index
from trader.recommendation.infra.persistence.freeze_records import SQLiteFreezeRecords
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.research_baseline import ExecuteResearchBaseline
from trader.training.domain.evaluation.frozen_baseline import BaselineSeat
from trader.training.domain.model_quality import ModelQuality
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.entrypoints.baseline_projection import ProjectResearchBaseline
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader, _fixed_seats
from trader.training.infra.research.baseline_training import ReadBaselineTraining
from trader.training.infra.research.company_replay_freezes import InspectCompanyReplayFreeze

DAY = date(2026, 8, 17)
TOMORROW = PredictionTarget(Strategy.TOMORROW, 500)
D25 = PredictionTarget(Strategy.D25, 100)


def _commit(root: Path, profile: ScoringProfileId, record: CommittedFreezeRecord, *, historical: bool = False) -> None:
    records = SQLiteFreezeRecords(DataPaths(root).recommendation(profile) / "freeze.sqlite3", sqlite_policy=SQLitePolicyFixture())
    records.initialize()
    if historical:
        SeedHistoricalRecord(records, record)
    else:
        records.commit(record)


def test_saved_downside_flags_drive_anonymous_rank_comparison_independently_of_actions(tmp_path: Path) -> None:
    base = BuildBaselineRecord("v1", TOMORROW, DAY, "a" * 64, (0.9, 0.8))
    first, second = base.freeze.items
    items = (
        replace(first, downside=FreezeDownside("observe", ("high_volatility",), 3.0, None, None)),
        replace(second, downside=FreezeDownside("pass", (), 1.0, None, None)),
    )
    record = replace(base, freeze=replace(base.freeze, items=items))
    _commit(tmp_path, "v1", record)
    policy = SQLitePolicyFixture()
    paths = DataPaths(tmp_path)
    records = SQLiteFreezeRecords(paths.recommendation("v1") / "freeze.sqlite3", sqlite_policy=policy)
    outcomes = outcome_evidence_index.SQLiteOutcomeEvidenceIndex(
        paths.research("v1"), records, sqlite_policy=policy, tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
    )
    values = []
    for item, close, label in ((first, 105, TargetOutcome.HIT), (second, 95, TargetOutcome.MISS)):
        target = OutcomeTarget(
            record.version, Strategy.TOMORROW, DAY.isoformat(), item.code, 100.0, None, prediction_target=TOMORROW.identity,
        )
        evidence = TomorrowCloseEvidence(
            item.code, DAY, DAY + timedelta(days=1), "fixture", Decimal(100), Decimal(100), Decimal(close), False,
        )
        values.append(TomorrowRecommendationOutcome(target, evidence, label, record.committed_at + timedelta(days=1)))
    outcomes.save_tomorrow_outcomes(values)
    report = ExecuteResearchBaseline(
        BaselineFreezeReader(tmp_path, sqlite_policy=policy), LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path),
        None, (DAY,), cancel_requested=lambda: False,
    )
    document = json.dumps(ProjectResearchBaseline(report), allow_nan=False)
    assert "600001" not in document and "600002" not in document
    comparison = json.loads(document)["profiles"][0]["downside_comparison"]
    assert comparison["cost_scenarios_bps"] == [20, 50, 100] and comparison["net_excess_after_costs"] is None
    assert not comparison["tradability_verified"] and not comparison["strategy_common"]["days"]
    day, = comparison["daily"]
    assert day["k"] == 1 and day["pass_ranks"] == [2] and day["actions_by_rank"] == ["executable", "observe"]
    assert day["original"]["hits"] == day["first_k"]["hits"] == 1
    kept = day["downside_pass"]
    assert kept["hits"] == 0 and kept["losses_at_least_five_pct"] == 1
    assert kept["selected"] == 1 and kept["executable"]["selected"] == 0
    assert kept["fixed_six_after_cost_mean_return_pct"] == pytest.approx((-5.2 / 6, -5.5 / 6, -1))
    assert comparison["observed"]["downside_pass"] == kept


def test_eight_lanes_read_saved_probabilities_and_mature_outcomes_in_rank_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    records: dict[tuple[ScoringProfileId, PredictionTarget], CommittedFreezeRecord] = {}
    for target in (TOMORROW, D25):
        for profile in SCORING_PROFILE_IDS:
            probabilities = (0.0, 1.0) if profile == "v1" else (0.745678912, 0.745671234)
            records[profile, target] = WriteBaselineFreeze(
                tmp_path, profile, target.strategy, DAY, probabilities=probabilities,
            )

    def read_only_session(
        path: Path, options: SQLiteConnectionOptions, *, sqlite_policy: SQLiteIoPolicy,
    ) -> AbstractContextManager[SQLiteConnection]:
        assert options.read_only and options.journal_mode is None
        return SQLiteSession(path, options, sqlite_policy=sqlite_policy)

    monkeypatch.setattr(freeze_records, "SQLiteSession", read_only_session)
    monkeypatch.setattr(outcome_evidence_index, "SQLiteSession", read_only_session)
    for (profile, target), record in records.items():
        assert reader.dates(profile, target.strategy) == (DAY,)
        observation = reader.read(profile, target.strategy, target, DAY)
        day = observation.day
        assert day is not None and day.complete and observation.reason is None
        assert day.model_identity == BaselineModelIdentity(profile, target.strategy)
        assert day.record_version == record.version and day.payload_hash == record.payload_hash
        assert day.committed_at == record.committed_at and day.quality is None
        assert (day.model_inputs, day.model_outputs) == (3, 2)
        assert tuple(item.probability for item in day.seats) == pytest.approx(
            (0.0, 1.0) if profile == "v1" else (0.745678912, 0.745671234), abs=1e-12,
        )
        assert tuple(item.outcome for item in day.seats) == (TargetOutcome.HIT, TargetOutcome.MISS)
        assert tuple(item.action for item in day.seats) == (RecommendationAction.EXECUTABLE, RecommendationAction.OBSERVE)
        assert all(not seat.veto_origins and not seat.veto_without_origin for seat in day.seats)
        assert tuple(item.actual_return_pct for item in day.seats) == (target.threshold_bps / 100, -5.0)
        assert tuple((item.board, item.code) for item in day.seats) == ((Board.MAIN, "600001"), (Board.MAIN, "600002"))
        expected = ((1.0,) * 4, (-5.0,) * 4) if target.strategy is Strategy.D25 else (None, None)
        assert tuple(item.d25_returns_pct for item in day.seats) == expected


@pytest.mark.parametrize(("hits", "gap"), ((0, "return_evidence_missing"), (1, "realized_returns_incomplete")))
def test_suspended_miss_closes_the_day_but_leaves_return_evidence_incomplete(
    tmp_path: Path, hits: int, gap: str,
) -> None:
    targets = LoadPredictionTargets(RuntimeSettingsFixture().strategy_config_path)
    training = ReadBaselineTraining(WriteBaselineTraining(tmp_path / "training.json", targets), targets)
    policy = SQLitePolicyFixture()
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=policy)
    record = None
    for model in training.models:
        if model.profile == "v1" and model.strategy is Strategy.TOMORROW:
            record = WriteBaselineFreeze(
                tmp_path, "v1", Strategy.TOMORROW, DAY, quality=model.quality, probabilities=(0.75, 0.25)[:hits + 1],
                outcomes=(TargetOutcome.HIT,) * hits + (TargetOutcome.PENDING,),
            )
            continue
        empty = hits == 0 and model.profile == "v1" and model.strategy is Strategy.D25
        WriteBaselineFreeze(
            tmp_path, model.profile, model.strategy, DAY, quality=model.quality, probabilities=() if empty else (0.75,),
        )
    assert record is not None
    pending = ExecuteResearchBaseline(reader, targets, training, (DAY,), cancel_requested=lambda: False)
    assert pending.gaps == ("settlements_pending",) and not pending.common_dates

    paths = DataPaths(tmp_path)
    records = SQLiteFreezeRecords(paths.recommendation("v1") / "freeze.sqlite3", sqlite_policy=policy)
    index = outcome_evidence_index.SQLiteOutcomeEvidenceIndex(
        paths.research("v1"), records, sqlite_policy=policy, tomorrow_database=tmp_path / "research/tomorrow/outcomes.sqlite3",
    )
    code = record.freeze.items[-1].code
    target = OutcomeTarget(
        record.version, Strategy.TOMORROW, DAY.isoformat(), code, 100.0, None, prediction_target=TOMORROW.identity,
    )
    settled = record.committed_at + timedelta(days=1)
    evidence = TomorrowCloseEvidence(code, DAY, settled.date(), "fixture", Decimal(100), Decimal(100), None, True)
    index.save_tomorrow_outcomes((TomorrowRecommendationOutcome(target, evidence, TargetOutcome.MISS, settled),))
    report = ExecuteResearchBaseline(reader, targets, training, (DAY,), cancel_requested=lambda: False)
    assert not report.complete and report.gaps == (gap,) and report.common_dates == (DAY,)
    mature = next(row.common for row in report.profiles if row.profile == "v1" and row.target == TOMORROW)
    assert mature.settled_day_hits == hits and mature.settled_day_seats == hits + 1
    assert mature.pending == 0 and mature.return_count == hits


@pytest.mark.parametrize("profile", ("v2", "v3", "v5"))
def test_exact_tomorrow_seat_probabilities_survive_baseline_replay(tmp_path: Path, profile: ScoringProfileId) -> None:
    higher, lower = 0.3201026729146284, 0.32010267291462835
    assert higher > lower and higher * 100 == lower * 100
    record = BuildBaselineRecord(profile, TOMORROW, DAY, "a" * 64, (higher, lower))
    first, second = record.freeze.items
    assert first.quote is not None and second.quote is not None
    ranked = (
        replace(first, code=second.code, quote=second.quote, tomorrow_probability=higher),
        replace(second, code=first.code, quote=first.quote, tomorrow_probability=lower),
    )
    freeze = replace(record.freeze, items=ranked)
    _commit(tmp_path, profile, replace(record, freeze=freeze))
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    day = reader.read(profile, Strategy.TOMORROW, TOMORROW, DAY).day
    assert day is not None
    assert [(seat.code, seat.probability) for seat in day.seats] == [(second.code, higher), (first.code, lower)]
    missing = replace(ranked[0], tomorrow_probability=None, downside_probability=None, neutral_probability=None)
    assert not _fixed_seats((missing, ranked[1]), profile)
    assert not _fixed_seats((replace(ranked[0], final_score=90.0), ranked[1]), profile)
    with pytest.raises(ValueError, match="probability order"):
        replace(freeze, items=(replace(first, tomorrow_probability=lower), replace(second, tomorrow_probability=higher)))
    with pytest.raises(ValueError, match="matching seat probabilities"):
        replace(freeze, items=(missing, ranked[1]))


def test_score_only_tomorrow_tie_keeps_frozen_rank_and_missing_probabilities(tmp_path: Path) -> None:
    record = BuildBaselineRecord("v2", TOMORROW, DAY, "a" * 64, (0.5, 0.5))
    first, second = record.freeze.items
    items = (
        replace(
            first, code=second.code, quote=second.quote,
            tomorrow_probability=None, downside_probability=None, neutral_probability=None,
        ),
        replace(
            second, code=first.code, quote=first.quote,
            tomorrow_probability=None, downside_probability=None, neutral_probability=None,
        ),
    )
    _commit(tmp_path, "v2", replace(record, freeze=replace(record.freeze, items=items)), historical=True)
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    day = reader.read("v2", TOMORROW.strategy, TOMORROW, DAY).day
    assert day is not None
    assert [(seat.code, seat.probability) for seat in day.seats] == [(second.code, None), (first.code, None)]
    assert not _fixed_seats((replace(items[0], final_score=10.0), items[1]), "v2")
    audit = InspectCompanyReplayFreeze(tmp_path, "v2", TOMORROW, record.committed_at, sqlite_policy=SQLitePolicyFixture())
    assert audit.missing_probabilities == 2 and "frozen_probability_missing" in audit.model_evidence_gaps


@pytest.mark.parametrize("profile", ("v2", "v5"))
@pytest.mark.parametrize("probabilities", ((0.5, 0.5), (0.2, 0.9)))
def test_d25_probability_percentiles_must_match_even_on_a_partial_population(
    tmp_path: Path, profile: ScoringProfileId, probabilities: tuple[float, float],
) -> None:
    record = BuildBaselineRecord(profile, D25, DAY, "b" * 64, probabilities)
    _commit(tmp_path, profile, record)
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert reader.read_freeze(profile, Strategy.D25, D25, DAY) == "freeze_seats_invalid"


def test_d25_keeps_each_period_in_order_and_binds_it_to_the_frozen_seat(tmp_path: Path) -> None:
    record = WriteBaselineFreeze(
        tmp_path, "v3", Strategy.D25, DAY, probabilities=(0.5,) * 5, outcomes=(TargetOutcome.PENDING,) * 5,
    )
    paths = DataPaths(tmp_path)
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(paths.recommendation("v3") / "freeze.sqlite3", sqlite_policy=policy)
    index = outcome_evidence_index.SQLiteOutcomeEvidenceIndex(paths.research("v3"), records, sqlite_policy=policy)
    target = OutcomeTarget(
        record.version, Strategy.D25, DAY.isoformat(), "688005", 100.0, None, prediction_target=D25.identity,
    )
    prices = D25CloseEvidence(
        "688005", DAY,
        (DAY + timedelta(days=2), DAY + timedelta(days=3), DAY + timedelta(days=4), DAY + timedelta(days=7)),
        "fixture", Decimal(100), Decimal(100), (Decimal(92), Decimal(100), Decimal(104), Decimal(108)),
    )
    index.save_d25_outcomes((
        D25RecommendationOutcome(target, prices, TargetOutcome.HIT, record.committed_at + timedelta(days=7)),
    ))
    day = BaselineFreezeReader(tmp_path, sqlite_policy=policy).read("v3", Strategy.D25, D25, DAY).day
    assert day is not None and not day.complete
    reloaded = records.load_history(Strategy.D25, DAY)
    assert reloaded is not None and reloaded.freeze.pipeline is not None
    assert day.stage_snapshots and day.stage_snapshots == reloaded.freeze.pipeline.stage_snapshots
    assert all(seat.d25_returns_pct is None for seat in day.seats[:4])
    assert day.seats[4] == BaselineSeat(
        0.5, TargetOutcome.HIT, 1.0, Board.STAR, "688005", (-8.0, 0.0, 4.0, 8.0), RecommendationAction.OBSERVE,
    )


def test_vetoes_require_applied_details_or_explicit_reason_and_missing_stages_stay_unknown(tmp_path: Path) -> None:
    record = BuildBaselineRecord("v2", D25, DAY, "a" * 64, (0.8, 0.7, 0.6, 0.5))
    first, second, third, fourth = record.freeze.items
    items = (
        replace(
            first, action=RecommendationAction.UNAVAILABLE, reason="risk_veto", risk_codes=("risk_a", "risk_b"),
            risk_details=(
                FreezeRiskDisclosure("risk_a", "local", True),
                FreezeRiskDisclosure("risk_b", "local", True),
                FreezeRiskDisclosure("risk_a", "deepseek", True),
            ),
        ),
        replace(second, action=RecommendationAction.UNAVAILABLE, reason="risk_veto", risk_codes=("risk_a",)),
        replace(third, action=RecommendationAction.UNAVAILABLE, reason="below_score_threshold", risk_codes=("risk_a",)),
        replace(
            fourth, reason="observation_phase", risk_codes=("risk_b",),
            risk_details=(FreezeRiskDisclosure("risk_b", "deepseek", False),),
        ),
    )
    _commit(tmp_path, "v2", replace(record, freeze=replace(record.freeze, items=items, pipeline=None)))
    day = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read("v2", Strategy.D25, D25, DAY).day
    assert day is not None and day.stage_snapshots == ()
    assert day.model_inputs is None and day.model_outputs is None
    assert tuple((seat.action, seat.veto_origins, seat.veto_without_origin) for seat in day.seats) == (
        (RecommendationAction.UNAVAILABLE, ("local", "deepseek"), False),
        (RecommendationAction.UNAVAILABLE, (), True),
        (RecommendationAction.UNAVAILABLE, (), False),
        (RecommendationAction.OBSERVE, (), False),
    )


@pytest.mark.parametrize(("target", "profile"), ((TOMORROW, "v1"), (D25, "v1"), (D25, "v2"), (D25, "v3"), (D25, "v5")))
def test_two_decimal_ranking_cannot_use_extra_digits_to_break_a_tie(
    target: PredictionTarget, profile: ScoringProfileId,
) -> None:
    record = BuildBaselineRecord(profile, target, DAY, "a" * 64, (0.8, 0.7))
    first, second = record.freeze.items
    seats = (
        replace(first, code=second.code, quote=second.quote, final_score=80.004, local_score=80.004),
        replace(second, code=first.code, quote=first.quote, final_score=80.003, local_score=80.003),
    )
    assert not _fixed_seats(seats, profile)


def test_matching_selection_ranks_cannot_conceal_a_gap_in_historical_seats() -> None:
    record = BuildBaselineRecord("v2", D25, DAY, "a" * 64, (0.8, 0.6, 0.2))
    first, second, third = record.freeze.items
    assert not _fixed_seats((first, third), "v2")
    assert not _fixed_seats((second, third), "v2")


def test_read_missing_empty_and_partially_settled_days_are_distinct(tmp_path: Path) -> None:
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert reader.dates("v3", Strategy.D25) == ()
    assert reader.read("v3", Strategy.D25, D25, DAY).reason == "freeze_missing"
    assert not tuple(tmp_path.iterdir())
    WriteBaselineFreeze(tmp_path, "v3", Strategy.D25, DAY, probabilities=())
    empty = reader.read("v3", Strategy.D25, D25, DAY).day
    assert empty is not None and empty.complete and not empty.seats
    assert not (tmp_path / "research").exists()
    next_day = DAY + timedelta(days=1)
    WriteBaselineFreeze(
        tmp_path, "v3", Strategy.D25, next_day, outcomes=(TargetOutcome.PENDING, TargetOutcome.MISS),
    )
    assert reader.dates("v3", Strategy.D25) == (next_day, DAY)
    partial = reader.read("v3", Strategy.D25, D25, next_day).day
    assert partial is not None and not partial.complete
    assert partial.seats == (
        BaselineSeat(0.75, TargetOutcome.PENDING, None, Board.MAIN, "600001", None, RecommendationAction.EXECUTABLE),
        BaselineSeat(0.25, TargetOutcome.MISS, -5.0, Board.MAIN, "600002", (-5.0,) * 4, RecommendationAction.OBSERVE),
    )
    assert reader.read("v3", Strategy.D25, PredictionTarget(Strategy.D25, 200), next_day).reason == "freeze_target_mismatch"


def test_unsettled_seats_keep_frozen_quality_without_creating_evidence(tmp_path: Path) -> None:
    quality = ModelQuality(
        datetime(2026, 8, 14, 18, tzinfo=ZoneInfo("Asia/Shanghai")), date(2026, 8, 14), date(2026, 8, 13),
        ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 200, 40, 0.2, False),
        date(2026, 7, 17), date(2026, 8, 13), 200, 0.14, 0.16, True,
    )
    WriteBaselineFreeze(
        tmp_path, "v1", Strategy.TOMORROW, DAY, probabilities=(0.0,), outcomes=(TargetOutcome.PENDING,), quality=quality,
    )
    day = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture()).read("v1", Strategy.TOMORROW, TOMORROW, DAY).day
    assert day is not None and day.quality == quality and day.quality.hits is None
    assert day.seats == (
        BaselineSeat(0.0, TargetOutcome.PENDING, None, Board.MAIN, "600001", None, RecommendationAction.EXECUTABLE),
    )
    assert not (tmp_path / "research").exists()

    next_day = DAY + timedelta(days=1)
    late = datetime(2026, 8, 18, 15, 1, tzinfo=ZoneInfo("Asia/Shanghai"))
    record = BuildBaselineRecord("v1", TOMORROW, next_day, "c" * 64, (0.4,), replace(quality, trained_at=late))
    use = record.freeze.model_use
    assert use is not None
    freeze = replace(record.freeze, model_use=replace(use, adopted_at=late, quote_as_of=late, generated_at=late))
    _commit(tmp_path, "v1", replace(record, freeze=freeze))
    audit = InspectCompanyReplayFreeze(tmp_path, "v1", TOMORROW, record.committed_at, sqlite_policy=SQLitePolicyFixture())
    assert audit.model_trained_at == audit.model_adopted_at == audit.model_quote_as_of == late
    assert audit.model_source_cutoff == quality.source_cutoff
    assert audit.model_evidence_gaps == (
        "model_generated_after_commit", "future_training_evidence", "model_adopted_after_close", "model_quote_after_close",
    )
    assert audit.failure_reasons == ("research_trace_missing",)

    before = late - timedelta(minutes=3)
    mismatched = replace(
        use, adopted_at=before, quote_as_of=before, quality=replace(quality, trained_at=before + timedelta(minutes=1)),
    )
    other = tmp_path / "out-of-order"
    _commit(other, "v1", replace(record, freeze=replace(freeze, model_use=mismatched)))
    audit = InspectCompanyReplayFreeze(other, "v1", TOMORROW, record.committed_at, sqlite_policy=SQLitePolicyFixture())
    assert audit.model_evidence_gaps == ("model_use_time_mismatch", "model_quote_time_mismatch")


@pytest.mark.parametrize("target", (TOMORROW, D25))
def test_old_v1_decisions_do_not_gain_the_current_seat_rule(tmp_path: Path, target: PredictionTarget) -> None:
    original = BuildBaselineRecord("v1", target, DAY, "a" * 64, (0.8,))
    versions = dict(original.freeze.input_versions)
    item, = original.freeze.items
    item = replace(item, downside_probability=None, neutral_probability=None)
    if target.strategy is Strategy.TOMORROW:
        versions["score_scale"] = TOMORROW_PROBABILITY_SCORE_SCALE
        item = replace(item, tomorrow_probability=None, final_score=80.0)
    else:
        versions["score_model_id"] = "previous_ranker"
        versions["score_model"] = "previous_ranker:" + "b" * 64
        item = replace(
            item, d25_probability=None, model_diagnostics=FreezeModelDiagnostics(50.0, 2.0, 1.0, 1.0, target_probability=0.8),
        )
    old = replace(original.freeze, input_versions=tuple(versions.items()), items=(item,))
    _commit(tmp_path, "v1", replace(original, freeze=old), historical=True)
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    assert reader.read("v1", target.strategy, target, DAY).reason == "freeze_model_mismatch"


def test_nonformal_target_rejected_at_commit_and_historical_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = BuildBaselineRecord("v2", D25, DAY, "a" * 64, (0.5,))
    with pytest.raises(ValueError, match="formal closing snapshot"):
        replace(record, freeze=replace(record.freeze, is_formal=False))
    _commit(tmp_path, "v2", record)
    policy = SQLitePolicyFixture()
    records = SQLiteFreezeRecords(DataPaths(tmp_path).recommendation("v2") / "freeze.sqlite3", sqlite_policy=policy)
    saved = records.load_history(Strategy.D25, DAY)
    assert saved is not None
    nonformal = replace(saved, freeze=replace(saved.freeze, is_formal=False))
    monkeypatch.setattr(SQLiteFreezeRecords, "load_history", lambda *_args: nonformal)
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=policy)
    assert reader.read("v2", Strategy.D25, D25, DAY).reason == "freeze_not_production"


@pytest.mark.parametrize("case", ("board", "wrong_board", "count", "rank", "selection_rank", "wrong_profile"))
def test_rejects_inconsistent_freezes_without_reranking(tmp_path: Path, case: str) -> None:
    count = 7 if case == "count" else 6
    record = BuildBaselineRecord("v2", D25, DAY, "a" * 64, (0.5,) * count)
    items = list(record.freeze.items)
    if case == "board":
        items[-1] = replace(items[-1], board=Board.MAIN)
    elif case == "wrong_board":
        items[-1] = replace(items[-1], board=Board.CHINEXT)
    elif case == "rank":
        items[0] = replace(items[0], final_score=1.0)
    elif case == "selection_rank":
        items[0] = replace(items[0], selection_rank=2)
    profile: ScoringProfileId = "v5" if case == "wrong_profile" else "v2"
    freeze = replace(record.freeze, items=tuple(items))
    _commit(tmp_path, profile, replace(record, freeze=freeze))
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    expected = "freeze_model_mismatch" if case == "wrong_profile" else "freeze_seats_invalid"
    assert reader.read(profile, Strategy.D25, D25, DAY).reason == expected


@pytest.mark.parametrize("corrupt_outcome", (True, False))
def test_corrupt_evidence_cannot_be_relabelled_as_pending(tmp_path: Path, corrupt_outcome: bool) -> None:
    WriteBaselineFreeze(tmp_path, "v2", Strategy.D25, DAY)
    paths = DataPaths(tmp_path)
    error: type[OutcomeEvidenceConflictError] | type[FreezeRecordUnavailableError]
    if corrupt_outcome:
        database = paths.research("v2") / "outcomes.sqlite3"
        statement = "UPDATE recommendation_outcomes SET record_hash=zeroblob(32)"
        error = OutcomeEvidenceConflictError
    else:
        database = paths.recommendation("v2") / "freeze.sqlite3"
        statement = "UPDATE freeze_record SET record_hash=zeroblob(32)"
        error = FreezeRecordUnavailableError
    with SQLiteSession(database, SQLiteConnectionOptions(), sqlite_policy=SQLitePolicyFixture()) as connection:
        with SQLiteTransaction(connection, immediate=True):
            connection.run(statement)
    reader = BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture())
    with pytest.raises(error, match="hash mismatch"):
        reader.read("v2", Strategy.D25, D25, DAY)
