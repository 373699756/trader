"""Settlement result for a strategy's configured prediction target."""

from enum import Enum


class TargetOutcome(str, Enum):
    HIT = "hit"
    MISS = "miss"
    PENDING = "pending"
