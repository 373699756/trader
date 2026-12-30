"""TRA-LR hard routing, tensor contracts and isolated fitting probes."""

from importlib.util import find_spec

import numpy as np
import pytest

from trader.recommendation.domain.market.v5.features import SEQUENCE_CONTRACT
from trader.training.infra.tra.settings import (
    TRA_NETWORK_CONTRACT,
    TraArchitecture,
    TraComputeDtype,
    TraFittingParameters,
)
from trader.training.infra.tra.tensors import DecodeTraNetwork, DecodeTraTensors, TensorShapes

pytestmark = pytest.mark.skipif(find_spec("torch") is None, reason="V5 requires the optional CPU tensor dependency")


def test_tomorrow_fit_probe_isolates_overlapping_windows_and_restores_torch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    import os
    import sys

    import torch

    from scripts.training.models import v5_training
    from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings

    checkout = v5_training.TOOL_ROOT
    settings = LoadTomorrowFitSettings(checkout, "v5")
    assert isinstance(settings.parameters, TraFittingParameters)
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    if available < settings.parameters.compute_threads:
        pytest.skip("insufficient CPUs for configured Tomorrow V5 training")
    monkeypatch.setattr(sys, "argv", ["v5", "--tomorrow-fit-checkout", str(checkout)])
    threads, rng = torch.get_num_threads(), torch.get_rng_state()
    assert v5_training.Main() == 0
    assert torch.get_num_threads() == threads and torch.equal(torch.get_rng_state(), rng)
    summary = json.loads(capsys.readouterr().out)["summary"]
    assert summary["history_reads"] == 0 and not summary["production_authority"]
    assert summary["epochs"] == settings.parameters.epochs and summary["observed_rows_per_fit"] == 11 * settings.fit_dates
    assert summary["fitting_hash"] == settings.fitting_identity
    for field in ("model_sha256", "scores_sha256"):
        assert len(summary["model_fit"][field]) == len(summary["final_model_refit"][field]) == 64
        assert summary["model_fit"][field] != summary["final_model_refit"][field]


def test_tomorrow_fit_probe_rejects_wrong_checkout_without_loading_its_configuration(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    import sys

    from scripts.training.models import v5_training

    monkeypatch.setattr(sys, "argv", ["v5", "--tomorrow-fit-checkout", str(v5_training.TOOL_ROOT.parent)])
    assert v5_training.Main() == 1
    assert json.loads(capsys.readouterr().out) == {"status": "failed", "summary": {"failure": "ValueError"}}


@pytest.mark.parametrize("auxiliary", (5, 6), ids=("d25", "tomorrow"))
@pytest.mark.parametrize("dtype", ("float32", "float64"))
def test_tra_selects_one_expert_per_stock_without_sampling_or_other_batch_members(
    auxiliary: int, dtype: TraComputeDtype,
) -> None:
    import torch

    from trader.training.infra.tra.network import ConfigureTraRuntime, PreserveTraRuntime, TraNetwork

    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]), torch.no_grad():
        ConfigureTraRuntime(training=False)
        network = TraNetwork(auxiliary, 0.5, TraArchitecture(8, dtype, 3))
        network.router.weight.zero_()
        network.router.weight[:, 8:11].copy_(torch.eye(3))
        network.experts.weight.zero_()
        network.experts.bias.copy_(torch.arange(9))
        features = np.zeros((4, auxiliary + 360))
        features[:3, :3] = np.eye(3)
        rng = torch.get_rng_state()
        expected = np.arange(9).reshape(3, 3)[[0, 1, 2, 0]]
        np.testing.assert_array_equal(network.predict(features), expected)
        np.testing.assert_array_equal(network.predict(features[::-1]), expected[::-1])
        np.testing.assert_array_equal(network.predict(features[2:3]), expected[2:3])
        assert torch.equal(torch.get_rng_state(), rng)
        network.router.weight[0, 8] = torch.finfo(network.compute_dtype).max
        features[0, 0] = 2.0
        with pytest.raises(ValueError, match="prediction_nonfinite"):
            network.predict(features)


@pytest.mark.parametrize("auxiliary", (5, 6), ids=("d25", "tomorrow"))
@pytest.mark.parametrize("dtype", ("float32", "float64"))
def test_tra_strict_codec_roundtrip_and_expert_dimension(auxiliary: int, dtype: TraComputeDtype) -> None:
    import torch

    from trader.training.infra.tra.network import ConfigureTraRuntime, PreserveTraRuntime, TraNetwork

    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
        ConfigureTraRuntime(training=False)
        torch.manual_seed(7)
        architecture = TraArchitecture(8, dtype, 3)
        source = TraNetwork(auxiliary, 0.1, architecture)
        tensors = source.tensors()
        assert tuple((t.name, t.shape) for t in tensors) == TensorShapes(auxiliary, architecture)
        weights = [{"name": t.name, "shape": list(t.shape), "values": list(t.values)} for t in tensors]
        document = {
            "contract": SEQUENCE_CONTRACT,
            "architecture": TRA_NETWORK_CONTRACT,
            "hidden_channels": 8,
            "compute_dtype": dtype,
            "experts": 3,
            "dropout": 0.1,
            "weights": weights,
        }
        dropout, decoded, layout = DecodeTraNetwork(document, auxiliary)
        assert decoded == tensors and layout == architecture
        reloaded = TraNetwork(auxiliary, dropout, layout)
        reloaded.load_tensors(decoded)
        features = np.random.default_rng(11).normal(size=(17, auxiliary + 360))
        np.testing.assert_array_equal(source.predict(features), reloaded.predict(features))
        for invalid in (True, 2, 4):
            with pytest.raises(ValueError):
                DecodeTraNetwork({**document, "experts": invalid}, auxiliary)
        del document["experts"]
        with pytest.raises(ValueError):
            DecodeTraNetwork(document, auxiliary)
        with pytest.raises(ValueError):
            DecodeTraTensors([weights[0], *weights[:-1]], auxiliary, architecture)
        with pytest.raises(ValueError):
            DecodeTraTensors([{**weights[0], "shape": [3, 3]}, *weights[1:]], auxiliary, architecture)
        for invalid_value in (float("nan"), float("inf"), 10**500, True):
            bad = {**weights[0], "values": [invalid_value, *tensors[0].values[1:]]}
            with pytest.raises(ValueError):
                DecodeTraTensors([bad, *weights[1:]], auxiliary, architecture)
