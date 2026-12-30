"""Offline CLI contract for independent formal freeze and settlement histories."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.baseline_freezes import WriteBaselineFreeze
from tests.helpers.training.research.baseline_training import BaselineTrainingDocument, WriteBaselineTraining
from trader.entrypoints.cli import Main
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.application.research_baseline import ExecuteResearchBaseline
from trader.training.application.terminal_holdout_execution import ResearchCancelledError
from trader.training.domain.evaluation.frozen_baseline import MeasureFormalObservation
from trader.training.infra.research.baseline_freezes import BaselineFreezeReader
from trader.training.infra.research.baseline_training import ReadBaselineTraining

_CONFIG = Path(__file__).resolve().parents[4] / "config"
_ARGUMENTS = ["--config", str(_CONFIG / "runtime.json"), "research-baseline"]
_DAY = date(2026, 8, 17)
_LATER = date(2026, 8, 18)


@pytest.fixture(scope="module")
def evidence(tmp_path_factory):
    root = tmp_path_factory.mktemp("joint-baseline")
    targets = LoadPredictionTargets(_CONFIG / "strategy.json")
    diagnostics = WriteBaselineTraining(root / "diagnostics.json", targets)
    data = root / "data"
    for model in ReadBaselineTraining(diagnostics, targets).models:
        WriteBaselineFreeze(data, model.profile, model.strategy, _DAY, quality=model.quality)
    WriteBaselineFreeze(
        data, "v1", Strategy.TOMORROW, _LATER,
        outcomes=(TargetOutcome.HIT, TargetOutcome.PENDING),
    )
    WriteBaselineFreeze(data, "v1", Strategy.D25, _LATER, probabilities=())
    WriteBaselineFreeze(data, "v2", Strategy.D25, _LATER, model_identity="0" * 64)
    return [*_ARGUMENTS, "--evidence-dir", str(data), "--training-diagnostics", str(diagnostics)]


def test_joint_report_uses_only_bound_models_and_the_job_wall_clock(evidence, capsys):
    assert Main([*evidence, "--dates", _DAY.isoformat()]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "baseline_completed" and not payload["gaps"]
    assert payload["production_authority"] is payload["terminal_holdout_opened"] is False
    assert payload["return_validation_passed"] is payload["full_population_parity_proven"] is False
    assert payload["group"] == "C"
    assert payload["common_settled_dates"] == payload["dates"] == [_DAY.isoformat()]
    assert payload["training"]["mode"] == "cold"
    assert payload["training"]["elapsed_seconds"] == 12.5
    assert len(payload["profiles"]) == 8
    assert len({row["evidence_hash"] for row in payload["profiles"]}) == 8
    for row in payload["profiles"]:
        assert row["observed"] == row["common_settled"]
        totals = row["observed"]
        assert totals["known_hits"] == 1 and totals["empty_seats"] == 4
        assert totals["fixed_six_hit_rate"] == 1 / 6 and totals["selected_hit_rate"] == 0.5
        assert totals["mean_hits_per_settled_day"] == totals["at_least_one_hit_rate"] == 1
        assert totals["at_least_two_hits_rate"] == totals["longest_miss_streak_on_requested_dates"] == 0
        assert totals["precision_at_3"] == 1 / 3 and totals["precision_at_1"] == 1
        assert totals["turnover"] is None and totals["turnover_pairs"] == 0
        assert totals["boards"][0]["mature_hit_rate"] == 0.5
        assert totals["boards"][1]["mature_hit_rate"] is None
        day, = row["daily"]
        assert day["hits"] == 1 and day["precision_at_6"] == 1 / 6
        assert day["status"] == "settled" and day["selected_hit_rate"] == 0.5
        if row["strategy"] == "tomorrow":
            assert totals["d25_close_returns"] is None
        else:
            periods = totals["d25_close_returns"]
            assert periods["count"] == 2 and periods["worst_close_pct"] == -5
            assert periods["mean_pct_by_session"] == {f"t_plus_{index}": -2 for index in range(2, 6)}
        assert totals["model_filter"]["coverage"] == 2 / 3
        assert totals["realized_returns"]["loss_at_least_5pct_rate"] == 0.5
        assert totals["realized_returns"]["mean_pct"] == (0 if row["strategy"] == "tomorrow" else -2)
        paired = {"rows": 2, "expected_hits": 1.0, "actual_hits": 1, "expected_minus_actual": 0.0}
        assert day["mature_seat_calibration"] == paired
        assert totals["mature_seat_calibration"] == {**paired, "brier": 0.0625, "ece": 0.25}
        attribution = totals["attribution"]
        assert attribution["days_with_verified_stages"] == 1
        assert len(attribution["stages"]) == 11
        model_stage = next(stage for stage in attribution["stages"] if stage["stage"] == "model_filter")
        assert model_stage["pending"] == 1
        assert attribution["model_inputs_unavailable"] == 0
        assert attribution["named_history_failures"] == {}
        assert attribution["unproven"]["missing_industry_models"] == "model_routing_evidence_required"
        assert attribution["seat_actions_and_vetoes"]["risk_veto"]["selected"] == 0
        forward = row["forward_observation"]
        assert forward["first_date"] == forward["last_date"] == _DAY.isoformat()
        assert forward["ready_pipeline_days"] == forward["bound_days"] == forward["settled_days"] == 1
        assert forward["preregistered_observation_proven"] is False
        observed, = forward["daily"]
        assert observed["model_age_seconds_at_commit"] == 69 * 3600
        assert observed["model_filter_coverage"] == 2 / 3 and observed["slowest_stage_ms"] == 10
        assert observed["gaps"] == ["model_filter_coverage_below_95pct"]
        assert observed["hits"] == 1 and observed["priced"] == 2
        adoption = row["adoption"]
        assert adoption["decision"] == "retain_current" and adoption["production_authority"] is False
        assert {
            "model_filter_coverage_below_95pct", "historical_return_validation_unverified",
            "forward_preregistration_and_stop_rules_unverified", "hdd_performance_acceptance_unverified",
        } <= set(adoption["blockers"])
        assert adoption["rollback"]["automatic"] is False
        assert "restore_complete_release_with_matching_copy" in adoption["rollback"]["requirements"]
        training = row["training"]
        validation = training["daily_close_validation"]
        assert validation["brier"] == 0.14 and validation["baseline_brier"] == 0.16
        assert (training["production_model_identity"] == validation["model_identity"]) == (row["strategy"] == "d25")
        if row["profile"] == "v1":
            assert row["score_scale"] == "weighted_evidence_quality_0_100"
            assert row["ranking_source"] == "local_score"
    text = json.dumps(payload)
    assert "600001" not in text and "record:" not in text and "diagnostics.json" not in text


def test_three_profile_receipt_limits_calendar_and_settlement_comparison(tmp_path, capsys):
    targets = LoadPredictionTargets(_CONFIG / "strategy.json")
    diagnostics = tmp_path / "training.json"
    document = BaselineTrainingDocument(targets, ("v3", "v1", "v2"))
    diagnostics.write_text(json.dumps(document), encoding="utf-8")
    root = tmp_path / "data"
    for model in ReadBaselineTraining(diagnostics, targets).models:
        WriteBaselineFreeze(root, model.profile, model.strategy, _DAY, quality=model.quality)
    WriteBaselineFreeze(root, "v5", Strategy.TOMORROW, _LATER)

    arguments = [*_ARGUMENTS, "--evidence-dir", str(root)]
    assert Main([*arguments, "--training-diagnostics", str(diagnostics)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dates"] == report["common_settled_dates"] == [_DAY.isoformat()]
    assert [(row["profile"], row["strategy"]) for row in report["profiles"]] == [
        (profile, strategy) for strategy in ("tomorrow", "d25") for profile in ("v1", "v2", "v3")
    ]
    assert all(row["common_settled"]["fixed_six_hit_rate"] == 1 / 6 for row in report["profiles"])

    assert Main(arguments) == 1
    history = json.loads(capsys.readouterr().out)
    assert len(history["profiles"]) == 8 and history["common_settled_dates"] == []
    assert history["dates"] == [_DAY.isoformat(), _LATER.isoformat()]


def test_six_seat_order_separates_priced_dates_from_common_settlements(tmp_path, capsys):
    probabilities = (0.9, 0.8, 0.7, 0.6, 0.5, 0.4)
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        for profile in SCORING_PROFILE_IDS:
            WriteBaselineFreeze(tmp_path, profile, strategy, _DAY, probabilities=probabilities)
            short = strategy is Strategy.D25 and profile == "v3"
            WriteBaselineFreeze(tmp_path, profile, strategy, _LATER, probabilities=probabilities[:5] if short else probabilities)
    assert Main([*_ARGUMENTS, "--evidence-dir", str(tmp_path), "--dates", _DAY.isoformat(), _LATER.isoformat()]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["common_settled_dates"] == [_DAY.isoformat(), _LATER.isoformat()]
    for row in report["profiles"]:
        orders = row["six_seat_order"]
        tomorrow = row["strategy"] == "tomorrow"
        assert orders["observed"]["days"] == (2 if tomorrow or row["profile"] != "v3" else 1)
        assert orders["strategy_common"]["days"] == (2 if tomorrow else 1)
        common = orders["all_common"]
        assert common["dates"] == [_DAY.isoformat()]
        assert common["mean_return_by_rank_pct"] == [5.0 if tomorrow else 1.0, *([-5.0] * 5)]
        assert (common["earlier_higher"], common["tied"], common["later_higher"]) == (5, 10, 0)


def test_date_union_keeps_missing_days_pending_seats_and_empty_freezes_distinct(evidence, capsys):
    assert Main(evidence) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["dates"] == [_DAY.isoformat(), _LATER.isoformat()]
    assert report["common_settled_dates"] == [_DAY.isoformat()]
    assert report["status"] == "historical_data_insufficient"
    assert {"formal_freezes_incomplete", "settlements_pending"} <= set(report["gaps"])
    rows = {(row["profile"], row["strategy"]): row for row in report["profiles"]}
    tomorrow = rows["v1", "tomorrow"]["observed"]
    forward = rows["v1", "tomorrow"]["forward_observation"]
    assert "observation_dates_not_explicit" in forward["gaps"]
    assert forward["bound_days"] == 2 and forward["settled_days"] == 1
    assert forward["daily"][1]["hits"] is forward["daily"][1]["mean_return_pct"] is None
    assert "settlements_pending" in forward["daily"][1]["gaps"]
    assert tomorrow["fixed_six_hit_rate"] == 1 / 6
    assert tomorrow["fixed_six_hit_rate_lower"] == 2 / 12
    assert tomorrow["fixed_six_hit_rate_upper"] == 3 / 12
    assert tomorrow["pending"] == 1 and tomorrow["mature"] == 3
    partial = rows["v1", "tomorrow"]["daily"][1]
    assert partial["status"] == "pending" and partial["hits"] is partial["precision_at_6"] is None
    assert partial["precision_at_6_lower"] == 1 / 6 and partial["precision_at_6_upper"] == 2 / 6
    assert partial["mature_without_probability"] == 0
    assert partial["mature_seat_calibration"] == {
        "rows": 1, "expected_hits": 0.75, "actual_hits": 1, "expected_minus_actual": -0.25,
    }
    assert tomorrow["mature_seat_calibration"]["rows"] == 3
    assert tomorrow["mature_seat_calibration"]["expected_hits"] == 1.75
    assert tomorrow["mature_seat_calibration"]["actual_hits"] == 2
    assert rows["v1", "tomorrow"]["common_settled"]["mature_seat_calibration"]["rows"] == 2
    d25 = rows["v1", "d25"]["observed"]
    assert d25["empty_seats"] == 10 and d25["fixed_six_hit_rate"] == 1 / 12
    empty = rows["v1", "d25"]["daily"][1]
    assert empty["empty_seats"] == 6 and empty["hits"] == empty["precision_at_6"] == 0
    assert empty["mature_seat_calibration"] == {
        "rows": 0, "expected_hits": None, "actual_hits": None, "expected_minus_actual": None,
    }
    assert empty["selected_hit_rate"] is None and d25["longest_miss_streak_on_requested_dates"] == 1
    assert d25["turnover_pairs"] == 1 and d25["turnover"] == 0
    assert rows["v2", "d25"]["excluded_days_by_reason"] == {"training_model_mismatch": 1}
    assert rows["v2", "d25"]["forward_observation"]["excluded_days_by_reason"] == {"training_model_mismatch": 1}
    missing = rows["v5", "tomorrow"]["observed"]
    gap = rows["v5", "tomorrow"]["daily"][1]
    assert gap["status"] == "missing" and gap["hits"] is gap["selected"] is None
    assert gap["mature_seat_calibration"] is gap["mature_without_probability"] is None
    assert gap["unknown_seats"] == 6 and gap["precision_at_6_upper"] == 1
    assert missing["missing_days"] == 1 and missing["empty_seats"] == 4
    assert missing["fixed_six_hit_rate_upper"] == 7 / 12
    assert all(row["common_settled"]["fixed_six_hit_rate"] == 1 / 6 for row in rows.values())


def test_absent_training_report_cannot_claim_a_complete_baseline(evidence, capsys):
    assert Main([*evidence[:-2], "--dates", _DAY.isoformat()]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["training"] is None and report["gaps"] == ["joint_training_diagnostics_missing"]
    assert all(row["training"] is None and row["observed"]["known_hits"] == 1 for row in report["profiles"])
    assert all(row["forward_observation"]["bound_days"] == 0 for row in report["profiles"])
    assert all("joint_training_diagnostics_missing" in row["adoption"]["blockers"] for row in report["profiles"])


def test_no_data_does_not_create_runtime_or_treat_no_freezes_as_empty_seats(tmp_path, capsys):
    shutil.copytree(_CONFIG, tmp_path / "config")
    assert Main(["--config", str(tmp_path / "config/runtime.json"), "research-baseline"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert "no_evaluation_dates" in report["gaps"]
    assert len(report["profiles"]) == 8
    assert all(row["observed"]["fixed_six_hit_rate"] is None for row in report["profiles"])
    assert {path.name for path in tmp_path.iterdir()} == {"config"}


def test_baseline_output_is_external_immutable_and_contains_no_per_stock_file(evidence, tmp_path, capsys):
    output = tmp_path / "summary.json"
    command = [*evidence, "--output", str(output)]
    assert Main([*command, "--dates", _DAY.isoformat()]) == 0
    original = output.read_bytes()
    assert Main([*command, "--dates", _DAY.isoformat()]) == 0
    assert Main(command) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "artifact_conflict"
    assert output.read_bytes() == original
    assert list(tmp_path.iterdir()) == [output]
    for path in (_CONFIG / "strategy.json", Path(evidence[-3]) / "summary.json", Path(evidence[-1])):
        assert Main([*evidence, "--output", str(path)]) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_baseline_evidence"


def test_baseline_rejects_unordered_or_duplicate_dates_before_observation(evidence, capsys):
    for first in (_DAY, _LATER):
        assert Main([*evidence, "--dates", first.isoformat(), _DAY.isoformat()]) == 2
        assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_baseline_evidence"


def test_freeze_before_training_and_missing_requested_date_are_unknown(evidence, tmp_path, capsys):
    before = date(2026, 8, 14)
    WriteBaselineFreeze(tmp_path, "v1", Strategy.TOMORROW, before)
    assert Main([
        *_ARGUMENTS, "--evidence-dir", str(tmp_path), "--training-diagnostics", evidence[-1],
        "--dates", before.isoformat(), _DAY.isoformat(),
    ]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["common_settled_dates"] == []
    row = report["profiles"][0]
    assert row["excluded_days_by_reason"] == {"future_training_evidence": 1, "freeze_missing": 1}
    assert row["observed"]["unknown_seat_rate"] == 1
    assert row["observed"]["fixed_six_hit_rate"] is None
    assert row["observed"]["empty_seats"] == 0


def test_inconsistent_production_calibration_cannot_be_paired_with_diagnostics(evidence, tmp_path, capsys):
    targets = LoadPredictionTargets(_CONFIG / "strategy.json")
    model = ReadBaselineTraining(Path(evidence[-1]), targets).models[0]
    altered = replace(model.quality.calibration, intercept=0.2)
    WriteBaselineFreeze(tmp_path, model.profile, model.strategy, _DAY, quality=replace(model.quality, calibration=altered))
    assert Main([*_ARGUMENTS, "--evidence-dir", str(tmp_path), "--training-diagnostics", evidence[-1]]) == 1
    row = json.loads(capsys.readouterr().out)["profiles"][0]
    assert row["excluded_days_by_reason"] == {"training_quality_mismatch": 1}


def test_same_training_date_is_not_a_forward_observation_and_runtime_evidence_is_checked(evidence):
    targets = LoadPredictionTargets(_CONFIG / "strategy.json")
    model = ReadBaselineTraining(Path(evidence[-1]), targets).models[0]
    record = BaselineFreezeReader(Path(evidence[-3]), sqlite_policy=SQLitePolicyFixture()).read(
        model.profile, model.strategy, model.target, _DAY,
    ).day
    assert record is not None
    quality = replace(model.quality, trained_at=record.committed_at.replace(hour=9))
    same_day = MeasureFormalObservation(
        (replace(record, quality=quality),), replace(model, quality=quality), (), explicit_dates=True,
    )
    assert same_day.days == () and same_day.excluded == (("freeze_not_after_training_date", 1),)
    missing = MeasureFormalObservation((replace(record, stage_snapshots=()),), model, (), explicit_dates=True)
    assert missing.days[0].inputs is None
    assert {"pipeline_unknown", "model_filter_coverage_unknown"} <= set(missing.gaps)
    with pytest.raises(ValueError, match="baseline_model_stage_counts_mismatch"):
        MeasureFormalObservation((replace(record, model_inputs=4),), model, (), explicit_dates=True)


def test_different_targets_cannot_form_a_comparable_baseline(tmp_path):
    targets = LoadPredictionTargets(_CONFIG / "strategy.json")
    changed = replace(targets.v1, tomorrow=replace(targets.v1.tomorrow, threshold_bps=200))
    report = ExecuteResearchBaseline(
        BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture()),
        replace(targets, v1=changed), None, (_DAY,), cancel_requested=lambda: False,
    )
    assert "profile_targets_differ" in report.gaps


def test_cancellation_does_not_open_evidence(tmp_path):
    with pytest.raises(ResearchCancelledError):
        ExecuteResearchBaseline(
            BaselineFreezeReader(tmp_path, sqlite_policy=SQLitePolicyFixture()),
            LoadPredictionTargets(_CONFIG / "strategy.json"), None, (), cancel_requested=lambda: True,
        )
