"""D25 V5 industry TRA fit with fixed-epoch diagnostics from one trajectory."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass

import numpy as np

from trader.recommendation.application.ports.loaded_profile import ModelInput
from trader.recommendation.domain.market.v5.features import SEQUENCE_CONTRACT
from trader.training.infra.d25.model_fields import ParseD25ModelFields, ParseD25ModelVector
from trader.training.infra.sample_index import TrainingSampleMatrix
from trader.training.infra.tra.manifest import SEQUENCE_FEATURE_IDS
from trader.training.infra.tra.multiclass_fitting import FitMulticlassTra
from trader.training.infra.tra.settings import TRA_NETWORK_CONTRACT, TraArchitecture, TraFittingParameters
from trader.training.infra.tra.tensors import DecodeTraNetwork, TraTensor

ALGORITHM = "tra_multiclass"


@dataclass(frozen=True, slots=True)
class D25TraModel:
    means: tuple[float, ...]
    scales: tuple[float, ...]
    dropout: float
    tensors: tuple[TraTensor, ...]
    architecture: TraArchitecture


def FitD25Tra(
    training: TrainingSampleMatrix, parameters: TraFittingParameters, threads: int, check: Callable[[], None],
    *, report: Callable[[int, int, int], None] | None = None,
    checkpoint: Callable[[int, Callable[[np.ndarray], np.ndarray]], None] | None = None,
) -> tuple[D25TraModel, Callable[[np.ndarray], np.ndarray]]:
    """Consume this industry's private training features, leaving labels intact."""
    fitted = FitMulticlassTra(training, parameters, threads, check, report=report, consume_features=True)
    if checkpoint is not None:
        for epoch, earlier in fitted.checkpoints:
            checkpoint(epoch, earlier.logits)
    return (
        D25TraModel(tuple(fitted.means), tuple(fitted.scales), parameters.dropout,
                    fitted.network.tensors(), parameters.architecture), fitted.logits,
    )


def EncodeD25Tra(model: D25TraModel) -> dict[str, object]:
    return {
        "means": model.means, "scales": model.scales,
        "network": {
            "contract": SEQUENCE_CONTRACT, "architecture": TRA_NETWORK_CONTRACT,
            "hidden_channels": model.architecture.hidden_channels, "compute_dtype": model.architecture.compute_dtype,
            "experts": model.architecture.experts,
            "dropout": model.dropout, "weights": tuple(asdict(tensor) for tensor in model.tensors),
        },
    }


def DecodeD25Tra(value: object, width: int) -> D25TraModel:
    raw = ParseD25ModelFields(value, {"means", "scales", "network"})
    means, scales = ParseD25ModelVector(raw["means"], width), ParseD25ModelVector(raw["scales"], width)
    if min(scales) <= 0:
        raise ValueError("d25_probability_transform_invalid")
    dropout, tensors, architecture = DecodeTraNetwork(raw["network"], width - len(SEQUENCE_FEATURE_IDS))
    return D25TraModel(means, scales, dropout, tensors, architecture)


def LoadD25TraScorer(model: D25TraModel, auxiliary_width: int) -> Callable[[Sequence[ModelInput]], np.ndarray]:
    from trader.training.infra.tra.network import TraNetwork

    network = TraNetwork(auxiliary_width, model.dropout, model.architecture)
    network.load_tensors(model.tensors)
    network.eval()
    means, scales = np.asarray(model.means), np.asarray(model.scales)

    def scores(items: Sequence[ModelInput]) -> np.ndarray:
        if any(item.sequence is None for item in items):
            raise ValueError("d25_probability_sequence_missing")
        values = np.asarray([(*item.alpha_features, *item.sequence.values) for item in items if item.sequence is not None])
        return network.predict((values - means) / scales)

    return scores
