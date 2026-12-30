from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.research.registrations import CandidateRegistrationFixture, RegistrationPayloadFixture
from trader import bootstrap
from trader.entrypoints.cli import Main
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.application.research_commands import SelectionCommand
from trader.training.application.selection_execution import ExecuteSelectionResearch
from trader.training.domain.evaluation.research_registration import ResearchStrategy
from trader.training.entrypoints.selection_projection import ProjectSelectionValidation
from trader.training.infra.research.selection_evidence import SelectionEvidenceReader
from trader.training.infra.research.selection_reports import PublishSelectionReport
from trader.training.infra.research_settings import LoadResearchPlan

PROJECT_ROOT = Path(__file__).resolve().parents[4]
_CONFIG = PROJECT_ROOT / "config"


def _plan(config_dir: Path = _CONFIG):
    return LoadResearchPlan(config_dir, config_dir / "strategy.json")


def _execute(evidence, plan):
    return ExecuteSelectionResearch(evidence, plan, evaluation_at=datetime(2026, 11, 8, tzinfo=ZoneInfo("Asia/Shanghai")))


def _dates(start: str, count: int) -> list[str]:
    return [(date.fromisoformat(start) + timedelta(days=index)).isoformat() for index in range(count)]


def _evidence(
    root: Path, *, days: int = 1, strategy: ResearchStrategy = "tomorrow", profile_id: ScoringProfileId = "v2",
    fit_dates: int = 1000, config_dir: Path = _CONFIG,
) -> dict:
    root.mkdir()
    dates = _dates("2025-06-02", days)
    research_plan = _plan(config_dir)
    spec = {
        "strategy": strategy,
        "profile_id": profile_id,
        "dataset_hash": "a" * 64,
        "dataset_manifest_hash": "b" * 64,
        "candidate_recall_hash": "c" * 64,
        "profile_model_id": f"{profile_id}_{strategy}_model",
        "profile_model_hash": "d" * 64,
        **({
            "pooled_ridge_model_id": "pooled_ridge",
            "pooled_ridge_model_hash": "e" * 64,
            "pooled_lightgbm_model_id": "pooled_lightgbm",
            "pooled_lightgbm_model_hash": "f" * 64,
        } if strategy == "tomorrow" else {}),
        "research_dates": dates,
        "predefined_exit_identity": "first_target_or_t5",
        "partition": "confirmation",
        "configuration_hash": research_plan.configuration_hash,
        "cost_reference_hash": research_plan.cost_reference_hash,
        "bootstrap_master_seed": 20261022,
        "production_action_threshold": 78 if strategy == "tomorrow" else 76,
        "registration": RegistrationPayloadFixture(CandidateRegistrationFixture(
            profile_id=profile_id, strategy=strategy, model_hash="d" * 64, population_hash="b" * 64, fit_dates=fit_dates,
        )),
        "date_split": {
            "training_dates": _dates("2020-01-02", fit_dates),
            "early_stopping_dates": ["2025-02-03"],
            "calibration_dates": ["2025-03-03"],
            "development_confirmation_embargo_dates": _dates("2025-04-01", 5),
            "confirmation_dates": dates,
            "confirmation_holdout_embargo_dates": _dates("2025-07-01", 5),
            "terminal_holdout_dates": _dates("2025-07-07", 200),
        },
    }
    rows = []
    parents = []
    for trade_date in dates:
        for index in range(9):
            code = ("600", "300", "688")[index % 3] + f"{index:03d}"
            parent = {
                "trade_date": trade_date, "code": code, "board": ("main", "chinext", "star")[index % 3],
                "parent_row_hash": str(index + 1) * 64,
            }
            parents.append(parent)
            targets = ("t1",) if strategy == "tomorrow" else ("t2", "t3", "t4", "t5", "predefined_exit")
            production = {
                "eligible": True,
                "target_probability": (90 - index) / 100,
                "ranking_score": 100 - 12.5 * index if strategy == "d25" and profile_id != "v1" else None,
                "event_rank_model_hash": "d" * 64 if strategy == "d25" and profile_id == "v3" else None,
                **({"event_rank_raw": -index} if strategy == "d25" and profile_id == "v3" else {}),
            }
            rows.append(
                {
                    **parent,
                    "industry": "same-industry",
                    "rule_score": 90 - index,
                    "estimated_round_trip_cost": 0.002,
                    "risk_eligible": True,
                    "action_eligible": True,
                    "capacity_sufficient": index != 0,
                    "execution_capacity": 100_000,
                    "severe_loss": False,
                    "mae_atr20": -0.2,
                    "point_in_time_parity": True,
                    "local_hard_veto": False,
                    "profile_production": production,
                    "control_production": production,
                    "target_evidence": [
                        {
                            "target": target,
                            **({
                                "profile_prediction_pre_cost": 0.02,
                                "pooled_ridge_prediction_pre_cost": 0.021,
                                "pooled_lightgbm_prediction_pre_cost": 0.022,
                            } if strategy == "tomorrow" else {}),
                            "actual_pre_cost_excess_return": 0.02 + position / 1000,
                            "exit_untradable": False,
                        }
                        for position, target in enumerate(targets)
                    ],
                }
            )
    encoded = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode()
    (root / "rows.jsonl").write_bytes(encoded)
    plan = {
        "specification": spec,
        "prerequisite": {
            "specification_hash": "0" * 64,
            "qualification_hash": "3" * 64,
            "dataset_status": "historical_point_in_time_parity",
            "candidate_recall_status": "candidate_recall_attributed",
            "dataset_hash": "a" * 64,
            "dataset_manifest_hash": "b" * 64,
            "candidate_recall_hash": "c" * 64,
            "point_in_time_parity": True,
            "terminal_holdout_opened": False,
            "population_rows": parents,
            "failure_reasons": [],
        },
        "rows_sha256": hashlib.sha256(encoded).hexdigest(),
    }
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    specification, _prerequisite = SelectionEvidenceReader(root).load_plan()
    plan["prerequisite"]["specification_hash"] = specification.content_hash
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    return plan


@pytest.mark.parametrize("strategy", ["tomorrow", "d25"])
@pytest.mark.parametrize("profile_id,fit_dates", [("v1", 750), ("v2", 1000), ("v3", 1000)])
def test_registered_profile_strategy_runs_the_real_bootstrap_and_cli_report(tmp_path, monkeypatch, profile_id, fit_dates, strategy):
    config_dir = tmp_path / "project/config"
    shutil.copytree(PROJECT_ROOT / "config", config_dir)
    root = tmp_path / "evidence"
    _evidence(root, strategy=strategy, profile_id=profile_id, fit_dates=fit_dates, config_dir=config_dir)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("offline study must not open HTTP"))
    monkeypatch.setattr(bootstrap, "BuildSystem", lambda *_a, **_kw: pytest.fail("must not build a server"))
    execution = bootstrap.ExecuteResearchEvidence(
        SelectionCommand(root), config_dir=config_dir, strategy_config_path=config_dir / "strategy.json",
        sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
    )
    expected = ProjectSelectionValidation(execution)
    assert execution.report.status == "historical_experiment_completed"
    assert execution.specification.profile_id == execution.report.profile_id == profile_id
    assert execution.specification.strategy == execution.report.strategy == strategy
    assert len(execution.report.results) == (12 if strategy == "tomorrow" else 24)
    assert all(result.metrics.population_rows == 9 for result in execution.report.results)
    assert all(result.metrics.selected_rows > 0 for result in execution.report.results)
    assert all(result.variant.profile_id == profile_id for result in execution.report.results)
    assert len(execution.inference) == (22 if strategy == "tomorrow" else 88)
    assert all("production_control" not in item.variant_id for item in execution.inference)
    contract = expected["selection_contract"]
    if strategy == "tomorrow":
        assert contract["score"] == (
            "risk_adjusted_local_score_round_half_up_2dp" if profile_id == "v1" else "target_probability_unrounded"
        )
        assert contract["candidate_score_scale"] == contract["control_score_scale"] == (
            "weighted_evidence_quality_0_100" if profile_id == "v1" else "tomorrow_close_gain_probability_0_100"
        )
        assert contract["production_preselection"] == "eligible_probability_and_no_local_hard_veto"
    else:
        assert contract["score"] == (
            "model_percentile_round_half_up_2dp" if profile_id != "v1" else "risk_adjusted_local_score_round_half_up_2dp"
        )
        assert contract["candidate_score_scale"] == contract["control_score_scale"] == {
            "v1": "weighted_evidence_quality_0_100",
            "v2": "model_prediction_percentile_0_100",
            "v3": "learned_rank_percentile_0_100",
        }[profile_id]
        assert contract["production_preselection"] == "eligible_probability"
        assert not any(key.startswith("pooled_") for key in expected["parents"])
        unavailable = [item for item in execution.inference if item.statistics.invalid_reason == "d25_return_model_not_applicable"]
        assert len(unavailable) == 48
        assert all(
            item.statistics.sample_count == item.statistics.repetitions == 0
            and item.holm.p_value is None and not item.holm.rejected_null
            for item in unavailable
        )
        assert min(item.holm.threshold for item in execution.inference) == pytest.approx(0.05 / 88)
    registration = execution.specification.registration
    assert registration is not None and contract["prediction_target"] == registration.prediction_target.identity
    assert contract["action_score"] == "risk_adjusted_local_score_round_half_up_2dp"
    assert not contract["action_refill"] and not contract["veto_refill"]
    output = tmp_path / "validation.json"
    assert Main([
        "--config", str(config_dir / "runtime.json"), "research-selection", "--evidence-dir", str(root), "--output", str(output),
    ]) == 0
    assert json.loads(output.read_text()) == expected
    assert not expected["production_authority"] and not expected["terminal_holdout_opened"]


@pytest.mark.parametrize(
    "conflict", [
        "profile", "components", "d25_return_model", "candidate_family", "fit_dates", "dates", "cost", "missing_v1",
        "registration", "qualification", "population", "future_registration", "unregistered_v5",
    ],
)
def test_invalid_preregistered_metadata_is_rejected_before_any_outcome_read(tmp_path, monkeypatch, conflict):
    root = tmp_path / "evidence"
    plan = _evidence(
        root, profile_id="v1" if conflict == "missing_v1" else "v2",
        strategy="d25" if conflict == "d25_return_model" else "tomorrow",
    )
    spec, prerequisite = plan["specification"], plan["prerequisite"]
    if conflict == "profile":
        spec["profile_id"] = "v3"
    elif conflict == "unregistered_v5":
        spec["profile_id"] = spec["registration"]["profile_id"] = "v5"
    elif conflict == "components":
        spec["registration"]["candidate_components"][0]["family"] = "logistic"
    elif conflict == "d25_return_model":
        controls = spec["registration"]["control_components"]
        controls.append({**controls[0], "role": "excess_return", "family": "ridge"})
    elif conflict == "candidate_family":
        spec["registration"]["registered_candidate_ids"] = ["other_candidate"]
    elif conflict == "fit_dates":
        spec["registration"]["parameters"][0]["value"] = 500
    elif conflict == "dates":
        spec["date_split"]["training_dates"].pop()
    elif conflict == "cost":
        spec["cost_reference_hash"] = "8" * 64
    elif conflict == "registration":
        spec["registration"] = None
    elif conflict == "qualification":
        prerequisite["qualification_hash"] = "4" * 64
    elif conflict == "population":
        spec["registration"]["population_hash"] = "8" * 64
    elif conflict == "future_registration":
        spec["registration"]["registered_at"] = "2030-01-01T00:00:00+08:00"
    path = root / "plan.json"
    path.write_text(json.dumps(plan))
    if conflict not in {"profile", "components", "d25_return_model", "candidate_family", "unregistered_v5"}:
        specification, _prerequisite = SelectionEvidenceReader(root).load_plan()
        prerequisite["specification_hash"] = specification.content_hash
        path.write_text(json.dumps(plan))
    reads = []

    def unexpected_read(*_args, **_kwargs):
        reads.append(True)
        pytest.fail("metadata rejection must precede every outcome read")

    monkeypatch.setattr("trader.training.infra.research.selection_evidence.OpenRegularFileLines", unexpected_read)
    (root / "rows.jsonl").unlink()
    if conflict in {"qualification", "population"}:
        execution = _execute(SelectionEvidenceReader(root), _plan())
        assert execution.report.status == "historical_data_insufficient"
        assert execution.report.failure_reasons == ("research_registration_qualification_mismatch",)
        assert execution.report.results == () and execution.inference == ()
    else:
        reason = {
            "profile": "profile/strategy mismatch", "components": "research_profile_components_mismatch",
            "unregistered_v5": "research_candidates_unregistered",
            "d25_return_model": "research_registration_array_invalid",
            "candidate_family": "research_registration_budget_or_time_invalid", "fit_dates": "configured research plan",
            "dates": "configured research plan", "cost": "configured research plan",
            "missing_v1": "research_candidates_unregistered", "registration": "research_candidate_registration_missing",
            "future_registration": "research_registration_not_sealed_before_read",
        }[conflict]
        plan = _plan()
        if conflict == "missing_v1":
            plan = replace(plan, settings=replace(plan.settings, v1_fit_date_candidates=()))
        with pytest.raises(ValueError, match=reason):
            _execute(SelectionEvidenceReader(root), plan)
    assert reads == []


def test_cli_uses_the_prediction_target_beside_the_configured_strategy_file(tmp_path, monkeypatch, capsys):
    config_dir = tmp_path / "project/config"
    shutil.copytree(_CONFIG, config_dir)
    alternate = config_dir / "alternate"
    alternate.mkdir()
    shutil.copyfile(config_dir / "strategy.json", alternate / "strategy.json")
    selection = json.loads((config_dir / "selection.json").read_text())
    selection["prediction_targets"]["v2"]["tomorrow_bps"] = 600
    (alternate / "selection.json").write_text(json.dumps(selection))
    runtime_path = config_dir / "runtime.json"
    runtime = json.loads(runtime_path.read_text())
    runtime["strategy_config"] = "alternate/strategy.json"
    runtime_path.write_text(json.dumps(runtime))
    evidence = tmp_path / "evidence"
    _evidence(evidence, config_dir=config_dir)
    monkeypatch.setattr(
        "trader.training.infra.research.selection_evidence.OpenRegularFileLines",
        lambda *_args, **_kwargs: pytest.fail("a 500bp registration cannot read outcomes with a 600bp target"),
    )

    assert Main(["--config", str(runtime_path), "research-selection", "--evidence-dir", str(evidence)]) == 2
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_selection_evidence"


def test_full_population_cli_is_offline_and_separates_six_slots_selected_mean_and_inference(tmp_path, monkeypatch):
    root = tmp_path / "evidence"
    _evidence(root)
    monkeypatch.setattr(bootstrap, "OpenExternalHttp", lambda: pytest.fail("offline study must not open HTTP"))
    monkeypatch.setattr(bootstrap, "BuildSystem", lambda *_a, **_kw: pytest.fail("must not build a server"))
    output = tmp_path / "validation.json"
    assert (
        Main(
            [
                "--config",
                str(PROJECT_ROOT / "config/runtime.json"),
                "research-selection",
                "--evidence-dir",
                str(root),
                "--output",
                str(output),
            ]
        )
        == 0
    )
    payload = json.loads(output.read_text())
    assert payload["research_identity"] == "eleven_layer_full_population"
    assert len(payload["selection_contract"]["pipeline_stages"]) == 11
    assert payload["selection_contract"]["maximum_per_industry"] is None
    result = payload["results"][0]
    assert result["days"][0]["fixed_count"] == 6
    assert result["days"][0]["selected_count"] == 5
    assert result["mean_six_slot_net_excess_returns"][0] == pytest.approx(0.018 * 5 / 6)
    assert result["mean_selected_net_excess_returns"][0] == pytest.approx(0.018)
    assert payload["inference"][0]["invalid_reason"] == "sample_shorter_than_block"
    assert payload["production_authority"] is False
    assert payload["historical_acceptance"] == "not_granted"


def test_prerequisite_failure_reads_no_outcomes_even_if_the_row_file_is_missing(tmp_path):
    root = tmp_path / "evidence"
    plan = _evidence(root)
    plan["prerequisite"].update(
        {
            "dataset_status": "historical_data_insufficient",
            "candidate_recall_status": "historical_data_insufficient",
            "point_in_time_parity": False,
            "population_rows": [],
            "failure_reasons": ["minute_events_not_qualified"],
        }
    )
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    (root / "rows.jsonl").unlink()
    execution = _execute(SelectionEvidenceReader(root), _plan())
    assert execution.report.status == "historical_data_insufficient"
    assert "minute_events_not_qualified" in execution.report.failure_reasons
    assert execution.inference == ()


@pytest.mark.parametrize(
    "case", [
        "missing_row", "duplicate_row", "wrong_parent", "digest", "profile", "cost_reference", "old_capacity",
        "old_production_fields", "probability_missing_key", "probability_not_numeric", "wrong_strategy_utility",
        "d25_return_filter", "d25_return_prediction", "d25_missing_event_rank", "swapped_security",
    ],
)
def test_input_conflicts_never_produce_new_target_results(tmp_path, case):
    root = tmp_path / "evidence"
    plan = _evidence(
        root, strategy="d25" if case.startswith("d25_") else "tomorrow",
        profile_id="v3" if case == "d25_missing_event_rank" else "v2",
    )
    rows = [json.loads(line) for line in (root / "rows.jsonl").read_text().splitlines()]
    if case == "missing_row":
        rows.pop()
    elif case == "duplicate_row":
        rows.append(rows[0])
    elif case == "wrong_parent":
        rows[0]["parent_row_hash"] = "8" * 64
    elif case == "swapped_security":
        rows[0].update(code="300999", board="chinext")
    elif case == "d25_missing_event_rank":
        rows[0]["control_production"].pop("event_rank_raw")
    elif case == "profile":
        plan["specification"]["profile_id"] = "v3"
    elif case == "cost_reference":
        plan["specification"]["cost_reference_hash"] = "8" * 64
    elif case == "old_capacity":
        plan["specification"]["capacities"] = [120]
    elif case == "old_production_fields":
        rows[0].pop("profile_production")
        rows[0]["profile_ranking_score"] = 90.0
    elif case == "probability_missing_key":
        rows[0]["control_production"].pop("target_probability")
    elif case == "probability_not_numeric":
        rows[0]["profile_production"]["target_probability"] = True
    elif case in {"wrong_strategy_utility", "d25_return_filter"}:
        rows[0]["profile_production"]["predicted_net_excess_return"] = 0.01
    elif case == "d25_return_prediction":
        rows[0]["target_evidence"][0]["profile_prediction_pre_cost"] = 0.03
    encoded = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode()
    (root / "rows.jsonl").write_bytes(encoded)
    plan["rows_sha256"] = "0" * 64 if case == "digest" else hashlib.sha256(encoded).hexdigest()
    (root / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    if case == "old_capacity":
        with pytest.raises(ValueError, match="unknown keys"):
            _execute(SelectionEvidenceReader(root), _plan())
    else:
        if case == "profile":
            (root / "rows.jsonl").unlink()
            with pytest.raises(ValueError, match="profile/strategy mismatch"):
                _execute(SelectionEvidenceReader(root), _plan())
            return
        if case == "cost_reference":
            (root / "rows.jsonl").unlink()
            with pytest.raises(ValueError, match="configured research plan"):
                _execute(SelectionEvidenceReader(root), _plan())
            return
        execution = _execute(SelectionEvidenceReader(root), _plan())
        assert execution.report.status == "historical_data_insufficient"
        assert execution.report.results == ()


def test_report_replay_is_idempotent_and_conflicting_content_does_not_overwrite(tmp_path):
    root = tmp_path / "evidence"
    _evidence(root)
    payload = ProjectSelectionValidation(bootstrap.ExecuteResearchEvidence(
        SelectionCommand(root), config_dir=_CONFIG, strategy_config_path=_CONFIG / "strategy.json",
        sqlite_policy=SQLitePolicyFixture(), cancel_requested=lambda: False,
    ))
    path = tmp_path / "validation.json"
    PublishSelectionReport(path, payload)
    original = path.read_bytes()
    PublishSelectionReport(path, payload)
    with pytest.raises(RuntimeError, match="conflicts"):
        PublishSelectionReport(path, {**payload, "production_authority": True})
    assert path.read_bytes() == original


def test_preregistered_bootstrap_and_complete_holm_family_are_deterministic(tmp_path):
    root = tmp_path / "evidence"
    _evidence(root, days=5)
    first = _execute(SelectionEvidenceReader(root), _plan())
    second = _execute(SelectionEvidenceReader(root), _plan())
    assert first == second
    assert len(first.inference) == 22
    assert all(item.statistics.valid and item.statistics.repetitions == 10_000 for item in first.inference)
    assert {item.cost_bps for item in first.inference} == {20, 50}
    assert {item.holm.family_rank for item in first.inference} == set(range(1, 23))
    assert all(item.statistics.confidence_lower > 0 for item in first.inference)


def test_cli_rejects_input_output_overlap_without_writing_evidence(tmp_path, capsys):
    root = tmp_path / "evidence"
    _evidence(root)
    original = (root / "plan.json").read_bytes()
    result = Main(
        [
            "--config",
            str(PROJECT_ROOT / "config/runtime.json"),
            "research-selection",
            "--evidence-dir",
            str(root),
            "--output",
            str(root / "plan.json"),
        ]
    )
    assert result == 2
    assert (root / "plan.json").read_bytes() == original
    assert json.loads(capsys.readouterr().out)["production_authority"] is False


def test_d25_reports_four_costed_horizons_and_a_distinct_ten_day_bootstrap(tmp_path):
    root = tmp_path / "evidence"
    _evidence(root, strategy="d25")
    report = ProjectSelectionValidation(_execute(SelectionEvidenceReader(root), _plan()))
    assert report["statistics_plan"]["block_days"] == 10
    assert report["selection_contract"]["production_target"] == "mean_t2_t5"
    aggregate = next(result for result in report["results"] if result["target"] == "mean_t2_t5")
    horizons = aggregate["days"][0]["horizon_six_slot_returns"]
    assert len(horizons) == 4
    assert aggregate["mean_six_slot_net_excess_returns"] == pytest.approx(
        [sum(horizon[index] for horizon in horizons) / 4 for index in range(3)]
    )
    assert all(item["valid"] is False for item in report["inference"])
