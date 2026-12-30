"""Fit three-class TRA experts and their router, retaining independent diagnostic snapshots."""

from __future__ import annotations

import mmap
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from math import ceil
from typing import TYPE_CHECKING

import numpy as np

from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_STEPS
from trader.training.domain.tra_checkpoints import TraCheckpointEpochs
from trader.training.infra.tra.settings import TraFittingParameters
from trader.training.infra.tra.transforms import FitTraFeatureTransforms, TraFeatureRows, TraTrainingRows

if TYPE_CHECKING:
    from trader.training.infra.tra.network import TraNetwork


@dataclass(frozen=True, slots=True)
class FittedMulticlassTra:
    network: TraNetwork
    means: np.ndarray
    scales: np.ndarray
    checkpoints: tuple[tuple[int, FittedMulticlassTra], ...] = ()

    def logits(self, features: TraFeatureRows) -> np.ndarray:
        if len(features) == 0:
            return np.empty((0, 3), dtype=np.float64)
        return np.concatenate(tuple(
            self.network.predict((features[start:start + 256] - self.means) / self.scales)
            for start in range(0, len(features), 256)
        ))


def FitMulticlassTra(
    training: TraTrainingRows,
    parameters: TraFittingParameters,
    threads: int,
    check: Callable[[], None],
    *,
    report: Callable[[int, int, int], None] | None = None,
    consume_features: bool = False,
) -> FittedMulticlassTra:
    """Only opt in to consuming an exclusive, disposable float64 feature matrix."""
    import torch

    from trader.training.infra.tra.network import ConfigureTraRuntime, TraNetwork

    snapshot_epochs = TraCheckpointEpochs(parameters.epochs)[:-1]
    features = training.features
    if consume_features:
        if not isinstance(features, np.ndarray):
            raise ValueError("multiclass_tra_invalid_feature_workspace")
        whole_mapping = isinstance(features.base, mmap.mmap) and features.nbytes == len(features.base)
        if (
            features.dtype != np.float64 or features.ndim != 2 or len(features) != len(training.labels)
            or not features.flags.c_contiguous or not features.flags.writeable
            or not (features.flags.owndata or whole_mapping)
            or np.may_share_memory(features, training.labels)
        ):
            raise ValueError("multiclass_tra_invalid_feature_workspace")
    if len(features.shape) != 2:
        raise ValueError("multiclass_tra_input_shape_invalid")
    if training.labels.shape != (len(features),) or not np.array_equal(np.unique(training.labels), [0, 1, 2]):
        raise ValueError("multiclass_v5_labels_invalid")
    auxiliary_width = features.shape[1] - SEQUENCE_STEPS * len(SEQUENCE_CHANNELS)
    if auxiliary_width not in (5, 6):
        raise ValueError("multiclass_tra_input_shape_invalid")
    ConfigureTraRuntime(training=True, compute_threads=threads)
    means, scales = FitTraFeatureTransforms(training, auxiliary_width, parameters.batch_size, check)
    torch.manual_seed(parameters.seed)
    network = TraNetwork(auxiliary_width, parameters.dropout, parameters.architecture)
    optimizer = torch.optim.AdamW(network.parameters(), lr=parameters.learning_rate, weight_decay=parameters.weight_decay)
    network.train()
    prepared = None
    checkpoints: list[tuple[int, FittedMulticlassTra]] = []
    if consume_features and isinstance(features, np.ndarray):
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
                inputs = torch.from_numpy((features[start:end] - means) / scales).to(network.compute_dtype)
                if prepared is not None:
                    prepared[start:end].copy_(inputs)
            targets = torch.from_numpy(training.labels[start:end].astype(np.int64))
            optimizer.zero_grad(set_to_none=True)
            loss = network.training_loss(inputs, targets, parameters)
            if not torch.isfinite(loss):
                raise ValueError("multiclass_tra_loss_nonfinite")
            loss.backward()
            optimizer.step()
            if report is not None:
                report(epoch, number, batches)
        if epoch in snapshot_epochs:
            # Never reseed, reinitialize or switch the training network to eval mode.
            snapshot = deepcopy(network)
            snapshot.eval()
            checkpoints.append((epoch, FittedMulticlassTra(snapshot, means, scales)))
    network.eval()
    return FittedMulticlassTra(network, means, scales, tuple(checkpoints))
