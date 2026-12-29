"""Bounded public name-history checks; unknown histories never qualify as never-ST."""

from __future__ import annotations

import html
import re
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, wait
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from trader.download.domain.history_reference import HistoryStEvidence
from trader.download.domain.history_sync import (
    HistoryStCheckFailure,
    HistoryStCheckProgress,
    HistoryStEligibilitySummary,
)
from trader.download.domain.security_eligibility import IsMissingNameHistory, IsStSecurityName
from trader.download.domain.security_master import ListedSecurity
from trader.download.infra.history_st_report import StCheckReport
from trader.download.infra.history_sync_failure import HistoryFailureDetail
from trader.download.infra.reference_index import SQLiteReferenceIndex
from trader.infra.http_contracts import (
    HttpCancelled,
    HttpConnectionError,
    HttpError,
    HttpStatusError,
    HttpTimeout,
    HttpTransport,
)
from trader.infra.workers import SubmitWithBackpressure, WorkerExecutor

_NAME_HISTORY = re.compile(r"证券简称更名历史[：:]\s*</td>\s*<td[^>]*>(.*?)</td>", re.S)
_CHECKPOINT_CODES = 64
_ATTEMPT_SECONDS = 15.0
_CONNECT_SECONDS = 4.0
_TOTAL_SECONDS = 30.0
_MAXIMUM_ATTEMPTS = 2
_RETRYABLE_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_FAILURES = frozenset(
    {"history_st_timeout", "history_st_connection_failed", *(f"http_{status}" for status in _RETRYABLE_STATUSES)}
)
_TRANSPORT_ERRORS = frozenset({
    "http_content_encoding_unsupported", "http_response_too_large", "http_compressed_body_invalid",
    "http_transport_failed", "http_transport_close_failed",
})


class _EmptyNameHistoryError(ValueError):
    """Only a decoded, present name-history cell can qualify for same-day reuse."""


@dataclass(frozen=True)
class _StCheckResult:
    evidence: HistoryStEvidence
    failure: HistoryStCheckFailure | None = None


class _StConcurrency:
    """Adjust new admissions only. Already running checks retain their own budgets."""

    def __init__(self, maximum: int) -> None:
        self.limit = self._maximum = maximum
        self._failed = self._healthy = 0

    def observe(self, accepted: int, failures: tuple[HistoryStCheckFailure, ...]) -> None:
        if not accepted:
            return
        # wait() returns an unordered set. A mixed completion cannot prove a streak.
        if len(failures) == accepted and all(item.attempts and item.reason in _TRANSIENT_FAILURES for item in failures):
            self._healthy = 0
            self._failed += accepted
            if self._failed >= 4:
                self.limit = max(1, self._maximum // 4, self.limit // 2)
                self._failed = 0
            return
        self._failed = 0
        if any(not item.is_empty_history for item in failures):
            self._healthy = 0
            return
        self._healthy += accepted
        if self._healthy >= 8:
            self.limit = min(self._maximum, self.limit + 1)
            self._healthy = 0


def ParseNameHistorySt(code: str, current_name: str, checked_on: date, text: str) -> HistoryStEvidence:
    match = _NAME_HISTORY.search(text)
    if match is None:
        raise ValueError("history_st_name_history_missing")
    names = unicodedata.normalize("NFKC", html.unescape(re.sub(r"<[^>]+>", " ", match[1]))).strip()
    current = unicodedata.normalize("NFKC", current_name).strip()
    if IsMissingNameHistory(names) or not current:
        raise _EmptyNameHistoryError("history_st_name_history_empty")
    return HistoryStEvidence(
        code,
        checked_on,
        "ever_st" if IsStSecurityName(f"{current} {names}") else "clear",
    )


class HistoryStNameSource:
    def __init__(  # noqa: PLR0913 - explicit supplier and cancellation boundaries
        self,
        index: SQLiteReferenceIndex,
        session_factory: Callable[[], AbstractContextManager[HttpTransport]],
        executor: WorkerExecutor,
        cancel_requested: Callable[[], bool],
        *,
        report: Callable[[HistoryStCheckProgress], None] | None,
        check_report_path: Path | None = None,
        batch_size: int = 8,
        monotonic: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        if batch_size < 1:
            raise ValueError("history ST worker batch size must be positive")
        self._index = index
        self._session_factory = session_factory
        self._executor = executor
        self._cancel_requested = cancel_requested
        self._observer = report
        self._check_report_path = check_report_path
        self._batch_size = batch_size
        self._monotonic, self._sleep = monotonic, sleeper
        self._observed: tuple[HistoryStEvidence, ...] = ()

    def _report(self, observation: HistoryStCheckProgress) -> None:
        if self._observer is not None:
            self._observer(observation)

    def fetch(self, universe: tuple[ListedSecurity, ...], as_of: date) -> tuple[HistoryStEvidence, ...]:
        self._check_cancel()
        self._observed = self._index.read_st()
        evidence = {item.code: item for item in self._observed}
        for security in universe:
            previous = evidence.get(security.code)
            if IsStSecurityName(security.name) and (previous is None or previous.status != "ever_st"):
                evidence[security.code] = HistoryStEvidence(security.code, as_of, "ever_st")
        if any(evidence.get(item.code) != item for item in self._observed) or len(evidence) != len(self._observed):
            self._write(evidence)
        total = len(universe)
        checks = StCheckReport(self._check_report_path, as_of)
        reused = checks.reuse_empty(universe, evidence)
        pending = tuple(
            security
            for security in universe
            if security.code not in reused and not (
                (old := evidence.get(security.code)) is not None
                and (old.status == "ever_st" or old.status == "clear" and old.checked_on == as_of)
            )
        )
        completed = total - len(pending)
        persisted = completed
        concurrency = _StConcurrency(self._batch_size)
        if pending:
            self._report(HistoryStCheckProgress(completed, persisted, total, request_limit=concurrency.limit))
        reported = completed
        dirty = 0
        next_security = 0
        futures: dict[Future[_StCheckResult], str] = {}
        try:
            while futures or next_security < len(pending):
                self._check_cancel()
                next_security = self._fill_checks(pending, next_security, futures, as_of, concurrency.limit)
                done, _remaining = wait(tuple(futures), timeout=0.1, return_when=FIRST_COMPLETED)
                self._check_cancel()
                accepted, failures = self._accept_checks(done, futures, evidence)
                checks.observe(failures)
                previous_limit = concurrency.limit
                if next_security < len(pending):
                    concurrency.observe(accepted, failures)
                completed += accepted
                dirty += accepted
                checkpoint = dirty >= _CHECKPOINT_CODES or completed == total and dirty > 0
                if checkpoint or failures or completed - reported >= self._batch_size or previous_limit != concurrency.limit:
                    self._report(HistoryStCheckProgress(
                        completed, persisted, total, failures=failures, request_limit=concurrency.limit,
                    ))
                    reported = completed
                if checkpoint:
                    self._write(evidence)
                    persisted = completed
                    dirty = 0
                    self._report(HistoryStCheckProgress(completed, persisted, total, request_limit=concurrency.limit))
        finally:
            for future in futures:
                future.cancel()
        self._write(evidence)
        saved = checks.save(universe, evidence, len(pending))
        self._check_cancel()
        self._report(HistoryStCheckProgress(
            completed, completed, total, self._summary(universe, evidence), cache_only=not pending,
            request_limit=concurrency.limit if pending else None,
            reused_empty_histories=checks.reused, check_report_unreadable=checks.unreadable, check_report_unsaved=not saved,
        ))
        codes = {item.code for item in universe}
        return tuple(item for code, item in sorted(evidence.items()) if code in codes)

    def _fill_checks(
        self,
        pending: tuple[ListedSecurity, ...],
        next_security: int,
        futures: dict[Future[_StCheckResult], str],
        as_of: date,
        request_limit: int,
    ) -> int:
        while len(futures) < request_limit and next_security < len(pending):
            security = pending[next_security]
            next_security += 1
            future = SubmitWithBackpressure(self._executor, self._fetch_code, security.code, security.name, as_of)
            futures[future] = security.code
        return next_security

    def _accept_checks(
        self,
        done: set[Future[_StCheckResult]],
        futures: dict[Future[_StCheckResult], str],
        evidence: dict[str, HistoryStEvidence],
    ) -> tuple[int, tuple[HistoryStCheckFailure, ...]]:
        failures = []
        for future in done:
            self._check_cancel()
            code = futures.pop(future)
            result = future.result()
            self._check_cancel()
            evidence[code] = result.evidence
            if result.failure is not None:
                failures.append(result.failure)
        return len(done), tuple(failures)

    def _write(self, evidence: dict[str, HistoryStEvidence]) -> None:
        self._check_cancel()
        merged = self._index.merge_st(tuple(sorted(evidence.values(), key=lambda item: item.code)), self._observed)
        self._check_cancel()
        self._observed = merged
        evidence.update((item.code, item) for item in merged)

    @staticmethod
    def _summary(
        universe: tuple[ListedSecurity, ...], evidence: dict[str, HistoryStEvidence]
    ) -> HistoryStEligibilitySummary:
        current = tuple(evidence[item.code] for item in universe)
        return HistoryStEligibilitySummary(
            sum(item.status == "clear" for item in current),
            sum(item.status == "ever_st" for item in current),
            sum(item.status == "unknown" for item in current),
        )

    def _fetch_code(self, code: str, current_name: str, as_of: date) -> _StCheckResult:
        self._check_cancel()
        started = self._monotonic()
        deadline = started + _TOTAL_SECONDS
        attempts = 0
        timeout = _ATTEMPT_SECONDS
        while True:
            self._check_cancel()
            attempted = False
            try:
                with self._session_factory() as session:
                    self._check_cancel()
                    remaining = deadline - self._monotonic()
                    if remaining <= 0:
                        raise HttpTimeout("history_st_total_budget_exhausted")
                    timeout = min(_ATTEMPT_SECONDS, remaining)
                    attempts += 1
                    attempted = True
                    response = session.get(
                        f"https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{code}.phtml",
                        headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout, deadline=deadline,
                        connect_timeout_seconds=min(_CONNECT_SECONDS, timeout),
                        cancel_requested=self._cancel_requested,
                    )
                    self._check_cancel()
                    response.raise_for_status()
                    text = response.content.decode("gb18030", errors="strict")
                    try:
                        evidence = ParseNameHistorySt(code, current_name, as_of, text)
                    except _EmptyNameHistoryError as exc:
                        if self._monotonic() > deadline:
                            raise HttpTimeout("history_st_total_budget_exhausted") from exc
                        raise
                    self._check_cancel()
                    if self._monotonic() > deadline:
                        raise HttpTimeout("history_st_total_budget_exhausted")
                    return _StCheckResult(evidence)
            except HttpCancelled:
                raise
            except (HttpError, OSError, ValueError) as exc:
                self._check_cancel()
                retryable = isinstance(exc, (HttpTimeout, HttpConnectionError)) or (
                    isinstance(exc, HttpStatusError) and exc.status_code in _RETRYABLE_STATUSES
                )
                if retryable and attempted and attempts < _MAXIMUM_ATTEMPTS and self._monotonic() < deadline:
                    self._retry_wait(0.25, deadline)
                    if self._monotonic() < deadline:
                        continue
                failure = HistoryStCheckFailure(
                    code, current_name, _failure_reason(exc), HistoryFailureDetail(exc), attempts, _MAXIMUM_ATTEMPTS,
                    max(0.0, self._monotonic() - started), timeout,
                )
                return _StCheckResult(HistoryStEvidence(code, as_of, "unknown"), failure)

    def _retry_wait(self, seconds: float, deadline: float) -> None:
        while seconds > 0:
            self._check_cancel()
            duration = min(seconds, 0.05, max(0.0, deadline - self._monotonic()))
            if duration <= 0:
                return
            self._sleep(duration)
            seconds -= duration
        self._check_cancel()

    def _check_cancel(self) -> None:
        if self._cancel_requested():
            raise RuntimeError("cancelled")


def _failure_reason(exc: BaseException) -> str:
    if isinstance(exc, HttpStatusError):
        return f"http_{exc.status_code}"
    if isinstance(exc, HttpTimeout):
        return "history_st_timeout"
    if isinstance(exc, HttpConnectionError):
        return "history_st_connection_failed"
    if isinstance(exc, UnicodeDecodeError):
        return "history_st_decode_failed"
    if isinstance(exc, _EmptyNameHistoryError):
        return "history_st_name_history_empty"
    if isinstance(exc, HttpError):
        return str(exc) if str(exc) in _TRANSPORT_ERRORS else "http_transport_failed"
    if isinstance(exc, ValueError):
        return "history_st_name_history_missing" if str(exc) == "history_st_name_history_missing" else "history_validation_failed"
    return "history_io_failed"
