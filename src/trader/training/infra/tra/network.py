"""Optional CPU TRA-LR classifier for explicitly selected V5 work."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

import numpy as np
import torch
from torch import nn
from torch.nn import functional as functional

from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.training.infra.tra.settings import TraArchitecture, TraFittingParameters
from trader.training.infra.tra.tensors import TensorShapes, TraTensor


def _transport_targets(losses: torch.Tensor, epsilon: float, iterations: int) -> torch.Tensor:
    """Balance the fitting batch in log space, with no gradient through the assignment."""
    cost = losses.detach().to(torch.float64)
    if not torch.isfinite(cost).all():
        raise ValueError("multiclass_tra_loss_nonfinite")
    # Compare experts within each sample. A tie carries no preference for an expert.
    cost = cost - cost.amin(dim=1, keepdim=True)
    span = cost.amax(dim=1, keepdim=True)
    log_mass = -cost / span.clamp_min(torch.finfo(cost.dtype).tiny) / epsilon
    for _ in range(iterations):
        log_mass = log_mass - torch.logsumexp(log_mass, dim=0, keepdim=True)
        log_mass = log_mass - torch.logsumexp(log_mass, dim=1, keepdim=True)
    return log_mass.exp().to(losses.dtype)


class TraNetwork(nn.Module):
    """Choose one three-class expert from the current representation, without an error history."""

    def __init__(self, auxiliary_width: int, dropout: float, architecture: TraArchitecture) -> None:
        super().__init__()
        TensorShapes(auxiliary_width, architecture)
        channels = architecture.hidden_channels
        self.lstm = nn.LSTM(len(SEQUENCE_CHANNELS), channels, batch_first=True)
        self.dropout = nn.Dropout(dropout)
        # Contiguous groups of three rows are independent expert weights and biases.
        self.experts = nn.Linear(channels + auxiliary_width, architecture.experts * 3)
        self.router = nn.Linear(channels + auxiliary_width, architecture.experts)
        nn.init.zeros_(self.router.bias)
        self.auxiliary_width = auxiliary_width
        self.architecture = architecture
        self.compute_dtype = torch.float32 if architecture.compute_dtype == "float32" else torch.float64
        self.to(dtype=self.compute_dtype)

    def _heads(self, values: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        if values.ndim != 2 or values.shape[1] != self.auxiliary_width + SEQUENCE_STEPS * len(SEQUENCE_CHANNELS):
            raise ValueError("multiclass_tra_input_shape_invalid")
        auxiliary = values[:, : self.auxiliary_width]
        sequence = values[:, self.auxiliary_width :].reshape(len(values), SEQUENCE_STEPS, len(SEQUENCE_CHANNELS))
        hidden, _ = self.lstm(sequence)
        representation = torch.cat((self.dropout(hidden[:, -1]), auxiliary), dim=1)
        logits = self.experts(representation).reshape(len(values), self.architecture.experts, 3)
        return logits, self.router(representation)

    def forward(self, values: torch.Tensor) -> torch.Tensor:
        logits, router = self._heads(values)
        if not torch.isfinite(router).all() or not torch.isfinite(logits).all():
            raise ValueError("multiclass_tra_prediction_nonfinite")
        # The first maximum wins ties. No sampling, labels or batch statistics enter the decision.
        selected = router.argmax(dim=1)
        return logits[torch.arange(len(values), device=values.device), selected]

    def training_loss(
        self, values: torch.Tensor, targets: torch.Tensor, parameters: TraFittingParameters,
    ) -> torch.Tensor:
        if not self.training or parameters.architecture != self.architecture:
            raise ValueError("multiclass_tra_training_contract_invalid")
        logits, router = self._heads(values)
        choices = functional.gumbel_softmax(router, tau=parameters.temperature, hard=True, dim=1)
        selected = (logits * choices.unsqueeze(-1)).sum(dim=1)
        with torch.no_grad():
            costs = functional.cross_entropy(
                logits.transpose(1, 2), targets[:, None].expand(-1, self.architecture.experts), reduction="none",
            )
            assignment = _transport_targets(costs, parameters.transport_epsilon, parameters.transport_iterations)
        log_probability = functional.log_softmax(router / parameters.temperature, dim=1)
        guidance = -(assignment * log_probability).sum(dim=1).mean()
        return functional.cross_entropy(selected, targets) + parameters.transport_weight * guidance

    def tensors(self) -> tuple[TraTensor, ...]:
        return tuple(
            TraTensor(name, tuple(t.shape), tuple(t.detach().cpu().flatten().tolist()))
            for name, t in sorted(self.state_dict().items())
        )

    def load_tensors(self, tensors: tuple[TraTensor, ...]) -> None:
        if tuple(sorted((t.name, t.shape) for t in tensors)) != TensorShapes(self.auxiliary_width, self.architecture):
            raise ValueError("V5 tensor identity or dimensions are invalid")
        weights = {t.name: torch.tensor(t.values, dtype=self.compute_dtype).reshape(t.shape) for t in tensors}
        if any(not torch.isfinite(weight).all() for weight in weights.values()):
            raise ValueError("V5 tensor values are invalid")
        self.load_state_dict(weights, strict=True)

    def predict(self, features: np.ndarray) -> np.ndarray:
        self.eval()
        with torch.inference_mode():
            predicted = cast(
                torch.Tensor, self(torch.from_numpy(np.ascontiguousarray(features)).to(self.compute_dtype))
            )
            return np.asarray(predicted.numpy(), dtype=np.float64)


@contextmanager
def PreserveTraRuntime() -> Iterator[None]:
    """Restore native policy only after the owning training job has joined its workers."""
    threads = torch.get_num_threads()
    deterministic = torch.are_deterministic_algorithms_enabled()
    warn_only = torch.is_deterministic_algorithms_warn_only_enabled()
    try:
        yield
    finally:
        torch.set_num_threads(threads)
        torch.use_deterministic_algorithms(deterministic, warn_only=warn_only)


def ConfigureTraRuntime(*, training: bool, compute_threads: int = 2) -> None:
    """Apply the caller's granted thread count in the thread that executes the network."""
    available = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    if training and (type(compute_threads) is not int or not 1 <= compute_threads <= min(4, available)):
        raise ValueError("V5 compute_threads exceeds available CPU capacity")
    torch.set_num_threads(compute_threads if training else 1)
    torch.use_deterministic_algorithms(True)


__all__ = [
    "TraNetwork",
    "ConfigureTraRuntime",
    "PreserveTraRuntime",
]
