"""Product-free names and canonical parsing for explicit diagnostic experiments."""

from typing import Literal

ExecutionCandidate = Literal[
    "baseline", "resources", "selected",
]
CpuCandidate = Literal["baseline", "two_plus_one", "three_single"]
ExecutionComponent = Literal["resources"]
FanoutCandidate = Literal["baseline", "batch_double", "queue_double"]


def ParseExecutionComponents(value: str) -> tuple[ExecutionComponent, ...]:
    """Require the sole component supported by the event training path."""
    if not isinstance(value, str) or value.strip() != "resources":
        raise ValueError("training_execution_components_invalid")
    return ("resources",)


__all__ = [
    "CpuCandidate",
    "ExecutionCandidate",
    "ExecutionComponent",
    "FanoutCandidate",
    "ParseExecutionComponents",
]
