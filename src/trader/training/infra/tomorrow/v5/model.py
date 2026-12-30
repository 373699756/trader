"""Tomorrow V5 three-class TRA and native runtime adapter."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from importlib.util import find_spec
from typing import TYPE_CHECKING

import numpy as np

from trader.recommendation.domain.market.tomorrow_probability import (
    TOMORROW_FEATURE_NAMES,
    TOMORROW_SEQUENCE_FEATURE_NAMES,
)
from trader.training.infra.tra.multiclass_fitting import FitMulticlassTra, FittedMulticlassTra
from trader.training.infra.tra.settings import TraArchitecture, TraFittingParameters
from trader.training.infra.tra.tensors import TraTensor
from trader.training.infra.tra.transforms import TraFeatureRows

if TYPE_CHECKING:
    from trader.training.infra.tra.network import TraNetwork

ALGORITHM = "tra_multiclass"


@dataclass(frozen=True, slots=True)
class TomorrowTraModel:
    means: tuple[float, ...]
    scales: tuple[float, ...]
    dropout: float
    tensors: tuple[TraTensor, ...]
    architecture: TraArchitecture

    def __post_init__(self) -> None:
        width = len(TOMORROW_SEQUENCE_FEATURE_NAMES)
        if (
            len(self.means) != width or len(self.scales) != width
            or not all(math.isfinite(value) for value in (*self.means, *self.scales))
            or any(value <= 0 for value in self.scales) or not 0 <= self.dropout < 1
        ):
            raise ValueError("tomorrow_tra_transforms_invalid")


@dataclass(frozen=True, slots=True)
class _TrainingRows:
    features: TraFeatureRows
    labels: np.ndarray


def FitTomorrowTra(
    features: TraFeatureRows, labels: np.ndarray, parameters: TraFittingParameters,
    check: Callable[[], None], threads: int,
    *, report: Callable[[int, int, int], None] | None = None,
) -> tuple[TomorrowTraModel, FittedMulticlassTra]:
    fitted = FitMulticlassTra(
        _TrainingRows(features, labels), parameters, min(threads, parameters.compute_threads),
        check, report=report,
    )
    return TomorrowTraModel(
        tuple(fitted.means), tuple(fitted.scales), parameters.dropout,
        fitted.network.tensors(), parameters.architecture,
    ), fitted


def LoadTomorrowNetwork(model: TomorrowTraModel) -> TraNetwork:
    if find_spec("torch") is None:
        raise ValueError("tomorrow_v5_tensor_dependency_unavailable")
    try:
        from trader.training.infra.tra.network import ConfigureTraRuntime, TraNetwork
    except ImportError as exc:
        raise ValueError("tomorrow_v5_tensor_dependency_unavailable") from exc

    ConfigureTraRuntime(training=False)
    network = TraNetwork(len(TOMORROW_FEATURE_NAMES), model.dropout, model.architecture)
    network.load_tensors(model.tensors)
    network.eval()
    return network
