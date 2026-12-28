"""Single-process BaoStock session for zero-argument history synchronization."""

from __future__ import annotations

import os
import platform
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from math import isfinite
from multiprocessing import get_context
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
from typing import Literal, cast
from threading import RLock
from trader.infra.process_lock import ProcessLock
from trader.download.application.download_failure import DownloadFailurePort
from trader.download.domain.download_failure import DownloadFailureContext
from trader.download.infra.history_sync_failure import (
    BuildHistoryFailureEvidence,
    HistoryFailureEvidence,
    HistoryRemoteFailureError,
)

from trader.download.domain.baostock_daily import (
    BaoStockCalendar,
    BaoStockCodeDownload,
    BaoStockDailySpec,
)
from trader.download.domain.history_supplier_failure import BAOSTOCK_BLACKLIST_REASONS
from trader.download.domain.security_master import ListedSecurity
from trader.download.domain.history_sync import (
    BAOSTOCK_PREPARATION_INTERVAL_SECONDS,
    HistorySupplierContext,
    HistorySyncConfiguration,
    HistorySyncProgress,
    HistorySyncProgressPort,
    HistorySyncProgressStage,
)
from trader.download.infra.baostock_gateway import BaoStockRowGateway, BaoStockRowResult
from trader.download.infra.baostock_session import (
    BaostockDependencyVersions,
    BaoStockQueryLimiter,
    BaoStockSessionSdkPort,
    LoadBaostockSdk,
    LoginBaostock,
    LogoutBaostock,
)


@dataclass(frozen=True)
class _LoadContext:
    as_of: date
    sessions: int
    universe: tuple[ListedSecurity, ...]


@dataclass(frozen=True)
class _FetchCode:
    security: ListedSecurity
    dates: tuple[date, ...]
    raw_only: bool = False


@dataclass(frozen=True)
class _Stop:
    pass


@dataclass(frozen=True)
class _Activity:
    stage: HistorySyncProgressStage
    state: Literal["started", "returned"]
    current_item: str | None = None


@dataclass(frozen=True)
class _Attempt:
    number: int
    total: int


@dataclass(frozen=True)
class BaoStockRequestPolicy:
    timeout_seconds: float
    retries: int

    def __post_init__(self) -> None:
        if not isfinite(self.timeout_seconds) or self.timeout_seconds <= 0 or not 0 <= self.retries <= 3:
            raise ValueError("BaoStock request policy is invalid")


@dataclass(frozen=True)
class _RequestState:
    stage: HistorySyncProgressStage
    current_item: str | None
    call_started_at: float
    deadline: float = 0.0
    next_heartbeat: float = 0.0
    worker_ready: bool = False


@dataclass(frozen=True)
class _AttemptResult:
    response: _Response | None
    state: _RequestState
    failure_reason: str | None
    failure: BaseException | None = None


@dataclass(frozen=True)
class _Ready:
    failure_reason: str | None = None
    failure_evidence: HistoryFailureEvidence | None = None

    def __post_init__(self) -> None:
        if (self.failure_reason is None) != (self.failure_evidence is None):
            raise ValueError("supplier_failure_evidence_required")


@dataclass(frozen=True)
class _Response:
    context: HistorySupplierContext | None = None
    download: BaoStockCodeDownload | None = None
    failure_reason: str | None = None
    restart_session: bool = False
    failure_evidence: HistoryFailureEvidence | None = None

    def __post_init__(self) -> None:
        if (self.failure_reason is None) != (self.failure_evidence is None):
            raise ValueError("supplier_failure_evidence_required")


class _RateLimitedSdk:
    def __init__(
        self,
        sdk: BaoStockSessionSdkPort,
        activity: Callable[[HistorySyncProgressStage, Literal["started", "returned"], str | None], None],
        interval_seconds: float,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.__version__ = sdk.__version__
        self._sdk = sdk
        self._activity = activity
        self._interval_seconds = interval_seconds
        self._limiter = BaoStockQueryLimiter(monotonic=monotonic, sleep=sleep, after_login=True)

    def query_trade_dates(self, *, start_date: str, end_date: str) -> BaoStockRowResult:
        return self._call(
            "supplier_calendar",
            f"{start_date}:{end_date}",
            lambda: self._sdk.query_trade_dates(start_date=start_date, end_date=end_date),
        )

    def query_stock_basic(self) -> BaoStockRowResult:
        return self._call("supplier_universe", None, self._sdk.query_stock_basic)

    def query_history_k_data_plus(  # noqa: PLR0913
        self,
        code: str,
        fields: str,
        start_date: str,
        end_date: str,
        *,
        frequency: str,
        adjustflag: str,
    ) -> BaoStockRowResult:
        stage: HistorySyncProgressStage = "supplier_daily_raw" if adjustflag == "3" else "supplier_daily_qfq"
        return self._call(
            stage,
            code,
            lambda: self._sdk.query_history_k_data_plus(
                code,
                fields,
                start_date,
                end_date,
                frequency=frequency,
                adjustflag=adjustflag,
            ),
        )

    def _call(
        self,
        stage: HistorySyncProgressStage,
        current_item: str | None,
        call: Callable[[], BaoStockRowResult],
    ) -> BaoStockRowResult:
        interval = self._interval_seconds
        if stage not in ("supplier_daily_raw", "supplier_daily_qfq"):
            interval = max(interval, BAOSTOCK_PREPARATION_INTERVAL_SECONDS)
        return self._limiter.query(call, interval, lambda state: self._activity(stage, state, current_item))


class BaoStockHistorySupplier:
    """Own one long-lived SDK child with bounded calls and retries."""

    def __init__(  # noqa: PLR0913 - explicit clock, cancellation and independent price deadline
        self,
        configuration: HistorySyncConfiguration,
        *,
        progress: HistorySyncProgressPort | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        cancel_requested: Callable[[], bool] = lambda: False,
        price_policy: BaoStockRequestPolicy | None = None,
        price_total_seconds: float | None = None,
        vendor_lock: ProcessLock | None = None,
        failures: DownloadFailurePort | None = None,
    ) -> None:
        settings = configuration
        self._context_policy = BaoStockRequestPolicy(settings.supplier_timeout_seconds, settings.supplier_retries)
        self._price_policy = price_policy or self._context_policy
        if price_total_seconds is not None and (not isfinite(price_total_seconds) or price_total_seconds <= 0):
            raise ValueError("BaoStock price total deadline is invalid")
        self._price_total_seconds = price_total_seconds
        self._request_deadline = float("inf")
        if settings.progress_heartbeat_seconds > self._price_policy.timeout_seconds:
            raise ValueError("BaoStock price request policy is invalid")
        self._query_interval_seconds = settings.query_interval_seconds
        self._cancellation_grace_seconds = settings.cancellation_grace_seconds
        self._heartbeat_interval_seconds = settings.progress_heartbeat_seconds
        self._progress = progress
        self._monotonic = monotonic
        self._sleep = sleep
        self._cancel_requested = cancel_requested
        self._process: BaseProcess | None = None
        self._connection: Connection | None = None
        self._vendor_lock = vendor_lock
        self._serial = RLock()
        self._failures = failures

    def __enter__(self) -> BaoStockHistorySupplier:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def load_context(
        self,
        as_of: date,
        sessions: int,
        *,
        universe: tuple[ListedSecurity, ...],
    ) -> HistorySupplierContext:
        response = self._request(_LoadContext(as_of, sessions, universe))
        if response.context is None:
            raise RuntimeError(response.failure_reason or "supplier_context_failed")
        return response.context

    def fetch_code(self, security: ListedSecurity, dates: tuple[date, ...]) -> BaoStockCodeDownload:
        response = self._request(_FetchCode(security, dates))
        if response.download is None:
            raise RuntimeError(response.failure_reason or "supplier_query_failed")
        return response.download

    def fetch_raw_code(self, security: ListedSecurity, dates: tuple[date, ...]) -> BaoStockCodeDownload:
        response = self._request(_FetchCode(security, dates, raw_only=True))
        if response.download is None:
            raise RuntimeError(response.failure_reason or "supplier_query_failed")
        return response.download

    def close(self) -> None:
        process = self._process
        connection = self._connection
        self._process = None
        self._connection = None
        if connection is not None:
            if process is not None and process.is_alive():
                try:
                    connection.send(_Stop())
                    remaining = max(0.0, self._request_deadline - self._monotonic())
                    process.join(timeout=min(self._cancellation_grace_seconds, remaining))
                except (BrokenPipeError, OSError):
                    pass
            connection.close()
        if process is not None:
            _terminate(process)
        if self._vendor_lock is not None:
            self._vendor_lock.release()

    def _request(self, command: _LoadContext | _FetchCode) -> _Response:
        with self._serial:
            return self._serial_request(command)

    def _serial_request(self, command: _LoadContext | _FetchCode) -> _Response:
        price_request = isinstance(command, _FetchCode)
        policy = self._price_policy if price_request else self._context_policy
        failure = "supplier_process_failed"
        max_attempts = policy.retries + 1
        initial_stage, initial_item = _command_progress(command)
        last_failure: BaseException | None = None
        for attempt_number in range(1, max_attempts + 1):
            if self._cancel_requested():
                raise RuntimeError("supplier_cancelled")
            # Each attempt bounds the complete price window, including login,
            # raw/qfq and pagination. Retry waits are outside this deadline.
            self._request_deadline = (
                self._monotonic() + self._price_total_seconds
                if price_request and self._price_total_seconds is not None
                else float("inf")
            )
            attempt = _Attempt(attempt_number, max_attempts)
            result = self._request_once(
                command,
                _RequestState(initial_stage, initial_item, self._monotonic()),
                attempt,
                policy.timeout_seconds,
            )
            if result.response is not None and not result.failure_reason and self._monotonic() >= self._request_deadline:
                result = replace(
                    result, response=None, failure_reason="supplier_price_total_timeout",
                    failure=RuntimeError("supplier_price_total_timeout"),
                )
            state = result.state
            failure = result.failure_reason or ""
            if result.response is not None and not failure:
                self._publish(state.stage, "completed", attempt, state.current_item, self._elapsed(state))
                return result.response
            last_failure = result.failure
            if last_failure is None and result.response is not None and result.response.failure_evidence is not None:
                last_failure = HistoryRemoteFailureError(failure, result.response.failure_evidence)
            if last_failure is None:
                last_failure = RuntimeError(failure)
            if self._failures is not None:
                self._failures(DownloadFailureContext(
                    state.stage, code=command.security.code if isinstance(command, _FetchCode) else "",
                    supplier="baostock", attempt=attempt.number, maximum_attempts=attempt.total,
                    elapsed_seconds=self._elapsed(state), timeout_seconds=(
                        self._context_policy.timeout_seconds if state.stage == "supplier_login" else policy.timeout_seconds
                    ),
                    window_start=command.dates[0] if isinstance(command, _FetchCode) else None,
                    window_end=command.dates[-1] if isinstance(command, _FetchCode) else None,
                ), last_failure)
            self._publish_failure(
                state.stage,
                attempt,
                state.current_item,
                self._elapsed(state),
                failure,
            )
            if failure in BAOSTOCK_BLACKLIST_REASONS:
                self.close()
                break
            if result.response is None or result.response.restart_session or attempt.number < attempt.total:
                self.close()
            if failure == "supplier_cancelled" or failure == "supplier_login_timeout" and not price_request:
                break
            if attempt.number < attempt.total:
                next_attempt = _Attempt(attempt.number + 1, attempt.total)
                delay = 15.0 * 2 ** (attempt.number - 1) if price_request else None
                self._publish(
                    initial_stage if price_request else state.stage, "retrying", next_attempt,
                    initial_item if price_request else state.current_item, 0.0, retry_delay_seconds=delay,
                )
                if delay is not None:
                    self._wait_before_retry(delay)
        raise RuntimeError(failure) from last_failure

    def _wait_before_retry(self, seconds: float) -> None:
        deadline = self._monotonic() + seconds
        while True:
            if self._cancel_requested():
                raise RuntimeError("supplier_cancelled")
            remaining = deadline - self._monotonic()
            if remaining <= 0:
                return
            self._sleep(min(remaining, 0.1))

    def _request_once(
        self,
        command: _LoadContext | _FetchCode,
        state: _RequestState,
        attempt: _Attempt,
        timeout_seconds: float,
    ) -> _AttemptResult:
        try:
            self._start(attempt)
            state = replace(state, worker_ready=True)
            connection = self._require_connection()
            connection.send(command)
            started_at = self._monotonic()
            state = replace(
                state,
                call_started_at=started_at,
                deadline=started_at + timeout_seconds,
                next_heartbeat=started_at + self._heartbeat_interval_seconds,
            )
            self._publish(state.stage, "started", attempt, state.current_item, 0.0)
            while True:
                response, state = self._receive(connection, state, attempt)
                if response is None:
                    continue
                if isinstance(response, _Activity):
                    state = self._handle_activity(response, state, attempt, timeout_seconds)
                    continue
                if not isinstance(response, _Response):
                    raise RuntimeError("supplier_protocol_invalid")
                return _AttemptResult(response, state, response.failure_reason)
        except (EOFError, OSError, RuntimeError) as exc:
            if not state.worker_ready:
                state = replace(state, stage="supplier_login", current_item=None)
            return _AttemptResult(None, state, _failure_code(exc), exc)

    def _receive(
        self,
        connection: Connection,
        state: _RequestState,
        attempt: _Attempt,
    ) -> tuple[object | None, _RequestState]:
        now = self._monotonic()
        if self._cancel_requested():
            raise RuntimeError("supplier_cancelled")
        if now >= self._request_deadline:
            raise RuntimeError("supplier_price_total_timeout")
        remaining = min(state.deadline, self._request_deadline) - now
        if remaining <= 0:
            raise RuntimeError(f"{state.stage}_timeout")
        poll_seconds = min(remaining, max(0.0, state.next_heartbeat - now), 0.1)
        if connection.poll(poll_seconds):
            return cast(object, connection.recv()), state
        now = self._monotonic()
        if now >= state.next_heartbeat:
            self._publish(state.stage, "waiting", attempt, state.current_item, self._elapsed(state))
            state = replace(state, next_heartbeat=now + self._heartbeat_interval_seconds)
        return None, state

    def _handle_activity(
        self,
        activity: _Activity,
        state: _RequestState,
        attempt: _Attempt,
        timeout_seconds: float,
    ) -> _RequestState:
        now = self._monotonic()
        if activity.state == "started":
            state = replace(
                state,
                stage=activity.stage,
                current_item=activity.current_item,
                call_started_at=now,
                deadline=now + timeout_seconds,
            )
            self._publish(state.stage, "started", attempt, state.current_item, 0.0)
        else:
            state = replace(state, stage=activity.stage, current_item=activity.current_item)
            self._publish(state.stage, "waiting", attempt, state.current_item, self._elapsed(state))
        return replace(state, next_heartbeat=now + self._heartbeat_interval_seconds)

    def _elapsed(self, state: _RequestState) -> float:
        return max(0.0, self._monotonic() - state.call_started_at)

    def _start(self, attempt: _Attempt) -> None:
        if self._process is not None and self._process.is_alive() and self._connection is not None:
            return
        self.close()
        if self._vendor_lock is not None:
            self._vendor_lock.acquire()
        process_context = get_context("spawn")
        parent, child = process_context.Pipe()
        process = process_context.Process(
            target=_worker_main,
            args=(child, self._query_interval_seconds),
            daemon=True,
        )
        process.start()
        child.close()
        self._process = process
        self._connection = parent
        started_at = self._monotonic()
        deadline = min(started_at + self._context_policy.timeout_seconds, self._request_deadline)
        next_heartbeat = started_at + self._heartbeat_interval_seconds
        self._publish("supplier_login", "started", attempt, None, 0.0)
        while not parent.poll(min(0.1, max(0.0, min(deadline, next_heartbeat) - self._monotonic()))):
            if self._cancel_requested():
                self.close()
                raise RuntimeError("supplier_cancelled")
            now = self._monotonic()
            if now >= deadline:
                self.close()
                raise RuntimeError("supplier_login_timeout")
            if now >= next_heartbeat:
                self._publish("supplier_login", "waiting", attempt, None, now - started_at)
                next_heartbeat = now + self._heartbeat_interval_seconds
        response = parent.recv()
        if not isinstance(response, _Ready):
            self.close()
            raise RuntimeError("supplier_protocol_invalid")
        if response.failure_reason is not None:
            self.close()
            if response.failure_evidence is None:
                raise RuntimeError("supplier_protocol_invalid")
            raise HistoryRemoteFailureError(response.failure_reason, response.failure_evidence)
        self._publish(
            "supplier_login",
            "completed",
            attempt,
            None,
            self._monotonic() - started_at,
        )

    def _require_connection(self) -> Connection:
        if self._connection is None:
            raise RuntimeError("supplier_process_failed")
        return self._connection

    def _publish(
        self,
        stage: HistorySyncProgressStage,
        state: Literal["started", "waiting", "retrying", "completed", "failed"],
        attempt: _Attempt,
        current_item: str | None,
        call_elapsed_seconds: float,
        *,
        retry_delay_seconds: float | None = None,
    ) -> None:
        self._emit_progress(
            HistorySyncProgress(
                stage,
                state,
                1 if state == "completed" else 0,
                1,
                current_item=current_item,
                attempt=attempt.number,
                max_attempts=attempt.total,
                call_elapsed_seconds=max(0.0, call_elapsed_seconds),
                retry_delay_seconds=retry_delay_seconds,
                data_source="BaoStock",
            )
        )

    def _publish_failure(
        self,
        stage: HistorySyncProgressStage,
        attempt: _Attempt,
        current_item: str | None,
        call_elapsed_seconds: float,
        failure_reason: str,
    ) -> None:
        self._emit_progress(
            HistorySyncProgress(
                stage,
                "failed",
                0,
                1,
                current_item=current_item,
                attempt=attempt.number,
                max_attempts=attempt.total,
                call_elapsed_seconds=max(0.0, call_elapsed_seconds),
                failure_reason=failure_reason,
                data_source="BaoStock",
            )
        )

    def _emit_progress(self, progress: HistorySyncProgress) -> None:
        if self._progress is None:
            return
        try:
            self._progress.publish(progress)
        except OSError:
            pass


def _worker_main(connection: Connection, query_interval_seconds: float) -> None:
    _silence_vendor_output()
    logged_in = False
    try:
        sdk = LoadBaostockSdk()
        LoginBaostock(sdk)
        logged_in = True
        gateway = BaoStockRowGateway(
            _RateLimitedSdk(
                sdk,
                lambda stage, state, current_item: connection.send(_Activity(stage, state, current_item)),
                query_interval_seconds,
            ),
            python_version=platform.python_version(),
            dependency_versions=BaostockDependencyVersions(),
        )
        connection.send(_Ready())
        while True:
            command = connection.recv()
            if isinstance(command, _Stop):
                return
            try:
                if isinstance(command, _LoadContext):
                    requested = BaoStockDailySpec(sessions=command.sessions, source_cutoff=command.as_of)
                    calendar = gateway.fetch_calendar(requested)
                    connection.send(
                        _Response(
                            HistorySupplierContext(calendar, command.universe, gateway.source_versions())
                        )
                    )
                elif isinstance(command, _FetchCode):
                    calendar = BaoStockCalendar(command.dates)
                    spec = BaoStockDailySpec(sessions=len(command.dates), source_cutoff=command.dates[-1])
                    download = (
                        gateway.fetch_raw_code(spec, command.security, calendar)
                        if command.raw_only
                        else gateway.fetch_code_download(spec, command.security, calendar)
                    )
                    connection.send(_Response(download=download))
                else:
                    failure = RuntimeError("supplier_protocol_invalid")
                    connection.send(_Response(
                        failure_reason="supplier_protocol_invalid", failure_evidence=BuildHistoryFailureEvidence(failure),
                    ))
            except Exception as exc:
                failure_reason = _failure_code(exc)
                connection.send(
                    _Response(
                        failure_reason=failure_reason,
                        restart_session=failure_reason == "supplier_query_session_failed",
                        failure_evidence=BuildHistoryFailureEvidence(exc),
                    )
                )
    except Exception as exc:
        connection.send(_Ready(_failure_code(exc), BuildHistoryFailureEvidence(exc)))
    finally:
        if logged_in:
            LogoutBaostock(sdk)
        connection.close()


def _silence_vendor_output() -> None:
    descriptor = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(descriptor, 1)
        os.dup2(descriptor, 2)
    finally:
        os.close(descriptor)


def _failure_code(exc: BaseException) -> str:
    value = str(exc).strip()
    if isinstance(exc, ValueError) and value == "BaoStock code download facts do not match its daily batch":
        return "supplier_daily_facts_mismatch"
    return value if value and value.isascii() and len(value) <= 64 and value.replace("_", "").isalnum() else "supplier_failed"


def _command_progress(
    command: _LoadContext | _FetchCode,
) -> tuple[HistorySyncProgressStage, str | None]:
    if isinstance(command, _LoadContext):
        return "supplier_calendar", None
    return "supplier_daily_raw", command.security.code


def _terminate(process: BaseProcess) -> None:
    if process.is_alive():
        process.terminate()
    process.join(timeout=1.0)
    if process.is_alive() and hasattr(process, "kill"):
        process.kill()
        process.join(timeout=1.0)


__all__ = ["BaoStockHistorySupplier", "BaoStockRequestPolicy"]
