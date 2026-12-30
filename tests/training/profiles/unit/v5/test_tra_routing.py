"""Offline checks for the independently routed three-class experts."""

from dataclasses import dataclass, replace
from importlib.util import find_spec

import numpy as np
import pytest

from trader.training.infra.sample_index import TrainingSampleMatrix
from trader.training.infra.tra.multiclass_fitting import FitMulticlassTra
from trader.training.infra.tra.settings import TraComputeDtype, TraFittingParameters

pytestmark = pytest.mark.skipif(find_spec("torch") is None, reason="V5 requires the optional CPU tensor dependency")


def _parameters(dtype: TraComputeDtype) -> TraFittingParameters:
    return TraFittingParameters(
        minimum_industry_training_rows=1,
        learning_rate=0.001,
        weight_decay=0.0001,
        dropout=0.1,
        batch_size=4,
        epochs=7,
        seed=7,
        hidden_channels=4,
        compute_dtype=dtype,
        compute_threads=1,
        experts=3,
        temperature=0.7,
        transport_weight=0.5,
        transport_epsilon=0.1,
        transport_iterations=10,
    )


def test_tra_rejects_seeds_outside_the_tensor_generator_range_before_fitting() -> None:
    parameters = _parameters("float32")
    assert replace(parameters, seed=2**64 - 1).seed == 2**64 - 1
    for seed in (-1, 2**64):
        with pytest.raises(ValueError, match="bounded contract"):
            replace(parameters, seed=seed)


def test_sinkhorn_targets_are_balanced_detached_and_stable_under_ties_and_extreme_losses() -> None:
    import torch

    from trader.training.infra.tra.network import _transport_targets

    losses = torch.tensor([[0, 1e25, 2e25], [2e25, 0, 1e25], [1e25, 2e25, 0]], requires_grad=True)
    assignment = _transport_targets(losses, epsilon=0.01, iterations=10)
    assert not assignment.requires_grad and torch.isfinite(assignment).all()
    torch.testing.assert_close(assignment.sum(dim=0), torch.ones(3))
    torch.testing.assert_close(assignment.sum(dim=1), torch.ones(3))
    torch.testing.assert_close(assignment.argmax(dim=1), torch.arange(3))
    # All rows favoring one expert must still allocate equal transport mass to all experts.
    for costs in (losses[:1], losses[:1].repeat(7, 1), torch.zeros(5, 3)):
        actual = _transport_targets(costs, epsilon=0.01, iterations=10)
        torch.testing.assert_close(actual, torch.full_like(costs, 1 / 3))
    with pytest.raises(ValueError, match="loss_nonfinite"):
        _transport_targets(torch.tensor([[0.0, float("nan"), 2.0]]), epsilon=0.1, iterations=3)


def test_tra_training_loss_uses_hard_choices_and_detached_per_expert_cross_entropy() -> None:
    import torch
    from torch.nn import functional

    from trader.training.infra.tra.network import (
        ConfigureTraRuntime,
        PreserveTraRuntime,
        TraNetwork,
        _transport_targets,
    )

    parameters = _parameters("float64")
    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
        ConfigureTraRuntime(training=True, compute_threads=1)
        torch.manual_seed(9)
        model = TraNetwork(6, parameters.dropout, parameters.architecture)
        values = torch.randn((64, 366), dtype=torch.float64, requires_grad=True)
        targets = torch.arange(len(values)) % 3
        torch.manual_seed(23)
        experts, router = model._heads(values)
        choice = functional.gumbel_softmax(router, tau=parameters.temperature, hard=True, dim=1)
        chosen = experts[torch.arange(len(values)), choice.argmax(dim=1)]
        costs = torch.stack([
            functional.cross_entropy(logits, targets, reduction="none") for logits in experts.unbind(dim=1)
        ], dim=1)
        assignment = _transport_targets(costs, parameters.transport_epsilon, parameters.transport_iterations)
        guidance = functional.cross_entropy(router / parameters.temperature, assignment)
        expected = functional.cross_entropy(chosen, targets) + parameters.transport_weight * guidance
        torch.manual_seed(23)
        actual = model.training_loss(values, targets, parameters)
        torch.testing.assert_close(actual, expected)
        actual.backward()
        assert model.experts.weight.grad is not None
        assert (model.experts.weight.grad.reshape(3, -1).abs().sum(dim=1) > 0).all()
        assert model.router.weight.grad is not None and model.router.weight.grad.abs().sum() > 0
        assert values.grad is not None and torch.isfinite(values.grad).all()
        assert values.grad[:, :6].abs().sum() > 0 and values.grad[:, 6:].abs().sum() > 0
        model.eval()
        with pytest.raises(ValueError, match="training_contract"):
            model.training_loss(values, targets, parameters)


@dataclass(frozen=True)
class _Slices:
    rows: np.ndarray
    limit: int

    @property
    def shape(self) -> tuple[int, ...]:
        return self.rows.shape

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, item: slice) -> np.ndarray:
        assert isinstance(item, slice) and 0 < item.stop - item.start <= self.limit
        return np.array(self.rows[item], copy=True)


@dataclass(frozen=True)
class _Training:
    features: _Slices
    labels: np.ndarray


@pytest.mark.parametrize("dtype", ("float32", "float64"))
def test_tra_bounded_feature_access_matches_dense_fitting_and_keeps_diagnostic_checkpoints(
    dtype: TraComputeDtype,
) -> None:
    import torch

    from trader.training.infra.tra.network import PreserveTraRuntime

    parameters = _parameters(dtype)
    features = np.random.default_rng(18).normal(size=(9, 366))
    labels = np.arange(len(features)) % 3
    source = _Training(_Slices(features, parameters.batch_size), labels)
    with PreserveTraRuntime(), torch.random.fork_rng(devices=[]):
        with pytest.raises(ValueError, match="invalid_feature_workspace"):
            FitMulticlassTra(source, parameters, 1, lambda: None, consume_features=True)
        bounded = FitMulticlassTra(source, parameters, 1, lambda: None)
        dense = FitMulticlassTra(
            TrainingSampleMatrix(features.copy(), labels), parameters, 1, lambda: None, consume_features=True,
        )
        assert bounded.network.tensors() == dense.network.tensors()
        assert not bounded.network.training
        (epoch, checkpoint), = bounded.checkpoints
        assert epoch == 6 and not checkpoint.network.training
        assert checkpoint.network.tensors() != bounded.network.tensors()
        streamed = bounded.logits(replace(source.features, limit=256))
        np.testing.assert_array_equal(streamed, dense.logits(features))
