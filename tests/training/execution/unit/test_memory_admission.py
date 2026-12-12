"""Mounted cgroup memory limits and atomic cancellation-safe fitting budgets."""

from tests.helpers.training.training_resources import TrainingResourceSettingsFixture

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from threading import Event

import pytest

from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.history import read_ahead
from trader.training.infra.memory_admission import FittingMemoryCapacity, TrainingMemoryBudget, TrainingReadHeadroom

RESOURCE_SETTINGS = TrainingResourceSettingsFixture()
_GIB = 1024**3


def _memory_files(monkeypatch, files):
    monkeypatch.setattr(sys, "platform", "linux")

    def read(path, **kwargs):
        if str(path) not in files:
            raise FileNotFoundError(str(path))
        value = files[str(path)]
        if isinstance(value, OSError):
            raise value
        if isinstance(value, bytes):
            return value.decode(**kwargs)
        return value

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(Path, "is_file", lambda path: str(path) in files)


@pytest.mark.parametrize("unified", (False, True))
@pytest.mark.parametrize("mount_root", ("/", "/tenant"))
def test_capacity_honors_mounted_controller_and_tightest_visible_parent(monkeypatch, unified, mount_root):
    membership = f"{mount_root.rstrip('/')}/user/job"
    files = {
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": f"0::{membership}\n" if unified else f"7:memory:{membership}\n",
        "/proc/self/mountinfo": (
            f"1 0 0:1 {mount_root} /fixture rw - cgroup2 cgroup rw\n" if unified
            else f"1 0 0:1 {mount_root} /fixture rw - cgroup cgroup rw,memory\n"
        ),
    }
    name = "memory.max" if unified else "memory.limit_in_bytes"
    usage = "memory.current" if unified else "memory.usage_in_bytes"
    files.update({
        f"/fixture/user/job/{name}": str(4 * _GIB),
        f"/fixture/user/job/{usage}": str(_GIB // 4),
        f"/fixture/user/{name}": str(4 * _GIB),
        f"/fixture/user/{usage}": str(2 * _GIB),
        f"/fixture/{name}": "max" if unified else str(2**63 - 4096),
        f"/fixture/{usage}": str(3 * _GIB),
    })
    _memory_files(monkeypatch, files)
    assert FittingMemoryCapacity(RESOURCE_SETTINGS.memory) == _GIB // 2
    assert TrainingReadHeadroom(RESOURCE_SETTINGS.memory) == _GIB // 2


def test_controller_paths_use_filesystem_encoding_and_keep_unicode_spaces(monkeypatch):
    group = "研究　任务"
    mount = "/统计　资源"
    _memory_files(monkeypatch, {
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": f"0::/{group}\n".encode(),
        "/proc/self/mountinfo": (
            b"1 0 0:1 / /media/\xff rw - ext4 dev rw\n"
            + f"2 0 0:2 / {mount} rw - cgroup2 cgroup rw\n".encode()
        ),
        f"{mount}/{group}/memory.max": str(4 * _GIB),
        f"{mount}/{group}/memory.current": str(2 * _GIB),
    })
    assert FittingMemoryCapacity(RESOURCE_SETTINGS.memory) == _GIB // 2
    assert TrainingReadHeadroom(RESOURCE_SETTINGS.memory) == _GIB // 2


@pytest.mark.parametrize("available", (None, "MemAvailable:\n", "MemAvailable: 2048 kB\n"))
def test_prefetch_never_uses_the_minimum_fitting_reservation(monkeypatch, available):
    files = {"/proc/self/cgroup": "", "/proc/self/mountinfo": ""}
    if available is not None:
        files["/proc/meminfo"] = available
    _memory_files(monkeypatch, files)
    assert TrainingReadHeadroom(RESOURCE_SETTINGS.memory) == 0


def test_optional_read_stops_if_cgroup_usage_becomes_unavailable(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    path.write_bytes(b"input")
    files = {
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": "0::/job\n",
        "/proc/self/mountinfo": "1 0 0:1 / /fixture rw - cgroup2 cgroup rw\n",
        "/fixture/job/memory.max": str(4 * _GIB),
        "/fixture/job/memory.current": "0",
    }
    _memory_files(monkeypatch, files)
    reads = []

    def prefetch(_path, check):
        reads.append("started")
        del files["/fixture/job/memory.current"]
        check()
        pytest.fail("optional read continued without a verified memory limit")

    monkeypatch.setattr(read_ahead, "PrefetchHistoryPricePages", prefetch)
    read_ahead.PrefetchTrainingHistory(RESOURCE_SETTINGS.memory, lambda: False, path, clock=iter((0, 1)).__next__)
    read_ahead.PrefetchTrainingHistory(RESOURCE_SETTINGS.memory, lambda: False, path)
    assert reads == ["started"]
    with pytest.raises(ValueError, match="training_memory_limit_unavailable"):
        FittingMemoryCapacity(RESOURCE_SETTINGS.memory)


def test_second_read_is_optional_but_cancellation_is_not(tmp_path, monkeypatch):
    path = tmp_path / "prices.sqlite3"
    path.write_bytes(b"input")
    reads = []

    def prefetch(_path, check):
        reads.append("started")
        check()
        reads.append("finished")

    monkeypatch.setattr(read_ahead, "PrefetchHistoryPricePages", prefetch)
    limits = iter((1, 10, 0, 10, 10, 10))
    monkeypatch.setattr(read_ahead, "TrainingReadHeadroom", lambda _: next(limits))
    for seconds in (0, 2, 91, 0):
        read_ahead.PrefetchTrainingHistory(
            RESOURCE_SETTINGS.memory, lambda: False, path, clock=iter((0, seconds)).__next__,
        )
    assert reads == ["started", "started", "started", "finished"]
    with pytest.raises(InterruptedError):
        read_ahead.PrefetchTrainingHistory(RESOURCE_SETTINGS.memory, iter((False, True)).__next__, path)


@pytest.mark.parametrize("limit,expected", (("max", 3 * _GIB), (str(2 * _GIB), _GIB // 2), ("0", 1)))
def test_unified_high_limit_is_a_conservative_budget_bound(monkeypatch, limit, expected):
    _memory_files(monkeypatch, {
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": "0::/job\n",
        "/proc/self/mountinfo": "1 0 0:1 / /fixture rw - cgroup2 cgroup rw\n",
        "/fixture/job/memory.max": "max",
        "/fixture/memory.high": limit,
        "/fixture/memory.current": "0",
    })
    assert FittingMemoryCapacity(RESOURCE_SETTINGS.memory) == expected


@pytest.mark.parametrize("failure", ("membership", "mount", "mapping", "malformed", "unreadable", "missing_usage", "invalid_usage"))
def test_unknown_memory_constraints_fail_before_creating_a_fitting_budget(monkeypatch, failure):
    files = {
        "/proc/meminfo": "MemAvailable: 8388608 kB\n",
        "/proc/self/cgroup": "0::/job\n",
        "/proc/self/mountinfo": "1 0 0:1 / /fixture rw - cgroup2 cgroup rw\n",
        "/fixture/job/memory.max": "max",
    }
    if failure == "membership":
        del files["/proc/self/cgroup"]
    elif failure == "mount":
        files["/proc/self/mountinfo"] = "broken"
    elif failure == "mapping":
        files["/proc/self/mountinfo"] = "1 0 0:1 /another /fixture rw - cgroup2 cgroup rw\n"
    elif failure == "malformed":
        files["/fixture/job/memory.max"] = "unknown"
    elif failure in {"missing_usage", "invalid_usage"}:
        files["/fixture/job/memory.max"] = str(4 * _GIB)
        if failure == "invalid_usage":
            files["/fixture/job/memory.current"] = "-1"
    else:
        files["/fixture/job/memory.max"] = PermissionError("fixture unreadable")
    _memory_files(monkeypatch, files)
    with pytest.raises(ValueError, match="training_memory_limit_unavailable") as caught:
        FittingMemoryCapacity(RESOURCE_SETTINGS.memory)
    assert isinstance(caught.value.__cause__, (OSError, ValueError, IndexError))


def test_non_linux_keeps_the_existing_capacity_without_reading_cgroup_files(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")

    def absent(_path, **_kwargs):
        raise FileNotFoundError("fixture no proc filesystem")

    monkeypatch.setattr(Path, "read_text", absent)
    assert FittingMemoryCapacity(RESOURCE_SETTINGS.memory) == 3 * _GIB


@pytest.mark.parametrize("value", (True, False, 1.5, float("nan"), float("inf"), 0, -1))
def test_budget_and_request_require_positive_integer_bytes(value):
    with pytest.raises(ValueError, match="training_memory_budget_invalid"):
        TrainingMemoryBudget(value)
    budget = TrainingMemoryBudget(100)
    with pytest.raises(ValueError, match="training_memory_request_exceeds_budget"), budget.reserve(value, lambda: None):
        pytest.fail("invalid byte request entered")
    with budget.reserve(100, lambda: None):
        pass


def test_cancelled_memory_wait_returns_the_already_held_cpu_reservation():
    cpu, memory = TrainingCpuBudget(3, settings=TrainingResourceSettingsFixture().cpu), TrainingMemoryBudget(100)
    waiting, cancelled = Event(), Event()

    def heartbeat():
        waiting.set()
        if cancelled.is_set():
            raise InterruptedError("fixture_cancelled")

    def fit():
        with cpu.reserve(2, lambda: None), memory.reserve(100, heartbeat):
            pytest.fail("memory was overcommitted")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with memory.reserve(100, lambda: None):
            future = pool.submit(fit)
            assert waiting.wait(2)
            cancelled.set()
            with pytest.raises(InterruptedError, match="fixture_cancelled"):
                future.result(timeout=2)
            with cpu.reserve(cpu.capacity, lambda: None):
                pass
    with cpu.reserve(cpu.capacity, lambda: None), memory.reserve(100, lambda: None):
        pass


@pytest.mark.parametrize("failure", (RuntimeError, InterruptedError))
def test_failure_inside_fitting_returns_both_full_budgets(failure):
    cpu, memory = TrainingCpuBudget(3, settings=TrainingResourceSettingsFixture().cpu), TrainingMemoryBudget(100)
    with pytest.raises(failure, match="fixture_fit_failed"):
        with cpu.reserve(2, lambda: None), memory.reserve(100, lambda: None):
            raise failure("fixture_fit_failed")
    with cpu.reserve(cpu.capacity, lambda: None), memory.reserve(100, lambda: None):
        pass
