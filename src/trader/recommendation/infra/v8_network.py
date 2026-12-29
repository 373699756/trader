"""CPU-only M-2-M evaluator for the fixed Johnny-xuan/M2-Alpha checkpoint.

Implements the architecture described in m2alpha/model.py (Apache-2.0).
No training, checkpoint-provided code, model configuration or dynamic imports.
"""

from __future__ import annotations

from io import BytesIO
from typing import cast

import numpy as np
import torch
from numpy.typing import NDArray
from torch import nn

from trader.recommendation.domain.v8_factors import V8_FEATURES, V8_STEPS

_WIDTH = 128


class _Block(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.intra_mha = nn.MultiheadAttention(_WIDTH, 4, batch_first=True)
        self.inter_mha = nn.MultiheadAttention(_WIDTH, 2, batch_first=True)
        self.intra_norm = nn.LayerNorm(_WIDTH)
        self.inter_norm = nn.LayerNorm(_WIDTH)
        self.ffn = nn.Sequential(nn.Linear(_WIDTH, 256), nn.ReLU(), nn.Linear(256, _WIDTH))
        self.ffn_norm = nn.LayerNorm(_WIDTH)

    def forward(self, sequence: torch.Tensor, mask: torch.Tensor) -> torch.Tensor:
        history, _ = self.intra_mha(
            sequence,
            sequence,
            sequence,
            attn_mask=mask,
            need_weights=False,
        )
        peers = self.intra_norm(sequence + history).transpose(0, 1)
        context, _ = self.inter_mha(peers, peers, peers, need_weights=False)
        hidden = self.inter_norm((peers + context).transpose(0, 1))
        return cast(torch.Tensor, self.ffn_norm(hidden + self.ffn(hidden)))


class _Network(nn.Module):
    def __init__(self) -> None:
        super().__init__()
        self.feat_proj = nn.Linear(len(V8_FEATURES), _WIDTH)
        self.posenc = nn.Module()
        self.posenc.register_buffer("pe", torch.empty(1, 64, _WIDTH))
        self.in_norm = nn.LayerNorm(_WIDTH)
        self.blocks = nn.ModuleList(_Block() for _ in range(5))
        self.head = nn.Linear(_WIDTH, 1)

    def forward(self, features: torch.Tensor) -> torch.Tensor:
        steps = torch.arange(V8_STEPS, device="cpu", dtype=torch.float32)
        distance = steps.unsqueeze(1) - steps.unsqueeze(0)
        mask = torch.exp(-distance.square() / 32).masked_fill(distance < 0, -torch.inf)
        position = cast(torch.Tensor, self.posenc.pe)[:, :V8_STEPS]
        hidden = self.in_norm(self.feat_proj(features) + position)
        for layer in self.blocks:
            hidden = layer(hidden, mask)
        predictions = cast(torch.Tensor, self.head(hidden))
        return predictions[:, -1, 0]


def ScoreV8Panel(verified_weights: bytes, features: NDArray[np.float32]) -> tuple[float, ...]:
    """Only the verified byte buffer is accepted, never a path that could be swapped after hashing."""
    checkpoint = torch.load(BytesIO(verified_weights), weights_only=True, map_location="cpu")
    if tuple(checkpoint["feature_cols"]) != V8_FEATURES or checkpoint["tau"] != V8_STEPS:
        raise ValueError("v8_incompatible_weights")
    # Construct without initializing extra weights or modifying the application's random sequence.
    with torch.device("meta"):
        network = _Network()
    network.load_state_dict(checkpoint["model_state"], strict=True, assign=True)
    network.eval()
    with torch.inference_mode():
        values = network.forward(torch.from_numpy(features))
        return tuple(float(value) for value in values.tolist())
