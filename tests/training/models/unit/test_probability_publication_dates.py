"""Exercise publication, interrupted replacement and scoring with unfitted constant models."""

import json
import os
import shutil
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture
from tests.helpers.training.history_training_due import BindDiagnosticRun
from trader.infra.serialization.canonical import ContentHash
from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.recommendation.domain.market.v1.features import LEARNED_RANK_FEATURE_IDS
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.runtime.startup_readiness import ReportLoadedModels
from trader.training.application.learned_rank_training import LearnedRankTrainingOperationError
from trader.training.application.profile_training import ProfileTrainingOperationError
from trader.training.domain.d25_assessment import D25ProbabilityAssessment
from trader.training.domain.probability_calibration import ProbabilityCalibration
from trader.training.domain.production_diagnostic_dates import V2EvaluationWindow
from trader.training.domain.tomorrow_probability import TomorrowDiagnosticAssessment
from trader.training.domain.training_input_identity import BuildTrainingInputHash
from trader.training.domain.v1.learned_rank import LEARNED_RANK_CONTRACT
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.d25.probability_model import (
    D25ProbabilityBinding,
    D25ProbabilityModel,
    D25ProbabilityModelInvalidError,
    LoadD25ScoringProfile,
    PublishD25Probability,
    ReadD25Metadata,
    ReadD25ProbabilityReceipt,
    RecoverD25ProbabilityModel,
)
from trader.training.infra.d25.v1.model import D25LogisticModel
from trader.training.infra.d25.v1.training import _operation_boundary
from trader.training.infra.engine import _training_errors
from trader.training.infra.learned_rank_settings import LoadV1TrainingSettings
from trader.training.infra.model_bundles.profile_publication import ProfilePublicationBusyError, ProfilePublicationLock
from trader.training.infra.tomorrow.dates import TomorrowWindows
from trader.training.infra.tomorrow.probability_model import (
    LoadTomorrowProbabilityModel,
    PublishTomorrowProbabilityModel,
    ReadTomorrowPublicationIdentity,
    RecoverTomorrowProbabilityModel,
    TomorrowProbabilityModel,
    TomorrowTrainingContract,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.tomorrow.training import _training_failure
from trader.training.infra.tomorrow.v1.model import LogisticTomorrowModel

_PROJECT = Path(__file__).resolve().parents[4]
_SHANGHAI = ZoneInfo("Asia/Shanghai")
_CALIBRATION = ProbabilityCalibration(
    "fitted", 1., 0., 1., 40, 20, 0.5, True, ProbabilityCalibration("fitted", 1., 0., 1., 20, 10, 0.5, True),
)
_DAYS = tuple(date(2023, 1, 1) + timedelta(days=i) for i in range(580))


def _tomorrow() -> TomorrowProbabilityModel:
    settings = LoadTomorrowFitSettings(_PROJECT, "v1")
    days = _DAYS[:300]
    return TomorrowProbabilityModel(
        "v1", PredictionTarget(Strategy.TOMORROW, 500), "a" * 64, settings.identity,
        days[25:275], days[280:], _CALIBRATION,
        LogisticTomorrowModel((0.,) * 3, ((0.,) * 3,) * 6, (0.,) * 6, (1.,) * 6), None,
        fit_settings_hash=settings.fitting_identity, early_stopping_dates=(), windows=TomorrowWindows(settings),
        diagnostic=TomorrowDiagnosticAssessment(
            "d" * 64, days[:250], (), days[255:275], days[280:], 40, 20, 0.25, None, None, None, _CALIBRATION, 0.25,
            0.25, 0.25, 1.1,
        ),
        training_calendar=_DAYS[:301], source_cutoff=_DAYS[300],
        trained_at=datetime.combine(_DAYS[300], datetime.min.time(), _SHANGHAI),
    )


def _d25() -> D25ProbabilityModel:
    settings = LoadV1TrainingSettings(_PROJECT)
    warmup = tuple(_DAYS[0] - timedelta(days=i) for i in range(settings.history_sessions, 0, -1))
    snapshot = CurrentIndustrySnapshotFixture(("600001",))
    binding = D25ProbabilityBinding(
        PredictionTarget(Strategy.D25, 100), BuildTrainingInputHash("a" * 64, snapshot.content_hash),
        ContentHash((LEARNED_RANK_CONTRACT, settings)), _DAYS[-1], _DAYS[-6], "a" * 64,
        snapshot.content_hash, "c" * 64, snapshot, training_calendar=warmup + _DAYS, date_settings=settings,
    )
    validation = _DAYS[555:575]
    return D25ProbabilityModel(
        "v1", binding, LEARNED_RANK_FEATURE_IDS, _DAYS[250:500], _DAYS[530:550], _CALIBRATION,
        (("", D25LogisticModel((0.,) * 10, (1.,) * 10, (0.,) * 3, ((0.,) * 3,) * 10)),),
        D25ProbabilityAssessment(validation, validation, 40, 40, 40, 20, 20000, 10000, 0.25, 0.25, 0.19, 0.18, 1.04),
        datetime.combine(_DAYS[-1], datetime.min.time(), _SHANGHAI),
    )


@pytest.mark.parametrize("damage", ("scales", "empty_fit", "embargo", "diagnostic", "time", "overflow", "maturity"))
def test_invalid_tomorrow_backup_with_matching_digest_is_not_moved(tmp_path, damage):
    model = _tomorrow()
    PublishTomorrowProbabilityModel(tmp_path, model)
    directory = tmp_path / "v1/tomorrow"
    metadata = json.loads((directory / "metadata.json").read_bytes())
    weights = json.loads((directory / "model.json").read_bytes())
    if damage == "scales":
        weights["logistic"]["scales"] = [0.] * 6
    elif damage == "empty_fit":
        metadata["fitting_dates"] = []
    elif damage == "embargo":
        metadata["fitting_dates"] = metadata["training_calendar"][30:280]
    elif damage == "diagnostic":
        metadata["diagnostic"]["calibration_dates"] = metadata["training_calendar"][260:280]
    elif damage == "time":
        metadata["trained_at"] = (model.trained_at - timedelta(seconds=1)).isoformat()
    elif damage == "overflow":
        metadata["trained_at"] = "9999-12-31T23:59:59+00:00"
    else:
        metadata["source_cutoff"] = metadata["calibration_dates"][-1]
    del metadata["identity"]
    metadata["identity"] = ContentHash({**metadata, **weights})
    (directory / "model.json").write_text(json.dumps(weights), encoding="utf-8")
    (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError):
        LoadTomorrowProbabilityModel(tmp_path, "v1", model.target, project_root=_PROJECT)
    if damage != "scales":
        contract = TomorrowTrainingContract.from_settings(LoadTomorrowFitSettings(_PROJECT, "v1"))
        with pytest.raises(ValueError):
            ReadTomorrowPublicationIdentity(tmp_path, contract, model.target, cancel_requested=lambda: False)
    backup = tmp_path / (".v1.tomorrow.replaced." + "a" * 32)
    directory.rename(backup)
    before = {path: path.read_bytes() for path in backup.iterdir()}
    with pytest.raises(ValueError, match="tomorrow_logistic_model_invalid" if damage == "scales" else None):
        RecoverTomorrowProbabilityModel(tmp_path, "v1", project_root=_PROJECT)
    assert not directory.exists() and {path: path.read_bytes() for path in backup.iterdir()} == before


def test_training_failures_report_only_known_quality_and_baseline_errors():
    quality = "invalid_probability_model_quality"
    private = quality + ": private input"
    assert _training_failure("a" * 64, ValueError(quality)).failure == quality
    assert _training_failure("a" * 64, ValueError(private)).failure == "ValueError"
    for reason in (quality, "baseline_training_constant_brier_invalid", "d25_probability_evidence_dates_invalid", private):
        with pytest.raises(LearnedRankTrainingOperationError) as v1, _operation_boundary():
            raise ValueError(reason)
        with pytest.raises(ProfileTrainingOperationError) as standard, _training_errors():
            raise ValueError(reason)
        assert str(v1.value) == ("ValueError" if reason == private else reason)
        assert str(standard.value) == ("profile_training_failed" if reason == private else reason)


def test_tomorrow_recovery_requires_sole_backup_and_lock_then_reloads_same_score(tmp_path):
    model = _tomorrow()
    identity = PublishTomorrowProbabilityModel(tmp_path, model)
    directory = tmp_path / "v1/tomorrow"
    backup = tmp_path / (".v1.tomorrow.replaced." + "a" * 32)
    other = tmp_path / (".v1.tomorrow.replaced." + "b" * 32)
    directory.rename(backup)
    assert LoadTomorrowProbabilityModel(tmp_path, "v1", model.target, project_root=_PROJECT) is None
    shutil.copytree(backup, other)
    with pytest.raises(ValueError, match="ambiguous"):
        RecoverTomorrowProbabilityModel(tmp_path, "v1", project_root=_PROJECT)
    other.rename(tmp_path / "separate")
    with ProfilePublicationLock(tmp_path / "v1"), pytest.raises(ProfilePublicationBusyError):
        RecoverTomorrowProbabilityModel(tmp_path, "v1", project_root=_PROJECT)
    assert backup.is_dir() and not directory.exists()
    RecoverTomorrowProbabilityModel(tmp_path, "v1", project_root=_PROJECT)
    loaded = LoadTomorrowProbabilityModel(tmp_path, "v1", model.target, project_root=_PROJECT)
    assert loaded is not None and loaded.identity == identity and not backup.exists()
    assert loaded.predict_probability((0.,) * 6) == pytest.approx(1 / 3)


def test_interrupted_tomorrow_switch_keeps_previous_valid_model(tmp_path, monkeypatch):
    model = _tomorrow()
    identity = PublishTomorrowProbabilityModel(tmp_path, model)
    original = os.replace

    def fail_switch(source, destination):
        if ".tomorrow.publication." in source.name:
            raise OSError("interrupted candidate move")
        original(source, destination)

    with monkeypatch.context() as scope:
        scope.setattr("trader.training.infra.model_bundles.profile_publication.os.replace", fail_switch)
        with pytest.raises(OSError, match="interrupted candidate move"):
            PublishTomorrowProbabilityModel(tmp_path, replace(model, trained_at=model.trained_at + timedelta(days=1)))
    loaded = LoadTomorrowProbabilityModel(tmp_path, "v1", model.target, project_root=_PROJECT)
    assert loaded is not None and loaded.identity == identity
    assert not tuple(tmp_path.glob(".v1.tomorrow.*"))


@pytest.mark.parametrize("profile", ("v2", "v3", "v5"))
def test_d25_checks_early_stopping_and_gap_on_trade_dates_even_when_civil_gap_is_longer(profile):
    calendar = tuple(
        day for offset in range(1500)
        if (day := date(2021, 1, 1) + timedelta(days=offset)).weekday() < 5
    )
    binding = replace(
        _d25().binding, training_calendar=calendar, date_settings=20,
        source_cutoff=calendar[-1], label_cutoff=calendar[-6],
        v2_window=V2EvaluationWindow(5, 18, 5, 18) if profile == "v2" else None,
    )
    binding = BindDiagnosticRun(profile, binding)
    features = StandardD25Profile(profile).heads[0].feature_manifest.names
    if profile == "v2":
        fitting, calibration, validation = calendar[-71:-51], calendar[-46:-28], calendar[-23:-5]
    else:
        fitting = calendar[-100:-80] + (calendar[-75:-55] if profile == "v3" else ())
        calibration, validation = calendar[-50:-30], calendar[-25:-5]
    binding.check_dates(profile, fitting, calibration, validation, features=features)
    shortened = (*fitting[:-1], calendar[calendar.index(fitting[-1]) + 1])
    assert (calibration[0] - shortened[-1]).days > (30 if profile == "v5" else 5)
    with pytest.raises(ValueError, match="dates_invalid"):
        binding.check_dates(profile, shortened, calibration, validation, features=features)
    with pytest.raises(ValueError, match="dates_invalid"):
        binding.check_dates(profile, fitting, calibration, (*validation[:-1], calendar[-5]), features=features)
    with pytest.raises(ValueError, match="training_run_mismatch"):
        replace(binding, date_settings=19).check_dates(profile, fitting[1:], calibration, validation, features=features)


@pytest.mark.parametrize("damage", ("fit", "calibration", "time", "gap", "embargo", "maturity", "brier"))
def test_d25_matching_digests_do_not_certify_inconsistent_training_evidence(tmp_path, capsys, damage):
    model = _d25()
    binding = model.binding
    identity = PublishD25Probability(tmp_path, model)
    assert ReadD25ProbabilityReceipt(tmp_path, "v1", binding) == model.receipt(identity)
    loaded = LoadD25ScoringProfile(tmp_path, "v1", binding.target)
    ReportLoadedModels(loaded, None)
    assert "验证未优于历史平均" in capsys.readouterr().err
    result, = loaded.heads[Strategy.D25].predictor.predict((ModelInput("600001", (0.,) * 10),))
    assert (result.downside_probability, result.neutral_probability, result.target_probability) == pytest.approx(
        (1 / 3, 1 / 3, 1 / 3)
    )
    directory = tmp_path / "v1/d25"
    metadata = json.loads((directory / "metadata.json").read_bytes())
    if damage in {"fit", "calibration"}:
        key = "fitting_dates" if damage == "fit" else "calibration_dates"
        metadata[key] = metadata[key][:1]
    elif damage == "time":
        metadata["trained_at"] = (model.trained_at - timedelta(seconds=1)).isoformat()
    elif damage == "gap":
        metadata["fitting_dates"][-1] = _DAYS[500].isoformat()
    elif damage == "embargo":
        metadata["calibration_dates"][-1] = _DAYS[550].isoformat()
    elif damage == "maturity":
        del metadata["training_calendar"][-2]
    else:
        metadata["assessment"]["baseline_brier"] = 0.99
    del metadata["model_hash"], metadata["metadata_hash"]
    metadata["model_hash"] = ContentHash((metadata, json.loads((directory / "model.json").read_bytes())))
    metadata["metadata_hash"] = ContentHash(metadata)
    (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    assert ReadD25ProbabilityReceipt(tmp_path, "v1", binding) is None
    with pytest.raises(D25ProbabilityModelInvalidError):
        ReadD25Metadata(tmp_path, "v1", cancel_requested=lambda: False)
    with pytest.raises(D25ProbabilityModelInvalidError):
        LoadD25ScoringProfile(tmp_path, "v1", binding.target)
    backup = tmp_path / (".v1.d25.replaced." + "a" * 32)
    directory.rename(backup)
    with pytest.raises(ValueError):
        RecoverD25ProbabilityModel(tmp_path, "v1")
    assert backup.is_dir() and not directory.exists()


def test_invalid_training_evidence_never_replaces_a_usable_model(tmp_path):
    model = _d25()
    identity = PublishD25Probability(tmp_path, model)
    with pytest.raises(ValueError, match="dates_invalid"):
        PublishD25Probability(tmp_path, replace(model, fitting_dates=model.fitting_dates[:1]))
    with pytest.raises(ValueError, match="constant_brier_invalid"):
        replace(model.assessment, baseline_brier=0.99)
    assert ReadD25ProbabilityReceipt(tmp_path, "v1", model.binding) == model.receipt(identity)
