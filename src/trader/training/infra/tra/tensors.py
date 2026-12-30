"""Strict portable TRA tensor codec that never imports or executes PyTorch."""

import math
import sys
from dataclasses import dataclass

from trader.recommendation.domain.market.v5.features import SEQUENCE_CHANNELS, SEQUENCE_CONTRACT
from trader.training.infra.tra.settings import TRA_NETWORK_CONTRACT, TraArchitecture


@dataclass(frozen=True)
class TraTensor:
    name: str
    shape: tuple[int, ...]
    values: tuple[float, ...]


def TensorShapes(auxiliary_width: int, architecture: TraArchitecture) -> tuple[tuple[str, tuple[int, ...]], ...]:
    if type(auxiliary_width) is not int or auxiliary_width not in (5, 6):
        raise ValueError("V5 auxiliary width must be five or six")
    width = architecture.hidden_channels
    representation = width + auxiliary_width
    experts = architecture.experts
    return (
        ("experts.bias", (experts * 3,)),
        ("experts.weight", (experts * 3, representation)),
        ("lstm.bias_hh_l0", (4 * width,)),
        ("lstm.bias_ih_l0", (4 * width,)),
        ("lstm.weight_hh_l0", (4 * width, width)),
        ("lstm.weight_ih_l0", (4 * width, len(SEQUENCE_CHANNELS))),
        ("router.bias", (experts,)),
        ("router.weight", (experts, representation)),
    )


def DecodeTraTensors(value: object, auxiliary_width: int, architecture: TraArchitecture) -> tuple[TraTensor, ...]:
    shapes = dict(TensorShapes(auxiliary_width, architecture))
    if not isinstance(value, list) or len(value) != len(shapes):
        raise ValueError("V5 tensor count is invalid")
    limit = 3.4028234663852886e38 if architecture.compute_dtype == "float32" else sys.float_info.max
    tensors: list[TraTensor] = []
    for raw in value:
        if not isinstance(raw, dict) or set(raw) != {"name", "shape", "values"}:
            raise ValueError("V5 tensor fields are invalid")
        name, shape, values = raw["name"], raw["shape"], raw["values"]
        if (
            not isinstance(name, str)
            or name not in shapes
            or not isinstance(shape, list)
            or any(type(v) is not int for v in shape)
            or tuple(shape) != shapes[name]
            or not isinstance(values, list)
            or len(values) != math.prod(shapes[name])
            or any(type(v) not in (float, int) or not -limit <= v <= limit for v in values)
        ):
            raise ValueError("V5 tensor identity, dimensions or values are invalid")
        tensors.append(TraTensor(name, shapes.pop(name), tuple(float(v) for v in values)))
    if shapes:
        raise ValueError("V5 tensors are incomplete")
    return tuple(sorted(tensors, key=lambda t: t.name))


def DecodeTraNetwork(value: object, auxiliary_width: int) -> tuple[float, tuple[TraTensor, ...], TraArchitecture]:
    if not isinstance(value, dict) or set(value) != {
        "contract",
        "architecture",
        "hidden_channels",
        "compute_dtype",
        "experts",
        "dropout",
        "weights",
    }:
        raise ValueError("V5 network structure identity missing or invalid; retraining required")
    channels, dtype, experts = value["hidden_channels"], value["compute_dtype"], value["experts"]
    if (
        type(channels) is not int
        or type(experts) is not int
        or dtype not in ("float32", "float64")
        or value["architecture"] != TRA_NETWORK_CONTRACT
    ):
        raise ValueError("V5 network architecture is invalid")
    architecture = TraArchitecture(channels, "float32" if dtype == "float32" else "float64", experts)
    dropout = value["dropout"]
    if (
        value["contract"] != SEQUENCE_CONTRACT
        or type(dropout) not in (int, float)
        or not 0 <= dropout < 1
    ):
        raise ValueError("V5 network contract is invalid")
    return float(dropout), DecodeTraTensors(value["weights"], auxiliary_width, architecture), architecture


__all__ = [
    "TraTensor",
    "TensorShapes",
    "DecodeTraTensors",
    "DecodeTraNetwork",
]
