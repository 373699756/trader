"""Checked primitive values for D25 model documents."""

import math
from collections.abc import Mapping


def ParseD25ModelFields(value: object, keys: set[str]) -> Mapping[str, object]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("d25_probability_artifact_fields_invalid")
    return value


def ParseD25ModelNumber(value: object) -> float:
    if type(value) not in (int, float):
        raise ValueError("d25_probability_number_invalid")
    assert isinstance(value, (int, float))
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("d25_probability_number_invalid") from exc
    if not math.isfinite(number):
        raise ValueError("d25_probability_number_invalid")
    return number


def ParseD25ModelVector(value: object, count: int) -> tuple[float, ...]:
    if not isinstance(value, list) or len(value) != count:
        raise ValueError("d25_probability_vector_invalid")
    return tuple(ParseD25ModelNumber(item) for item in value)
