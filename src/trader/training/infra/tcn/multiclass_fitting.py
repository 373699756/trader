"""Fit a three-class causal TCN, retaining small independent evaluation snapshots."""

from __future__ import annotations

import mmap
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

import numpy as np

from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.training.domain.tcn_checkpoints import TcnCheckpointEpochs
from trader.training.infra.sample_index import TrainingSampleMatrix
from trader.training.infra.tcn.settings import TcnFittingParameters
from trader.training.infra.tcn.transforms import FitTcnFeatureTransforms

if TYPE_CHECKING:
    from trader.training.infra.tcn.network import TcnNetwork


@dataclass(frozen=True, slots=True)
class FittedMulticlassTcn:
    network: TcnNetwork
    means: np.ndarray
    scales: np.ndarray
    checkpoints: tuple[tuple[int, FittedMulticlassTcn], ...] = ()

    def logits(self, features: np.ndarray) -> np.ndarray:
        if len(features) == 0:
            return np.empty((0, 3), dtype=np.float64)
        return np.concatenate(tuple(
            self.network.predict((features[start:start + 256] - self.means) / self.scales)
            for start in range(0, len(features), 256)
        ))


def FitMulticlassTcn(
    training: TrainingSampleMatrix, parameters: TcnFittingParameters, threads: int, check: Callable[[], None],
    *, report: Callable[[int, int, int], None] | None = None, consume_features: bool = False,
) -> FittedMulticlassTcn:
    """Only opt in to consuming an exclusive, disposable float64 feature matrix."""
    import torch
    from torch.nn.functional import cross_entropy

    from trader.training.infra.tcn.network import ConfigureTcnRuntime, TcnNetwork

    snapshot_epochs = TcnCheckpointEpochs(parameters.epochs)[:-1]
    if consume_features:
        features = training.features
        whole_mapping = isinstance(features.base, mmap.mmap) and features.nbytes == len(features.base)
        if (
            features.dtype != np.float64 or features.ndim != 2 or len(features) != len(training.labels)
            or not features.flags.c_contiguous or not features.flags.writeable
            or not (features.flags.owndata or whole_mapping)
            or np.may_share_memory(features, training.labels)
        ):
            raise ValueError("multiclass_tcn_invalid_feature_workspace")
    if not np.array_equal(np.unique(training.labels), [0, 1, 2]):
        raise ValueError("multiclass_v5_labels_invalid")
    ConfigureTcnRuntime(training=True, compute_threads=threads)
    auxiliary_width = training.features.shape[1] - SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)
    means, scales = FitTcnFeatureTransforms(training, auxiliary_width, parameters.batch_size, check)
    torch.manual_seed(parameters.seed)
    network = TcnNetwork(auxiliary_width, parameters.dropout, parameters.architecture)
    optimizer = torch.optim.AdamW(network.parameters(), lr=parameters.learning_rate, weight_decay=parameters.weight_decay)
    network.train()
    prepared = None
    checkpoints: list[tuple[int, FittedMulticlassTcn]] = []
    if consume_features:
        # view(dtype) reuses the same bytes. Each normalized row fits in the
        # original row or half of it, so the prefix never reaches unread rows.
        workspace = torch.from_numpy(features).view(-1).view(network.compute_dtype)
        prepared = workspace[:features.size].view(features.shape)
    batches = ceil(len(training.labels) / parameters.batch_size)
    for epoch in range(1, parameters.epochs + 1):
        if report is not None:
            report(epoch, 0, batches)
        for number, start in enumerate(range(0, len(training.labels), parameters.batch_size), start=1):
            check()
            end = start + parameters.batch_size
            if prepared is not None and epoch > 1:
                inputs = prepared[start:end]
            else:
                inputs = torch.from_numpy((training.features[start:end] - means) / scales).to(network.compute_dtype)
                if prepared is not None:
                    prepared[start:end].copy_(inputs)
            targets = torch.from_numpy(training.labels[start:end].astype(np.int64))
            optimizer.zero_grad(set_to_none=True)
            loss = cross_entropy(network(inputs), targets)
            if not torch.isfinite(loss):
                raise ValueError("multiclass_tcn_loss_nonfinite")
            loss.backward()
            optimizer.step()
            if report is not None:
                report(epoch, number, batches)
        if epoch in snapshot_epochs:
            # Never reseed, reinitialize or switch the training network to eval mode.
            snapshot = deepcopy(network)
            snapshot.eval()
            checkpoints.append((epoch, FittedMulticlassTcn(snapshot, means, scales)))
    network.eval()
    return FittedMulticlassTcn(network, means, scales, tuple(checkpoints))
