"""Immutable V5 fitting parameters, independent of the optional tensor runtime."""

import math
from dataclasses import dataclass
from typing import Literal

from trader.training.domain.tra_checkpoints import MAX_TRA_EPOCHS

TraComputeDtype = Literal["float32", "float64"]
TRA_NETWORK_CONTRACT = "lstm_tra_lr_hard_router_multiclass"


@dataclass(frozen=True)
class TraArchitecture:
    hidden_channels: int
    compute_dtype: TraComputeDtype
    experts: int

    def __post_init__(self) -> None:
        if type(self.hidden_channels) is not int or self.hidden_channels not in (4, 8, 16):
            raise ValueError("V5 hidden_channels must be 4, 8 or 16")
        if type(self.experts) is not int or not 2 <= self.experts <= 8:
            raise ValueError("V5 experts must be between two and eight")
        if self.compute_dtype not in ("float32", "float64"):
            raise ValueError("V5 compute_dtype must be float32 or float64")


@dataclass(frozen=True)
class TraFittingParameters:
    minimum_industry_training_rows: int
    learning_rate: float
    weight_decay: float
    dropout: float
    batch_size: int
    epochs: int
    seed: int
    hidden_channels: int
    compute_dtype: TraComputeDtype
    compute_threads: int
    experts: int
    temperature: float
    transport_weight: float
    transport_epsilon: float
    transport_iterations: int

    def __post_init__(self) -> None:
        TraArchitecture(self.hidden_channels, self.compute_dtype, self.experts)
        if (
            any(
                type(value) is not int
                for value in (
                    self.minimum_industry_training_rows,
                    self.batch_size,
                    self.epochs,
                    self.seed,
                    self.compute_threads,
                    self.transport_iterations,
                )
            )
            or not all(
                math.isfinite(value)
                for value in (
                    self.learning_rate,
                    self.weight_decay,
                    self.dropout,
                    self.temperature,
                    self.transport_weight,
                    self.transport_epsilon,
                )
            )
            or self.minimum_industry_training_rows < 1
            or not 0 < self.learning_rate <= 1
            or not 0 <= self.weight_decay <= 1
            or not 0 <= self.dropout < 1
            or not 1 <= self.batch_size <= 256
            or not 1 <= self.epochs <= MAX_TRA_EPOCHS
            or not 0 <= self.seed < 2**64
            or not 0.01 <= self.temperature <= 10
            or not 0 < self.transport_weight <= 10
            or not 0.01 <= self.transport_epsilon <= 1
            or not 1 <= self.transport_iterations <= 100
            or not 1 <= self.compute_threads <= 4
        ):
            raise ValueError("V5 fitting parameters are outside their bounded contract")

    @property
    def architecture(self) -> TraArchitecture:
        return TraArchitecture(self.hidden_channels, self.compute_dtype, self.experts)


__all__ = ["TRA_NETWORK_CONTRACT", "TraArchitecture", "TraComputeDtype", "TraFittingParameters"]
