"""Alignment fingerprints describe exactly the verified event model and validation evidence."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from scripts.training.models.model_fingerprints import (
    BuildModelFingerprints,
    LoadModelEvidence,
    ProjectLightGBMModel,
)
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import DiagnosticRunFixture
from tests.helpers.training.scripts.training_model_fingerprints import (
    fitted_models as fitted_models,
)
from tests.helpers.training.scripts.training_model_fingerprints import (
    models_by_profile as models_by_profile,
)
from trader.infra.serialization.canonical import ContentHash
from trader.infra.settings import LoadRuntimeSettings
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModel,
    PublishD25Probability,
)
from trader.training.infra.d25.tree import D25TreeModel


def _tree_model(profile, tree):
    lane = StandardD25Profile(profile)
    days = tuple(date(2026, 1, 1) + timedelta(days=offset) for offset in range(-lane.history_sessions, 100))
    snapshot = CurrentIndustrySnapshotFixture(("600001", "600002"), sectors=(("J66", "银行"), ("I65", "软件")))
    binding = D25ProbabilityBinding(
        PredictionTarget(Strategy.D25, 100), BuildTrainingInputHash("a" * 64, snapshot.content_hash),
        "b" * 64, days[-1], days[-6], "a" * 64, snapshot.content_hash, "c" * 64, snapshot,
        training_calendar=days, date_settings=20,
        v2_window=V2EvaluationWindow(5, 18, 5, 18) if profile == "v2" else None,
    )
    industries = ("",) if profile == "v3" else tuple(sorted(member.reference.industry_id for member in snapshot.members))
    binding, split = DiagnosticRunFixture(lane, binding)
    validation = split.validation_dates
    return D25ProbabilityModel(
        profile, binding, lane.heads[0].feature_manifest.names,
        split.fitting_dates + split.early_stopping_dates, split.calibration_dates,
        ProbabilityCalibration(
            "fitted", 1.0, 0.0, 1.0, 40, 20, 0.5, False,
            ProbabilityCalibration("fitted", 1.0, 0.0, 1.0, 20, 10, 0.5, False),
        ),
        tuple((industry, D25TreeModel(tree)) for industry in industries),
        D25ProbabilityAssessment(validation, validation, 40, 40, 40, 20, 96, 48, 0.2, 0.25, 0.15, 0.18, 0.9),
        datetime(2026, 4, 15, tzinfo=ZoneInfo("Asia/Shanghai")),
    )


@pytest.mark.parametrize("strategy", ("tomorrow", "d25"))
def test_each_strategy_fingerprint_includes_only_its_own_model(strategy):
    events = {("v3", "tomorrow"): (0.3, 0.7), ("v3", "d25"): (0.4, 0.6)}
    original = BuildModelFingerprints(("v3",), events)
    events[("v3", strategy)] = (0.1, 0.9)
    changed = BuildModelFingerprints(("v3",), events)
    assert tuple(item["strategy"] for item in changed) == ("tomorrow", "d25")
    assert [item["strategy"] for item, before in zip(changed, original, strict=True) if item != before] == [strategy]
    del events[("v3", strategy)]
    with pytest.raises(ValueError, match="probability_model_missing"):
        BuildModelFingerprints(("v3",), events)


def test_real_event_model_fingerprint_retains_numeric_changes_and_excludes_run_metadata(tmp_path, fitted_models):
    runtime = LoadRuntimeSettings(Path(__file__).resolve().parents[4] / "config/runtime.json")
    profile = fitted_models.profile
    model = _tree_model(profile, fitted_models.two_threads)

    def fingerprint(candidate):
        model_hash = PublishD25Probability(tmp_path, candidate)
        before = {path: path.read_bytes() for path in tmp_path.rglob("*.json")}
        identities, values = LoadModelEvidence(runtime, tmp_path, (profile,), d25_only=True)
        assert identities == [{
            "profile": profile, "strategy": "d25", "target": model.binding.target.identity,
            "input_hash": model.binding.input_hash, "model_hash": model_hash, "probability_model_hash": model_hash,
            "report_hash": ContentHash(candidate.assessment),
        }]
        result = BuildModelFingerprints((profile,), values, d25_only=True)
        assert {path: path.read_bytes() for path in before} == before
        return result

    def change_tree(tree):
        # For V2 alter only one of the two industries.
        models = (*model.industry_models[:-1], (model.industry_models[-1][0], D25TreeModel(tree)))
        return replace(model, industry_models=models)

    original = fingerprint(model)
    assert fingerprint(replace(
        change_tree(fitted_models.single_thread), trained_at=model.trained_at + timedelta(hours=1),
    )) == original
    assert fingerprint(change_tree(fitted_models.changed_leaf)) != original
    assert fingerprint(change_tree(fitted_models.fewer_trees)) != original
    assert fingerprint(replace(model, calibration=replace(model.calibration, intercept=0.01))) != original
    assert fingerprint(replace(model, assessment=replace(model.assessment, brier=0.21))) != original


def test_semantic_projection_preserves_every_sdk_dump_field_and_all_iterations(fitted_models):
    import lightgbm as lgb

    booster = lgb.Booster(model_str=fitted_models.two_threads)
    projected = ProjectLightGBMModel(fitted_models.two_threads)
    assert projected == booster.dump_model(num_iteration=-1)
    assert len(projected["tree_info"]) == (4 if fitted_models.profile == "v3" else 12)
    assert projected["feature_names"][:3] == ["price", "volume", "industry"]
    assert projected["feature_infos"]["industry"]["values"]
    assert projected["objective"].startswith("lambdarank" if fitted_models.profile == "v3" else "multiclass")


@pytest.mark.parametrize("invalid", (None, 17, "", "not a LightGBM model"))
def test_invalid_lightgbm_is_an_explicit_error_without_raw_text_fallback(invalid):
    with pytest.raises(ValueError, match="training_alignment_lightgbm_model_invalid"):
        ProjectLightGBMModel(invalid)
