"""Shared output and measurement helpers for internal runtime diagnostics."""

from __future__ import annotations

import json
import math
import statistics
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path


def EmitReport(report: Mapping[str, object]) -> None:
    """Write one machine-readable report to stdout for the public orchestrator."""
    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


def WriteReport(
    report: Mapping[str, object],
    output: str,
    output_format: str = "json",
    *,
    renderer: Callable[[Mapping[str, object]], str] | None = None,
) -> None:
    if output_format == "text":
        if renderer is None:
            raise ValueError("text_output_requires_selected_renderer")
        rendered = renderer(report)
    else:
        rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if output == "-":
        sys.stdout.write(rendered)
    else:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(rendered)


def ReadJsonReports(output: str) -> tuple[dict[str, object], ...]:
    """Read complete report objects, preserving the existing tolerance of text progress lines."""
    decoder = json.JSONDecoder()
    reports: list[dict[str, object]] = []
    cursor = 0
    while cursor < len(output):
        if output[cursor].isspace():
            cursor += 1
            continue
        if output[cursor] != "{":
            newline = output.find("\n", cursor)
            if newline < 0:
                break
            cursor = newline + 1
            continue
        value, cursor = decoder.raw_decode(output, cursor)
        if not isinstance(value, dict):
            raise ValueError("diagnostic_report_must_be_object")
        reports.append(value)
    return tuple(reports)


def SummarizeLatencyMs(values: Sequence[float], *, precision: int | None = 1) -> dict[str, float | int | None]:
    """Return the common nearest-rank latency summary used by source probes."""
    def measurement(value: float) -> float:
        return value if precision is None else round(value, precision)

    if not values:
        return {"sample_count": 0, "p50_ms": None, "p95_ms": None, "maximum_ms": None}
    ordered = sorted(values)
    p95_index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return {
        "sample_count": len(ordered),
        "p50_ms": measurement(statistics.median(ordered)),
        "p95_ms": measurement(ordered[p95_index]),
        "maximum_ms": measurement(ordered[-1]),
    }
