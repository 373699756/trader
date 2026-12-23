"""Runtime-owned reusable HTTP processes; cancelled attempts are killed and reaped."""

from __future__ import annotations

import multiprocessing
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from multiprocessing.process import BaseProcess

from trader.infra.http_contracts import HttpCancelled, HttpError, HttpRequest, HttpResponse, HttpTimeout, HttpTransport
from trader.infra.http_ipc_codec import ReceiveHttpOutcome, ReceiveHttpRequest, SendHttpOutcome, SendHttpRequest
from trader.infra.shutdown import ShutdownDeadline, ShutdownStep


@dataclass(frozen=True)
class _HttpOutcome:
    response: HttpResponse | None
    failure: str = ""


def _serve(connection: socket.socket, transport_factory: Callable[[], HttpTransport]) -> None:
    try:
        with transport_factory() as transport:
            while True:
                request = ReceiveHttpRequest(connection)
                try:
                    outcome = _HttpOutcome(transport.execute(request))
                except HttpTimeout:
                    outcome = _HttpOutcome(None, "timeout")
                except HttpError:
                    outcome = _HttpOutcome(None, "transport")
                SendHttpOutcome(connection, outcome.response, outcome.failure)
    except (EOFError, OSError, ValueError, KeyError, TypeError):
        return
    finally:
        connection.close()


@dataclass(eq=False)
class _Worker:
    connection: socket.socket
    process: BaseProcess

    def dispose(self, deadline: ShutdownDeadline | None) -> None:
        def remaining(limit: float) -> float:
            return limit if deadline is None else min(limit, deadline.remaining_seconds())

        self.connection.close()
        if self.process.pid is None:
            return
        if self.process.is_alive():
            self.process.terminate()
        self.process.join(timeout=remaining(0.2))
        if self.process.is_alive():
            self.process.kill()
            self.process.join(timeout=remaining(1.0))
        if self.process.is_alive():
            raise TimeoutError("http_worker_still_running")
        self.process.close()


class IsolatedHttpExecutor:
    """Bound concurrency, reuse healthy connections, and discard timed-out workers."""

    def __init__(self, *, worker_count: int, transport_factory: Callable[[], HttpTransport]) -> None:
        if worker_count < 1:
            raise ValueError("http_worker_count_invalid")
        self._capacity = worker_count
        self._transport_factory = transport_factory
        self._condition = threading.Condition()
        self._idle: list[_Worker] = []
        self._pending: set[_Worker] = set()
        self._draining = False
        self._stoppers = 0
        self._queued = 0
        self._cleanup_failures = 0
        self._last_failure = ""
        self._stop_deadline: ShutdownDeadline | None = None
        self._inflight = 0
        self._running = False

    def start(self) -> bool:
        with self._condition:
            if self._running:
                return False
            if self._inflight or self._idle or self._pending or self._queued or self._stoppers:
                raise RuntimeError("http_workers_still_stopping")
            self._stop_deadline = None
            self._cleanup_failures = 0
            self._last_failure = ""
            self._running = True
            return True

    def _check(self, request: HttpRequest, deadline: float) -> float:
        if not self._running or (request.cancel_requested is not None and request.cancel_requested()):
            raise HttpCancelled("http_cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HttpTimeout("http_deadline_exceeded")
        return remaining

    def _acquire(self, request: HttpRequest, deadline: float) -> tuple[_Worker | None, bool]:
        with self._condition:
            while True:
                remaining = self._check(request, deadline)
                if self._inflight < self._capacity:
                    self._inflight += 1
                    if self._inflight + len(self._pending) > self._capacity:
                        return self._pending.pop(), True
                    return (self._idle.pop() if self._idle else None), False
                self._queued += 1
                try:
                    self._condition.wait(min(0.05, remaining))
                finally:
                    self._queued -= 1
                    if not self._running:
                        self._condition.notify_all()

    def _dispose(self, worker: _Worker, deadline: ShutdownDeadline | None) -> bool:
        try:
            worker.dispose(deadline)
        except (OSError, ValueError) as exc:
            with self._condition:
                self._cleanup_failures += 1
                self._last_failure = type(exc).__name__
            return False
        return True

    def _new_worker(self) -> tuple[_Worker, socket.socket]:
        context = multiprocessing.get_context("spawn")
        parent, child = socket.socketpair()
        try:
            process = context.Process(target=_serve, args=(child, self._transport_factory), daemon=True)
            return _Worker(parent, process), child
        except BaseException:
            parent.close()
            child.close()
            raise

    def execute(self, request: HttpRequest) -> HttpResponse:
        deadline = time.monotonic() + request.timeout_seconds
        if request.deadline is not None:
            deadline = min(deadline, request.deadline)
        worker, retry_cleanup = self._acquire(request, deadline)
        reusable = False
        try:
            if retry_cleanup and worker is not None:
                # Reclaim the reserved slot once, without sending this request to a failed worker.
                if not self._dispose(worker, ShutdownDeadline.start(deadline - time.monotonic())):
                    raise HttpError("http_worker_cleanup_pending")
                worker = None
                retry_cleanup = False
                self._check(request, deadline)
            if worker is None:
                worker, child = self._new_worker()
                with child:
                    worker.process.start()
            self._check(request, deadline)
            def check() -> float:
                return self._check(request, deadline)

            SendHttpRequest(worker.connection, replace(request, deadline=deadline, cancel_requested=None), check)
            response, failure = ReceiveHttpOutcome(worker.connection, request.max_response_bytes, check)
            check()
            if failure == "timeout":
                raise HttpTimeout("http_timeout")
            if response is None:
                raise HttpError("http_transport_failed")
            reusable = True
            return response
        except HttpError:
            raise
        except (EOFError, OSError, ValueError, KeyError) as exc:
            raise HttpError("http_worker_failed") from exc
        finally:
            with self._condition:
                if worker is not None and reusable and self._running:
                    self._idle.append(worker)
                    worker = None
                shutdown = self._stop_deadline
            try:
                if worker is not None and not retry_cleanup and self._dispose(worker, shutdown):
                    worker = None
            finally:
                with self._condition:
                    # Failed cleanup still owns a slot, but no request remains to finish it.
                    if worker is not None:
                        self._pending.add(worker)
                    self._inflight -= 1
                    self._condition.notify_all()

    def stop(self, *, wait: bool = True, deadline: ShutdownDeadline | None = None) -> ShutdownStep:
        shared = deadline or ShutdownDeadline.start(5.0)
        with self._condition:
            self._running = False
            self._stop_deadline = shared
            self._condition.notify_all()
            if not wait:
                return self._stop_report(shared)
            self._stoppers += 1
        try:
            self._drain(shared)
        finally:
            with self._condition:
                self._stoppers -= 1
                report = self._stop_report(shared)
        return report

    def _drain(self, deadline: ShutdownDeadline) -> None:
        with self._condition:
            while (self._inflight or self._queued or self._draining) and not deadline.expired:
                self._condition.wait(min(0.05, deadline.remaining_seconds()))
            if self._draining or not (self._idle or self._pending):
                return
            self._draining = True
            self._pending.update(self._idle)
            self._idle.clear()
            workers = tuple(self._pending)
        try:
            for worker in workers:
                if self._dispose(worker, deadline):
                    with self._condition:
                        self._pending.remove(worker)
        finally:
            with self._condition:
                self._draining = False
                self._condition.notify_all()

    def _stop_report(self, deadline: ShutdownDeadline) -> ShutdownStep:
        completed = not (self._inflight or self._queued or self._idle or self._pending or self._draining)
        detail = (
            f"active={self._inflight},queued={self._queued},idle={len(self._idle)},pending={len(self._pending)}"
        )
        if self._cleanup_failures:
            detail += f",cleanup_failures={self._cleanup_failures},last={self._last_failure}"
        return ShutdownStep("isolated_http", completed, not completed and deadline.expired, detail=detail)


__all__ = ["IsolatedHttpExecutor"]
