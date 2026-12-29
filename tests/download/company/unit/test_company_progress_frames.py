"""Three-line company snapshots share one time and one terminal write boundary."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import StringIO
from threading import Barrier, Event, Lock

import pytest

from trader.download.application.progress_message import (
    ProgressField,
    ProgressMessage,
    ProgressRow,
    ProgressTask,
)
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.progress_projection import WithProgressTime
from trader.download.infra.terminal_progress import RenderProgress, TerminalDownloadProgress


class _RecordingStream(StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []
        self.flushes = 0

    def write(self, value: str) -> int:
        self.writes.append(value)
        return super().write(value)

    def flush(self) -> None:
        self.flushes += 1
        super().flush()


def _frame(marker: str, *, compact: bool = False) -> ProgressMessage:
    return ProgressMessage(
        (ProgressField(marker + " 总览"),),
        task=ProgressTask("company", "financial", "总览"),
        compact=compact,
        rows=(
            ProgressRow("范围", (ProgressField(marker + " 范围"),)),
            ProgressRow("任务", (ProgressField(marker + " 任务"),)),
        ),
    )


def _frame_text(frame: ProgressMessage) -> str:
    return " | ".join(field.text for fields in (frame.fields, *(row.fields for row in frame.rows)) for field in fields)


def test_three_line_frame_writes_and_flushes_once_and_cleans_field_newlines() -> None:
    stream = _RecordingStream()
    frame = _frame("巨潮\n公告\x1b[31m|控制符")
    message = WithProgressTime(frame, 590.0, 123.0)
    TerminalDownloadProgress(stream)(message)
    assert len(stream.writes) == stream.flushes == 1
    assert stream.writes[0] == RenderProgress(message) + "\n"
    lines = stream.getvalue().splitlines()
    assert len(lines) == 3
    assert all("\x1b" not in line and "巨潮 公告 控制符" in line for line in lines)


@pytest.mark.parametrize("compact", [False, True])
def test_all_three_prefixes_share_total_and_stage_time(compact: bool) -> None:
    frame = WithProgressTime(_frame("同次快照", compact=compact), 590.9, 123.9)
    fields = (frame.fields, *(row.fields for row in frame.rows))
    assert [row[0].text.strip() for row in fields] == ["00:09:50"] * 3
    assert all(row[1].text.rstrip().endswith("00:02:03") for row in fields)
    assert [row[1].text.split()[0] for row in fields] == ["company·总览", "company·范围", "company·任务"]
    assert len(RenderProgress(frame).splitlines()) == 3


def test_two_concurrent_frames_do_not_interleave_writes_or_flushes() -> None:
    class ConcurrentStream(StringIO):
        def __init__(self) -> None:
            super().__init__()
            self.events: list[tuple[str, str]] = []
            self.lock = Lock()
            self.second_flushed = Event()
            self.calls = 0

        def write(self, value: str) -> int:
            with self.lock:
                self.calls += 1
                first = self.calls == 1
                self.events.append(("write", value))
            if first:
                # Give a second caller a chance to expose a missing terminal lock.
                self.second_flushed.wait(0.05)
            return super().write(value)

        def flush(self) -> None:
            with self.lock:
                self.events.append(("flush", ""))
                if self.calls == 2:
                    self.second_flushed.set()
            super().flush()

    stream = ConcurrentStream()
    terminal = TerminalDownloadProgress(stream)
    ready = Barrier(2)

    def emit(marker: str) -> None:
        ready.wait(timeout=5)
        terminal(WithProgressTime(_frame(marker), 5.0, 5.0))

    with ThreadPoolExecutor(max_workers=2) as workers:
        jobs = (workers.submit(emit, "AAA"), workers.submit(emit, "BBB"))
        for job in jobs:
            job.result(timeout=5)
    assert [kind for kind, _ in stream.events] == ["write", "flush", "write", "flush"]
    chunks = [value for kind, value in stream.events if kind == "write"]
    assert all(len(chunk.splitlines()) == 3 for chunk in chunks)
    assert {"AAA" if "AAA" in chunk else "BBB" for chunk in chunks} == {"AAA", "BBB"}
    assert all(not ("AAA" in chunk and "BBB" in chunk) for chunk in chunks)
    assert stream.getvalue() == "".join(chunks)


def test_row_only_change_refreshes_the_generic_heartbeat_fact_age() -> None:
    clock = [0.0]
    messages: list[ProgressMessage] = []
    progress = SyncProgress(messages.append, lambda: clock[0])
    original = _frame("主行不变")
    progress(original)
    clock[0] = 2.0
    changed = replace(original, rows=(original.rows[0], ProgressRow("任务", (ProgressField("OCR已处理3/12页"),))))
    progress(changed)
    clock[0] = 7.0
    progress.heartbeat()
    text = _frame_text(messages[-1])
    assert "距该阶段事实更新 00:00:05" in text
    assert "距该阶段事实更新 00:00:07" not in text
    assert "OCR已处理3/12页" in text
