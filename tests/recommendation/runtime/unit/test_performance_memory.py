"""A real process reading checks that current RSS is not its historical peak."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from trader.infra import process_memory


def test_process_memory_reads_positive_current_and_peak_values() -> None:
    sample = process_memory.ReadPerformanceMemory()
    assert sample.current_rss_bytes > 0
    assert sample.peak_rss_bytes > 0
    # A later peak sample covers allocations and accounting movement during reads.
    later = process_memory.ReadPerformanceMemory()
    assert later.peak_rss_bytes + 1024 * 1024 >= sample.current_rss_bytes


@pytest.mark.parametrize(("platform", "expected"), (("darwin", 21), ("linux", 21 * 1024)))
def test_peak_only_uses_native_units_without_starting_ps(
    monkeypatch: pytest.MonkeyPatch, platform: str, expected: int,
) -> None:
    monkeypatch.setattr(process_memory, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(process_memory, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(process_memory, "subprocess", SimpleNamespace(run=lambda *_a, **_kw: pytest.fail("started ps")))
    usage = SimpleNamespace(RUSAGE_SELF=0, getrusage=lambda _owner: SimpleNamespace(ru_maxrss=21))
    monkeypatch.setitem(sys.modules, "resource", usage)
    assert process_memory.ReadProcessPeakRssBytes() == expected


def test_windows_peak_only_reports_peak_working_set_or_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_memory, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(process_memory, "_windows_memory", lambda: process_memory.PerformanceMemorySample(4, 8))
    assert process_memory.ReadProcessPeakRssBytes() == 8

    def denied() -> process_memory.PerformanceMemorySample:
        raise PermissionError

    monkeypatch.setattr(process_memory, "_windows_memory", denied)
    assert process_memory.ReadProcessPeakRssBytes() is None
