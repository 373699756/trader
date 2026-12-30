"""CPU-only RankGLU for independent V3 research."""

from __future__ import annotations

from typing import cast

import numpy as np
import torch
from torch import nn
from torch.nn import functional as functional

from trader.training.infra.research.study_algorithms import (
    Check,
    DailyGroups,
    Features,
    HeadPairs,
    Scores,
    StudyAlgorithmUnavailableError,
    StudyMatrix,
)
from trader.training.infra.tcn.network import ConfigureTcnRuntime, PreserveTcnRuntime


class RankGLU(nn.Module):
    """A linear rank score plus a small gated residual on the same cross-section."""

    def __init__(self, width: int) -> None:
        super().__init__()
        self.linear = nn.Linear(width, 1)
        self.residual = nn.Sequential(nn.Linear(width, 32), nn.GLU(dim=1), nn.Linear(16, 1, bias=False))

    def forward(self, features: torch.Tensor) -> torch.Tensor:
        return cast(torch.Tensor, (self.linear(features) + self.residual(features)).flatten())


def RankGLUScores(fitting: StudyMatrix, prediction: Features, check: Check) -> Scores:
    with PreserveTcnRuntime(), torch.random.fork_rng(devices=[]), torch.device("cpu"):
        ConfigureTcnRuntime(training=True, compute_threads=1)
        torch.random.default_generator.manual_seed(0)
        return _rank_glu(fitting, prediction, check)


def _step(loss: torch.Tensor, optimizer: torch.optim.Optimizer) -> None:
    if not torch.isfinite(loss):
        raise StudyAlgorithmUnavailableError("study_network_nonfinite")
    optimizer.zero_grad(set_to_none=True)
    loss.backward()
    optimizer.step()


def _rank_glu(fitting: StudyMatrix, prediction: Features, check: Check) -> Scores:
    groups = DailyGroups(fitting.dates)
    mean = fitting.features.mean(axis=0, dtype=np.float64)
    scale = fitting.features.std(axis=0, dtype=np.float64)
    scale[scale < 1e-9] = 1

    def inputs(rows: Features) -> torch.Tensor:
        return torch.from_numpy(((rows - mean) / scale).astype(np.float32))

    model = RankGLU(fitting.features.shape[1])
    optimizer = torch.optim.AdamW(model.parameters(), lr=0.001, weight_decay=0.0001)
    for _ in range(10):
        start = 0
        updates = 0
        for count in groups:
            check()
            day = slice(start, start + count)
            start += count
            labels = fitting.labels[day]
            if not np.any(labels == 0) or not np.any(labels == 1):
                continue
            scores = model(inputs(fitting.features[day]))
            good, bad = HeadPairs(labels, scores.detach().numpy().astype(np.float64))
            loss = functional.softplus(scores[bad] - scores[good]).mean()
            _step(loss, optimizer)
            updates += 1
        if not updates:
            raise StudyAlgorithmUnavailableError("study_rank_pairs_missing")
    output = np.empty(len(prediction), dtype=np.float64)
    model.eval()
    with torch.inference_mode():
        for start in range(0, len(output), 4096):
            check()
            batch = slice(start, start + 4096)
            output[batch] = model(inputs(prediction[batch])).numpy()
    return output
