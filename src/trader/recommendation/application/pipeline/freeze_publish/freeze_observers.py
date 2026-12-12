"""Bounded asynchronous delivery of generic freeze events."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, Protocol, TypeAlias, TypeVar

from trader.infra.shutdown import ShutdownDeadline, ShutdownStep

_ObservationT = TypeVar("_ObservationT", contravariant=True)
FreezeEventConsumer: TypeAlias = Callable[[_ObservationT], None]


@dataclass(frozen=True)
class FreezeObserverStatus:
    capacity: int
    accepting: bool
    thread_alive: bool
    running: bool
    depth: int
    accepted_count: int
    rejected_count: int
    completed_count: int
    consumer_failure_count: int
    last_error_code: str


class FreezeObserverPort(Protocol[_ObservationT]):
    def offer(self, observation: _ObservationT) -> bool: ...


class FreezeObserverRuntimePort(FreezeObserverPort[_ObservationT], Protocol):
    def start(self) -> bool: ...

    def close(self) -> None: ...

    def stop(self, *, deadline: ShutdownDeadline) -> ShutdownStep: ...

    def wait_idle(self, timeout_seconds: float) -> bool: ...

    def status(self) -> FreezeObserverStatus: ...


class AsyncFreezeObserver(Generic[_ObservationT]):
    """Keeps research consumers outside publication and freeze capacity."""

    def __init__(
        self,
        consumers: tuple[FreezeEventConsumer[_ObservationT], ...],
        *,
        capacity: int,
        thread_name: str = "trader-observer",
        prepare: Callable[[_ObservationT], _ObservationT] | None = None,
    ) -> None:
        if capacity < 1:
            raise ValueError("freeze observer capacity must be positive")
        self._prepare = prepare
        self._consumers = tuple(consumers)
        self._capacity = capacity
        self._thread_name = thread_name
        self._condition = threading.Condition(threading.RLock())
        self._queue: deque[_ObservationT] = deque()
        self._thread: threading.Thread | None = None
        self._accepting = False
        self._running = False
        self._accepted_count = 0
        self._rejected_count = 0
        self._completed_count = 0
        self._consumer_failure_count = 0
        self._last_error_code = ""

    def start(self) -> bool:
        with self._condition:
            if self._thread is not None and self._thread.is_alive():
                return False
            if self._thread is not None or self._accepting:
                raise RuntimeError("freeze observer cannot restart after stop")
            self._accepting = True
            thread = threading.Thread(target=self._run, name=self._thread_name, daemon=False)
            self._thread = thread
            try:
                thread.start()
            except BaseException:
                self._accepting = False
                self._thread = None
                raise
            return True

    def offer(self, observation: _ObservationT) -> bool:
        with self._condition:
            if not self._accepting or len(self._queue) >= self._capacity:
                self._rejected_count += 1
                return False
            self._queue.append(observation)
            self._accepted_count += 1
            self._condition.notify_all()
            return True

    def close(self) -> None:
        with self._condition:
            self._accepting = False
            self._condition.notify_all()

    def stop(self, *, deadline: ShutdownDeadline) -> ShutdownStep:
        self.close()
        with self._condition:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(deadline.remaining_seconds())
        alive = thread is not None and thread.is_alive()
        return ShutdownStep(
            name=self._thread_name,
            completed=not alive,
            timed_out=alive and deadline.expired,
            detail="freeze observer remains active at shutdown deadline" if alive else "",
        )

    def wait_idle(self, timeout_seconds: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        with self._condition:
            while self._running or self._queue:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._condition.wait(remaining)
            return True

    def status(self) -> FreezeObserverStatus:
        with self._condition:
            thread = self._thread
            return FreezeObserverStatus(
                capacity=self._capacity,
                accepting=self._accepting,
                thread_alive=bool(thread is not None and thread.is_alive()),
                running=self._running,
                depth=len(self._queue),
                accepted_count=self._accepted_count,
                rejected_count=self._rejected_count,
                completed_count=self._completed_count,
                consumer_failure_count=self._consumer_failure_count,
                last_error_code=self._last_error_code,
            )

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._queue and self._accepting:
                    self._condition.wait()
                if not self._queue:
                    return
                event = self._queue.popleft()
                self._running = True
            consumer_failed = False
            consumers = self._consumers
            if self._prepare is not None:
                try:
                    event = self._prepare(event)
                except Exception as exc:
                    consumer_failed = True
                    consumers = ()
                    with self._condition:
                        self._consumer_failure_count += 1
                        self._last_error_code = type(exc).__name__
            for consumer in consumers:
                try:
                    consumer(event)
                except Exception as exc:
                    consumer_failed = True
                    with self._condition:
                        self._consumer_failure_count += 1
                        self._last_error_code = type(exc).__name__
            # A completed observation must not remain reachable while the worker waits.
            del event
            with self._condition:
                if not consumer_failed:
                    self._last_error_code = ""
                self._running = False
                self._completed_count += 1
                self._condition.notify_all()


__all__ = [
    "AsyncFreezeObserver",
    "FreezeEventConsumer",
    "FreezeObserverPort",
    "FreezeObserverRuntimePort",
    "FreezeObserverStatus",
]
