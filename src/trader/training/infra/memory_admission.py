"""Atomic fitting reservations below the existing process memory scope."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
import sys
from threading import Condition

from trader.training.application.resources import TrainingMemorySettings
from trader.training.infra.cgroup import ReadTrainingCgroupScopes


class TrainingMemoryRequestExceedsBudget(ValueError):
    def __init__(self, required_bytes: int, capacity_bytes: int) -> None:
        super().__init__(f"training_memory_request_exceeds_budget:{required_bytes}:{capacity_bytes}")
        self.capacity_bytes = capacity_bytes


class TrainingMemoryBudget:
    def __init__(self, capacity_bytes: int) -> None:
        if type(capacity_bytes) is not int or capacity_bytes <= 0:
            raise ValueError("training_memory_budget_invalid")
        self.capacity_bytes = capacity_bytes
        self._available = capacity_bytes
        self._condition = Condition()

    @contextmanager
    def reserve(self, required_bytes: int, heartbeat: Callable[[], None]) -> Iterator[None]:
        if type(required_bytes) is not int or not 0 < required_bytes <= self.capacity_bytes:
            raise TrainingMemoryRequestExceedsBudget(required_bytes, self.capacity_bytes)
        with self._condition:
            while self._available < required_bytes:
                heartbeat()
                self._condition.wait(timeout=0.25)
            heartbeat()
            self._available -= required_bytes
        try:
            yield
        finally:
            with self._condition:
                self._available += required_bytes
                self._condition.notify_all()


def _available_memory() -> int | None:
    try:
        lines = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
        return next(int(line.split()[1]) * 1024 for line in lines if line.startswith("MemAvailable:"))
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def TrainingReadHeadroom(settings: TrainingMemorySettings) -> int:
    """Use only measured spare memory for optional file pages, without the fitting floor."""
    available = _available_memory()
    if available is None:
        return 0
    try:
        limits = _cgroup_headroom()
    except ValueError:
        # Optional read-ahead can stop when a controller disappears. Fitting still requires a verified limit.
        return 0
    remaining = min((available, *limits))
    return min(settings.maximum_bytes, max(0, remaining - settings.reserve_bytes))


def FittingMemoryCapacity(settings: TrainingMemorySettings) -> int:
    capacity = settings.maximum_bytes
    available = _available_memory()
    if available is not None:
        capacity = min(capacity, max(settings.minimum_available_bytes, available - settings.reserve_bytes))
    for remaining in _cgroup_headroom():
        capacity = min(capacity, max(1, remaining - settings.reserve_bytes))
    return capacity


def _cgroup_headroom() -> tuple[int, ...]:
    if sys.platform != "linux":
        return ()
    try:
        values = []
        for scope in ReadTrainingCgroupScopes("memory"):
            names = ("memory.max", "memory.high") if scope.unified else ("memory.limit_in_bytes",)
            usage_name = "memory.current" if scope.unified else "memory.usage_in_bytes"
            for directory in scope.directories:
                limits: list[int] = []
                for name in names:
                    path = directory / name
                    if not path.is_file():
                        continue
                    text = path.read_text(encoding="ascii").strip()
                    if (text == "max" and scope.unified) or (text == "-1" and not scope.unified):
                        continue
                    if not text.isdecimal():
                        raise ValueError("training_memory_limit_invalid")
                    limits.append(int(text))
                if limits:
                    usage = (directory / usage_name).read_text(encoding="ascii").strip()
                    if not usage.isdecimal():
                        raise ValueError("training_memory_usage_invalid")
                    values.append(max(0, min(limits) - int(usage)))
        return tuple(values)
    except (OSError, ValueError, IndexError) as exc:
        raise ValueError("training_memory_limit_unavailable") from exc
