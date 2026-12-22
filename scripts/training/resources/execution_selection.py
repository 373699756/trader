"""Product-free names and canonical parsing for explicit diagnostic experiments."""

from typing import Literal, get_args

ExecutionCandidate = Literal[
    "baseline", "resources", "selected",
]
CpuCandidate = Literal["baseline", "two_plus_one", "three_single"]
ExecutionComponent = Literal["resources"]
FanoutCandidate = Literal["baseline", "batch_double", "queue_double"]
ComputationCandidate = Literal["baseline", "indexed_anchors", "schema_cache", "combined", "d25_ratio"]
COMPUTATION_CANDIDATES: tuple[ComputationCandidate, ...] = get_args(ComputationCandidate)


def ParseExecutionComponents(value: str) -> tuple[ExecutionComponent, ...]:
    """Require the sole component supported by the event training path."""
    if not isinstance(value, str) or value.strip() != "resources":
        raise ValueError("training_execution_components_invalid")
    return ("resources",)


__all__ = [
    "COMPUTATION_CANDIDATES",
    "ComputationCandidate",
    "CpuCandidate",
    "ExecutionCandidate",
    "ExecutionComponent",
    "FanoutCandidate",
    "ParseExecutionComponents",
]
