"""Use real subprocesses to prove that even an uncooperative driver is reaped."""

import multiprocessing
import os
import threading
import time
from multiprocessing.process import BaseProcess
from pathlib import Path

import pytest

from trader.infra.http_contracts import HttpCancelled, HttpError, HttpRequest, HttpResponse, HttpTimeout
from trader.infra.http_transport import RequestsHttpTransport
from trader.infra.isolated_http import IsolatedHttpExecutor
from trader.infra.shutdown import ShutdownDeadline


class _BlockedTransport(RequestsHttpTransport):
    def execute(self, request: HttpRequest) -> HttpResponse:
        Path(request.url).write_text("entered", encoding="utf-8")
        time.sleep(30)
        return HttpResponse(200, b"late")


class _ReusableTransport(RequestsHttpTransport):
    def __init__(self) -> None:
        super().__init__()
        self.requests = 0

    def execute(self, request: HttpRequest) -> HttpResponse:
        self.requests += 1
        if request.url == "block":
            time.sleep(30)
        return HttpResponse(200, f"{os.getpid()}:{self.requests}".encode())


class _EchoTransport(RequestsHttpTransport):
    def execute(self, request: HttpRequest) -> HttpResponse:
        assert request.method == "POST"
        return HttpResponse(201, request.body or b"", request.headers, "latin-1")


def test_wire_round_trip_preserves_binary_body_headers_and_response_limit() -> None:
    before = {process.pid for process in multiprocessing.active_children()}
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_EchoTransport)
    executor.start()
    content = bytes(range(256)) * 4096
    try:
        response = executor.execute(HttpRequest("POST", "fixture", 3, headers=(("x-fixture", "中文"),), body=content))
        assert response == HttpResponse(201, content, (("x-fixture", "中文"),), "latin-1")
        with pytest.raises(HttpError):
            executor.execute(HttpRequest("POST", "fixture", 3, body=content, max_response_bytes=1024))
    finally:
        assert executor.stop().completed
    assert {process.pid for process in multiprocessing.active_children()} == before


def test_healthy_requests_reuse_process_and_transport_but_timeout_replaces_worker() -> None:
    before = {process.pid for process in multiprocessing.active_children()}
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_ReusableTransport)
    executor.start()
    try:
        first = executor.execute(HttpRequest("GET", "first", 3)).content.decode().split(":")
        second = executor.execute(HttpRequest("GET", "second", 3)).content.decode().split(":")
        assert first[0] == second[0]
        assert (first[1], second[1]) == ("1", "2")
        with pytest.raises(HttpTimeout):
            executor.execute(HttpRequest("GET", "block", 0.1))
        third = executor.execute(HttpRequest("GET", "third", 3)).content.decode().split(":")
        assert third[0] != first[0]
        assert third[1] == "1"
    finally:
        assert executor.stop().completed
    assert {process.pid for process in multiprocessing.active_children()} == before


@pytest.mark.parametrize("idle", (False, True))
def test_failed_worker_close_keeps_its_slot_until_shutdown_can_retry(
    monkeypatch: pytest.MonkeyPatch, idle: bool,
) -> None:
    before = {process.pid for process in multiprocessing.active_children()}
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_ReusableTransport)
    executor.start()
    attempts: list[int | None] = []

    def fail_close(process: BaseProcess) -> None:
        attempts.append(process.pid)
        raise ValueError("private cleanup details")

    try:
        pid = int(executor.execute(HttpRequest("GET", "ready", 3)).content.split(b":")[0])
        with monkeypatch.context() as patch:
            patch.setattr(BaseProcess, "close", fail_close)
            if not idle:
                with pytest.raises(HttpTimeout):
                    executor.execute(HttpRequest("GET", "block", 0.1))
                with pytest.raises(HttpError, match="http_worker_cleanup_pending"):
                    executor.execute(HttpRequest("GET", "queued", 0.1))
                assert attempts == [pid, pid]
            assert not executor.stop(wait=False).completed
            report = executor.stop(deadline=ShutdownDeadline.start(1))
            assert not report.completed and not report.timed_out
            assert "active=0" in report.detail and "pending=1" in report.detail
            assert "ValueError" in report.detail and "private" not in report.detail
            assert attempts == [pid] * (1 if idle else 3)
            with pytest.raises(RuntimeError, match="http_workers_still_stopping"):
                executor.start()
        recovered = executor.stop()
        assert recovered.completed and "ValueError" in recovered.detail
        assert executor.start()
        assert executor.execute(HttpRequest("GET", "fresh", 3)).content.endswith(b":1")
    finally:
        final = executor.stop()
        assert final.completed and "ValueError" not in final.detail
    assert {process.pid for process in multiprocessing.active_children()} == before


def test_next_request_reaps_worker_after_transient_close_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_ReusableTransport)
    executor.start()
    close = BaseProcess.close
    attempts: list[int | None] = []

    def close_after_retry(process: BaseProcess) -> None:
        attempts.append(process.pid)
        if len(attempts) == 1:
            raise OSError("controlled close failure")
        close(process)

    try:
        pid = int(executor.execute(HttpRequest("GET", "ready", 3)).content.split(b":")[0])
        monkeypatch.setattr(BaseProcess, "close", close_after_retry)
        with pytest.raises(HttpTimeout):
            executor.execute(HttpRequest("GET", "block", 0.1))
        response = executor.execute(HttpRequest("GET", "replacement", 3))
        assert attempts == [pid, pid]
        assert response.content.endswith(b":1")
    finally:
        report = executor.stop()
        assert report.completed
    assert "cleanup_failures=1,last=OSError" in report.detail


def test_idle_worker_join_uses_only_remaining_shutdown_time(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_ReusableTransport)
    executor.start()
    waits: list[float | None] = []
    join = BaseProcess.join

    def record_join(process: BaseProcess, timeout: float | None = None) -> None:
        waits.append(timeout)
        join(process, timeout)

    try:
        executor.execute(HttpRequest("GET", "ready", 3))
        with monkeypatch.context() as patch:
            patch.setattr(BaseProcess, "join", record_join)
            report = executor.stop(deadline=ShutdownDeadline.start(0))
        assert waits and all(wait == 0 for wait in waits)
        assert report.completed or report.timed_out
    finally:
        assert executor.stop().completed


def test_capacity_wait_uses_request_deadline_and_stop_reaps_running_worker(tmp_path: Path) -> None:
    before = {process.pid for process in multiprocessing.active_children()}
    marker = tmp_path / "entered"
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_BlockedTransport)
    executor.start()
    failures: list[HttpCancelled] = []
    waiting = threading.Event()

    def observe_waiter() -> bool:
        waiting.set()
        return False

    def run(request: HttpRequest) -> None:
        try:
            executor.execute(request)
        except HttpCancelled as exc:
            failures.append(exc)

    thread = threading.Thread(target=run, args=(HttpRequest("GET", str(marker), 10),))
    queued = threading.Thread(
        target=run, args=(HttpRequest("GET", str(tmp_path / "queued"), 10, cancel_requested=observe_waiter),),
    )
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        with pytest.raises(HttpTimeout):
            executor.execute(HttpRequest("GET", "queued", 0.1))
        queued.start()
        assert waiting.wait(1)
        assert "queued=1" in executor.stop(wait=False).detail
        assert executor.stop().completed
    finally:
        executor.stop()
        thread.join(timeout=3)
        if queued.ident is not None:
            queued.join(timeout=3)
    assert not thread.is_alive() and not queued.is_alive()
    assert len(failures) == 2
    assert not (tmp_path / "queued").exists()
    assert {process.pid for process in multiprocessing.active_children()} == before


@pytest.mark.parametrize("cancel", [False, True])
def test_uncooperative_http_is_terminated_and_reaped(cancel: bool, tmp_path: Path) -> None:
    before = {process.pid for process in multiprocessing.active_children()}
    cancelled = threading.Event()
    marker = tmp_path / "http-entered"

    def cancel_after_entry() -> None:
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            cancelled.wait(0.01)
        cancelled.set()

    timer = threading.Thread(target=cancel_after_entry)
    if cancel:
        timer.start()
    started = time.monotonic()
    executor = IsolatedHttpExecutor(worker_count=1, transport_factory=_BlockedTransport)
    executor.start()
    try:
        with pytest.raises(HttpCancelled if cancel else HttpTimeout):
            executor.execute(
                HttpRequest("GET", str(marker), 10 if cancel else 1.0, cancel_requested=cancelled.is_set),
            )
    finally:
        executor.stop()
        if cancel:
            timer.join()
    assert time.monotonic() - started < 2
    assert marker.read_text(encoding="utf-8") == "entered"
    assert {process.pid for process in multiprocessing.active_children()} == before
