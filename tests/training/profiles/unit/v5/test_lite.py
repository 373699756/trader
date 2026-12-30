
from dataclasses import asdict, replace
from datetime import date, timedelta
from importlib.util import find_spec

import numpy as np
import pytest

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.configuration import TraFittingParametersFixture
from tests.helpers.training.training_resources import TrainingSampleSettingsFixture
from trader.training.domain.training_dates import BuildTrainingDateSplit
from trader.training.infra.tra.configuration import (
    DecodeTraConfiguration,
    ParseTraParameters,
    TraConfigurationDocument,
)
from trader.training.infra.tra.settings import TraArchitecture
from trader.training.infra.tra.tensors import DecodeTraNetwork


def TraFittingParameters(minimum_industry_training_rows=5000, **changes):
    return TraFittingParametersFixture(
        minimum_industry_training_rows=minimum_industry_training_rows,
        **changes,
    )


def test_recent_split_preserves_evaluation_dates_and_supplier_neutral_default_identity():
    dates = tuple(date(2018, 1, 1) + timedelta(days=index) for index in range(2000))
    old = BuildTrainingDateSplit(
        dates,
        parent_manifest_hash="a" * 64,
        fit_dates=750,
        history_sessions=61,
        history_excludes_signal=True,
    )
    new = BuildTrainingDateSplit(
        dates,
        parent_manifest_hash="a" * 64,
        fit_dates=61,
        history_sessions=61,
        recent_fit=True,
        history_excludes_signal=True,
    )
    assert new.model_fit_dates == old.model_fit_dates[-61:]
    assert len(new.warmup_dates) == 61 and new.warmup_dates[-1] < new.model_fit_dates[0]
    assert new.early_stopping_dates == old.early_stopping_dates
    assert new.calibration_dates == old.calibration_dates
    assert new.confirmation_dates == old.confirmation_dates
    assert new.daily_proxy_holdout_dates == old.daily_proxy_holdout_dates
    assert new.point_in_time_holdout_dates == old.point_in_time_holdout_dates
    assert not old.recent_fit
    assert new.recent_fit
    assert old.content_hash != new.content_hash
    with pytest.raises(ValueError):
        BuildTrainingDateSplit(dates, parent_manifest_hash="a" * 64, fit_dates=61)
    with pytest.raises(ValueError, match="development or confirmation"):
        replace(new, recent_fit=False)
    with pytest.raises(ValueError):
        replace(new, calibration_dates=new.model_fit_dates[:20])


@pytest.mark.parametrize(
    "field,value",
    [
        ("hidden_channels", 6),
        ("hidden_channels", True),
        ("compute_dtype", "float16"),
        ("compute_threads", 5),
        ("compute_threads", True),
        ("epochs", 0),
        ("learning_rate", float("inf")),
        ("experts", 1),
        ("experts", True),
        ("temperature", 0),
        ("transport_weight", 0),
        ("transport_epsilon", float("nan")),
        ("transport_iterations", 0),
        ("transport_iterations", True),
    ],
)
def test_invalid_configuration_is_rejected(field, value):
    fields = asdict(TraFittingParameters(20000))
    fields.pop("minimum_industry_training_rows")
    fields[field] = value
    with pytest.raises(ValueError):
        ParseTraParameters(fields, 20000)


def test_configuration_snapshot_roundtrip_hash_and_missing_fields():
    parameters = TraFittingParameters(20000)
    document = TraConfigurationDocument(250, parameters)
    assert DecodeTraConfiguration(document) == (250, parameters)
    document["fit_dates"] = 750
    with pytest.raises(ValueError, match="hash"):
        DecodeTraConfiguration(document)
    fields = asdict(parameters)
    fields.pop("minimum_industry_training_rows")
    for field in ("compute_dtype", "experts", "temperature", "transport_weight", "transport_epsilon", "transport_iterations"):
        with pytest.raises(ValueError):
            ParseTraParameters({name: value for name, value in fields.items() if name != field}, 20000)
    with pytest.raises(ValueError, match="retraining required"):
        DecodeTraNetwork({"contract": "old", "dropout": 0.1, "weights": []}, 6)


@pytest.mark.parametrize("channels", (4, 8, 16))
@pytest.mark.parametrize("dtype", ("float32", "float64"))
@pytest.mark.parametrize("auxiliary", (5, 6))
@pytest.mark.skipif(find_spec("torch") is None, reason="V5 optional CPU dependency")
def test_parameterized_network_roundtrip_uses_model_precision(channels, dtype, auxiliary):
    import torch

    from trader.training.infra.tra.network import ConfigureTraRuntime, TraNetwork

    ConfigureTraRuntime(training=True)
    architecture = TraArchitecture(channels, dtype, 3)
    torch.manual_seed(31)
    model = TraNetwork(auxiliary, 0.1, architecture)
    features = np.random.default_rng(31).normal(size=(3, auxiliary + 360))
    predicted = model.predict(features)
    other = TraNetwork(auxiliary, 0.1, architecture)
    other.load_tensors(model.tensors())
    np.testing.assert_array_equal(other.predict(features), predicted)
    assert predicted.dtype == np.float64
    assert next(model.parameters()).dtype == (torch.float32 if dtype == "float32" else torch.float64)


@pytest.mark.skipif(find_spec("torch") is None, reason="V5 optional CPU dependency")
def test_runtime_rejects_threads_exceeding_cpu_affinity(monkeypatch):
    from trader.training.infra.tra import network

    monkeypatch.setattr(network.os, "sched_getaffinity", lambda _pid: {0}, raising=False)
    with pytest.raises(ValueError, match="CPU capacity"):
        network.ConfigureTraRuntime(training=True, compute_threads=2)


@pytest.mark.skipif(find_spec("torch") is None, reason="V5 optional CPU dependency")
def test_fitting_parameters_invalidate_models_but_only_fit_window_invalidates_samples(tmp_path):
    from tests.helpers.training.synthetic_history import ROOT, BuildTrainingHistory
    from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
    from trader.recommendation.domain.publication.models import Strategy
    from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
    from trader.training.infra.engine import ProfileTrainingRequest, _sample_cache_for
    from trader.training.infra.training_contract import BuildTrainingContractHash
    from trader.training.infra.training_settings import LoadD25TrainingSettings

    profile = V5_D25_PROFILE
    snapshot = BuildTrainingHistory(tmp_path / "history", sessions=2000).snapshot
    settings = LoadD25TrainingSettings(ROOT, "v5")
    default_sample_settings = TrainingSampleSettingsFixture()

    def identities(options, *, sample_settings=default_sample_settings):
        split = BuildTrainingDateSplit(
            snapshot.calendar.open_dates,
            parent_manifest_hash=snapshot.snapshot_hash,
            fit_dates=options.fit_dates,
            history_sessions=61,
            recent_fit=True,
            history_excludes_signal=True,
        )
        request = ProfileTrainingRequest(
            tmp_path / "history",
            tmp_path / "models",
            profile,
            profile.heads,
            options,
            sample_root=tmp_path / "samples",
            sample_settings=sample_settings,
            industry_snapshot=snapshot.industry_snapshot, d25_target=PredictionTarget(Strategy.D25, 100),
        )
        return (
            _sample_cache_for(snapshot, split, request, sqlite_policy=SQLitePolicyFixture()).identity,
            BuildTrainingContractHash(profile, profile.heads[0], options),
        )

    original = identities(settings)
    assert identities(settings, sample_settings=TrainingSampleSettingsFixture(
        sqlite_cache_bytes=8192, sqlite_mmap_bytes=1048576, matrix_memory_bytes=0,
        sequence_cache_bytes=0, sequence_writer_codes=2, v1_sqlite_cache_bytes=8192,
        v1_batch_rows=7,
    )) == original
    for field, value in (
        ("hidden_channels", 4),
        ("experts", 2),
        ("temperature", 0.5),
        ("transport_weight", 0.5),
        ("transport_epsilon", 0.2),
        ("transport_iterations", 5),
        ("compute_dtype", "float64" if settings.fitting.compute_dtype == "float32" else "float32"),
        ("compute_threads", 2 if settings.fitting.compute_threads == 1 else 1),
        ("epochs", 29),
    ):
        changed = identities(replace(settings, fitting=replace(settings.fitting, **{field: value})))
        assert changed[0] == original[0]
        assert changed[1] != original[1]
    changed = identities(replace(settings, fit_dates=settings.fit_dates + 1))
    assert changed[0] != original[0] and changed[1] != original[1]
