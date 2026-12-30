"""Research-only sequence settings. The last input step is the previous market session."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from trader.training.domain.evaluation.study_factor_values import DAILY_FORMULAS
from trader.training.domain.evaluation.study_inputs import MAX_STUDY_LOOKBACK


@dataclass(frozen=True, slots=True)
class SequenceReturnSettings:
    compare_local: bool
    hidden_size: int
    batch_size: int
    epochs: int
    learning_rate: float
    seed: int
    fit_sessions: int
    steps: int
    factors: tuple[str, ...]

    def __post_init__(self) -> None:
        dimensions = (self.hidden_size, self.batch_size, self.epochs, self.fit_sessions, self.steps)
        if (
            type(self.compare_local) is not bool or any(type(value) is not int or value < 1 for value in dimensions)
            or not isfinite(self.learning_rate) or self.learning_rate <= 0
            or type(self.seed) is not int or not 0 <= self.seed < 2**32
        ):
            raise ValueError("sequence_study_settings_invalid")
        # Only formulas derived entirely from the trailing price and volume history are eligible.
        allowed = {
            formula.name for formula in DAILY_FORMULAS
            if formula.family in {"momentum", "trend", "volume", "price_volume", "volatility", "candle"}
            or formula.family == "liquidity" and "turnover" not in formula.name
        }
        if not self.factors or len(set(self.factors)) != len(self.factors) or not set(self.factors) <= allowed:
            raise ValueError("sequence_study_factors_invalid")
        if self.prior_sessions > MAX_STUDY_LOOKBACK:
            raise ValueError("study_history_lookback_invalid")

    @property
    def prior_sessions(self) -> int:
        longest = max(formula.sessions for formula in DAILY_FORMULAS if formula.name in self.factors)
        return self.steps - 1 + longest
