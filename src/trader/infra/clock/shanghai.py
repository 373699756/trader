"""Timezone-aware clock adapter for Shanghai business time."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class ShanghaiClock:
    """Normalize an injected wall clock to the product business timezone."""

    value: Callable[[], datetime]

    def now(self) -> datetime:
        return InShanghaiTime(self.value())


def InShanghaiTime(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("business clock must be timezone-aware")
    return value.astimezone(_SHANGHAI)


__all__ = ["InShanghaiTime", "ShanghaiClock"]
