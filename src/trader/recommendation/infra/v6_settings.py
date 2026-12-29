"""Strict input boundary for the independent V6 fusion weights."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from trader.infra.regular_file import ReadRegularFile
from trader.infra.settings.parser import ConfigurationError, Number, RequireExactKeys
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.v6_ranking import V6Weights


@dataclass(frozen=True, slots=True)
class V6Settings:
    tomorrow: V6Weights
    d25: V6Weights

    def for_strategy(self, strategy: Strategy) -> V6Weights:
        if strategy is Strategy.TOMORROW:
            return self.tomorrow
        if strategy is Strategy.D25:
            return self.d25
        raise ValueError("v6_invalid_strategy")


def ParseV6Weights(raw: object) -> V6Weights:
    if not isinstance(raw, dict):
        raise ConfigurationError("v6_weights_invalid")
    RequireExactKeys(raw, {"local", "logistic", "lightgbm", "lambdarank", "tcn"}, "v6")
    return V6Weights(
        local=Number(raw, "local"), logistic=Number(raw, "logistic"), lightgbm=Number(raw, "lightgbm"),
        lambdarank=Number(raw, "lambdarank"), tcn=Number(raw, "tcn"),
    )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ConfigurationError("v6_weights_invalid")
    return result


def _decimal_weight(text: str) -> float:
    value = float(text)
    if Decimal(text) != Decimal(str(value)):
        raise ConfigurationError("v6_weights_invalid")
    return value


def LoadV6Settings(config_dir: Path) -> V6Settings:
    try:
        content = ReadRegularFile(config_dir / "v6.json", maximum_bytes=16 * 1024)
        raw = json.loads(content.decode("utf-8"), object_pairs_hook=_unique_keys, parse_float=_decimal_weight)
        if not isinstance(raw, dict):
            raise ConfigurationError("v6_weights_invalid")
        RequireExactKeys(raw, {"tomorrow", "d25"}, "v6.json")
        return V6Settings(ParseV6Weights(raw["tomorrow"]), ParseV6Weights(raw["d25"]))
    except (OSError, ValueError, OverflowError, InvalidOperation, RecursionError) as exc:
        raise ConfigurationError("v6_weights_invalid") from exc


__all__ = ["LoadV6Settings", "ParseV6Weights", "V6Settings"]
