from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from typing import Literal

from trader.recommendation.application.ports.runtime import (
    CycleRequest,
    DataRefreshPendingError,
    DataRefreshUnavailableError,
    PipelineTaskRequest,
    RefreshOutcome,
    SealUnavailableError,
    SettlementUnavailableError,
)
from trader.recommendation.application.runtime.cadence import (
    PipelineTask,
    ScheduledPipelineTask,
    SchedulePointResult,
)
from trader.recommendation.application.runtime.latest_wins import (
    LatestWinsOffer,
    LatestWinsStatus,
)
from trader.recommendation.application.runtime.runtime_dependencies import RuntimeDependencies
from trader.recommendation.application.runtime.schedule import (
    SchedulePoint,
    ShanghaiNow,
)
from trader.recommendation.application.runtime.schedule_requests import (
    FailureCode,
)
from trader.recommendation.application.runtime.trading_session import SessionGuard, StaleSessionError
from trader.recommendation.domain.publication.freeze_identity import (
    IsPreviewFreeze,
    IsShadowFreeze,
    ScoredFreeze,
)
from trader.recommendation.domain.publication.models import Strategy


_FREEZE_WRITE_FAILURES = frozenset({"persistence_failed", "index_commit_conflict", "index_restore_conflict"})


@dataclass(frozen=True)
class CloseControlHooks:
    failure: Callable[[str, str, Strategy | None], None]
    success: Callable[[str, Strategy | None], None]
    pipeline_result: Callable[[ScheduledPipelineTask, SchedulePointResult], None]
    submit_cycle: Callable[[CycleRequest], LatestWinsOffer]
    scheduled_request: Callable[[Strategy, datetime, str], CycleRequest]
    lane_status: Callable[[Strategy], LatestWinsStatus]


class CloseControlCoordinator:
    """Own close-input recovery and the bounded freeze/settlement reservations."""

    def __init__(self, dependencies: RuntimeDependencies, hooks: CloseControlHooks) -> None:
        self._dependencies = dependencies
        self._hooks = hooks
        self._lock = threading.RLock()
        self._control = dependencies.control_pool
        self._control_pending: set[str] = set()
        self._control_completed: OrderedDict[str, None] = OrderedDict()
        self._close_input: RefreshOutcome | None = None
        self._last_target_settlement: dict[tuple[Strategy, bool], float] = {}
        self._scan_started: dict[Strategy, tuple[date, str]] = {}
        self._scan_completed: dict[Strategy, tuple[date, str]] = {}

    def rotate_session(self) -> None:
        with self._lock:
            self._close_input = None

    def reject_close_input(self, request: CycleRequest, reason: str) -> None:
        """Leave retry timing to the close schedule. A downstream failure alone does not invalidate quotes."""
        if request.phase != "close_fallback" or reason not in {
            f"{request.strategy.value}_closing_evidence_pending",
            "market_snapshot_unavailable",
            "transient_invalid_empty",
        }:
            return
        with SessionGuard(request.session), self._lock:
            if self._close_input is not None and self._close_input.completed_at.date() == request.trade_date:
                self._close_input = None

    def refreshed_since(self, started_at: datetime) -> bool:
        """An in-flight market task may report cancellation after the close refresh."""
        with self._lock:
            outcome = self._close_input
        return (
            outcome is not None
            and outcome.completed_at.date() == started_at.date()
            and outcome.completed_at >= started_at
        )

    def missing_formal_strategies(self, trade_date: date) -> tuple[Strategy, ...]:
        missing = []
        for strategy in self._dependencies.scored_strategies:
            if strategy not in self._dependencies.formal_freeze_strategies:
                continue
            snapshot = self._dependencies.index.snapshot(strategy)
            if snapshot.formal is not None and snapshot.formal.trade_date == trade_date:
                continue
            current = snapshot.current
            if isinstance(current, ScoredFreeze) and current.trade_date == trade_date and (
                IsPreviewFreeze(current) or (snapshot.head_gap is None and IsShadowFreeze(current))
            ):
                continue
            missing.append(strategy)
        return tuple(missing)

    def process_close_recovery(self, scheduled: ScheduledPipelineTask) -> None:
        at = scheduled.scheduled_at
        # A committed record needs neither a production model nor a fresh quote.
        # Keep the close point open for pending reads without blocking the other head.
        pending = self._dependencies.sealing.retry_pending_restores(at.date())
        with SessionGuard(scheduled.session):
            missing = tuple(strategy for strategy in self.missing_formal_strategies(at.date()) if strategy not in pending)
        with self._lock:
            close_input = self._close_input
        if missing and (close_input is None or close_input.completed_at.date() != at.date()):
            # Finish consumers of the rejected cut before replacing it under the surviving strategy.
            for strategy in missing:
                lane = self._hooks.lane_status(strategy)
                if lane.running or lane.pending:
                    with SessionGuard(scheduled.session):
                        self._hooks.pipeline_result(scheduled, SchedulePointResult.RETRY)
                    return
            try:
                outcome = self._dependencies.market_refresh.refresh_task(
                    PipelineTaskRequest(
                        PipelineTask.CLOSE_QUOTES, ShanghaiNow(self._dependencies.clock.now()), (), scheduled.session
                    )
                )
                if outcome.task is not PipelineTask.CLOSE_QUOTES:
                    raise DataRefreshUnavailableError("close_input_task_mismatch")
                if outcome.completed_at.date() != at.date():
                    raise DataRefreshUnavailableError("close_input_trade_date_mismatch")
            except DataRefreshPendingError:
                with SessionGuard(scheduled.session):
                    self._hooks.pipeline_result(scheduled, SchedulePointResult.RETRY)
                return
            except DataRefreshUnavailableError as exc:
                with SessionGuard(scheduled.session):
                    self._hooks.failure("refresh", FailureCode(exc, "refresh_unavailable"), None)
                    self._hooks.pipeline_result(scheduled, SchedulePointResult.RETRY)
                return
            with SessionGuard(scheduled.session):
                with self._lock:
                    self._close_input = outcome
                self._hooks.success("refresh", None)
        # Reconcile authoritative formal/control state on later ticks; handoff is not completion.
        with self._lock:
            completed = not pending and f"settlement:{at.date().isoformat()}" in self._control_completed
            self._hooks.pipeline_result(
                scheduled, SchedulePointResult.COMPLETED if completed else SchedulePointResult.RETRY
            )
        if completed or (pending and not missing):
            return
        if not missing:
            self.submit_settlement(at)
            return
        for strategy in missing:
            lane = self._hooks.lane_status(strategy)
            if not lane.running and not lane.pending:
                self._hooks.submit_cycle(
                    replace(self._hooks.scheduled_request(strategy, at, "close_fallback"), session=scheduled.session)
                )

    def freeze_close_fallback(
        self,
        request: CycleRequest,
        current: ScoredFreeze,
        *,
        recovery_path: Literal["current", "close_rebuild"],
    ) -> None:
        versions = dict(current.input_versions)
        native_version = versions.get("native", current.version)
        close_key = current.prediction_close_key
        close_version = versions.get(close_key) if close_key is not None else f"official-close:{native_version}"
        if close_version is None:
            reason = f"{request.strategy.value}_closing_evidence_pending"
            self.reject_close_input(request, reason)
            self._hooks.failure("seal", reason, request.strategy)
            return
        try:
            with SessionGuard(request.session):
                formal_available = self._dependencies.sealing.freeze_close_fallback(
                    request.strategy,
                    request.observed_at,
                    current,
                    recovery_path=recovery_path,
                    official_close_version=close_version,
                )
        except StaleSessionError:
            return
        except SealUnavailableError as exc:
            reason = str(exc)
            self._hooks.failure("seal", reason if reason in _FREEZE_WRITE_FAILURES else "close_fallback_unavailable", request.strategy)
        except Exception as exc:
            self._hooks.failure("seal", f"close_fallback_unexpected:{type(exc).__name__}", request.strategy)
        else:
            if formal_available:
                with self._lock:
                    self._hooks.success("seal", request.strategy)

    def submit_freeze(
        self,
        strategy: Strategy,
        at: datetime,
        *,
        scheduled: ScheduledPipelineTask,
    ) -> bool:
        generation = scheduled.session.generation if scheduled.session is not None else 0
        key = f"freeze:{at.date().isoformat()}:{strategy.value}:{generation}"
        if not self._reserve_control(key):
            return False
        future = self._control.submit_urgent(self._run_freeze, key, strategy, at, scheduled)
        if future is None:
            self._finish_control(key, success=False)
            self._hooks.failure("seal", "freeze_capacity_rejected", strategy)
            return False
        return True

    def _run_freeze(
        self,
        key: str,
        strategy: Strategy,
        at: datetime,
        scheduled: ScheduledPipelineTask,
    ) -> None:
        success = False
        missed = False
        try:
            with SessionGuard(scheduled.session):
                current = self._dependencies.index.snapshot(strategy).current
                if (
                    scheduled.session is not None
                    and scheduled.session.generation > 1
                    and (current is None or not scheduled.session.allows_version(current.version))
                ):
                    # No eligible session input: release the normal freeze point so
                    # close recovery can build a fresh, explicitly labelled fallback.
                    raise SealUnavailableError("no_eligible_freeze")
                formal_available = self._dependencies.sealing.freeze(strategy, at, current)
        except StaleSessionError:
            return
        except SealUnavailableError as exc:
            reason = str(exc)
            missed = reason in {"no_eligible_freeze", "scored_head_retained", f"{strategy.value}_closing_evidence_pending"}
            if not missed and reason not in _FREEZE_WRITE_FAILURES and reason not in {
                "before_freeze", "different_boundary", "runtime_identity_mismatch",
            }:
                reason = "freeze_unavailable"
            self._hooks.failure("seal", reason, strategy)
        except Exception as exc:
            self._hooks.failure("seal", f"freeze_unexpected:{type(exc).__name__}", strategy)
        else:
            success = True
            if formal_available:
                with self._lock:
                    self._hooks.success("seal", strategy)
        finally:
            self._finish_control(key, success=success)
            try:
                with SessionGuard(scheduled.session):
                    self._dependencies.cadence.record_point_result(
                        at.date().isoformat(),
                        scheduled.schedule_point or SchedulePoint.AFTERNOON_FREEZE,
                        strategy.value,
                        SchedulePointResult.MISSED
                        if missed
                        else (SchedulePointResult.COMPLETED if success else SchedulePointResult.RETRY),
                        at=ShanghaiNow(self._dependencies.clock.now()),
                    )
            except StaleSessionError:
                pass

    def submit_settlement(self, at: datetime) -> None:
        key = f"settlement:{at.date().isoformat()}"
        if not self._reserve_control(key):
            return
        future = self._control.submit(self._run_settlement, key, at)
        if future is None:
            self._finish_control(key, success=False)
            self._hooks.failure("settlement", "settlement_capacity_rejected", None)

    def submit_target_settlements(self, at: datetime) -> None:
        # Before close, catch up previously matured sessions once per observed publication.
        # The evidence reader still enforces 15:00 on the target's final trading day.
        catch_up = None
        if at.time() < time(15):
            publication = self._dependencies.settlement_publication
            if publication is None or self._dependencies.settlement_scan_at_start is None:
                return
            identity = publication()
            if identity is None:
                return
            catch_up = (at.date(), identity)
        self._submit_target_settlement(Strategy.TOMORROW, self._dependencies.tomorrow_settlement, at, catch_up)
        self._submit_target_settlement(Strategy.D25, self._dependencies.d25_settlement, at, catch_up)

    def _submit_target_settlement(
        self,
        strategy: Strategy,
        settle: Callable[[datetime], object] | None,
        at: datetime,
        catch_up: tuple[date, str] | None,
    ) -> None:
        if settle is None:
            return
        key = f"target_settlement:{strategy.value}"
        with self._lock:
            if catch_up is not None and self._scan_completed.get(strategy) == catch_up:
                return
            now = self._dependencies.monotonic()
            # A pre-close scan cannot see today's close. Do not delay the first post-close read.
            lane = (strategy, catch_up is not None)
            last = self._last_target_settlement.get(lane)
            if last is not None and now - last < 60:
                return
            if not self._reserve_control(key):
                return
            self._last_target_settlement[lane] = now
        if self._control.submit(self._run_target_settlement, key, strategy, at, settle, catch_up) is None:
            self._finish_control(key, success=False)
            self._hooks.failure("settlement", f"{strategy.value}_settlement_capacity_rejected", strategy)

    def _run_target_settlement(
        self,
        key: str,
        strategy: Strategy,
        at: datetime,
        settle: Callable[[datetime], object],
        catch_up: tuple[date, str] | None,
    ) -> None:
        at_start = self._dependencies.settlement_scan_at_start
        try:
            # A failure or a publication change mid-scan requires another full pass.
            if catch_up is not None and at_start is not None and at_start(strategy):
                with self._lock:
                    self._scan_started[strategy] = catch_up
            settle(at)
            if catch_up is not None and at_start is not None and at_start(strategy):
                with self._lock:
                    if self._scan_started.get(strategy) == catch_up:
                        self._scan_completed[strategy] = catch_up
        except (OSError, RuntimeError, ValueError) as exc:
            with self._lock:
                self._scan_started.pop(strategy, None)
            self._hooks.failure("settlement", f"{strategy.value}_settlement:{type(exc).__name__}", strategy)
        else:
            self._hooks.success("settlement", strategy)
        finally:
            # The next round must still inspect newly committed History.
            self._finish_control(key, success=False)

    def _run_settlement(self, key: str, at: datetime) -> None:
        success = False
        try:
            self._dependencies.settlement.settle(at)
        except SettlementUnavailableError as exc:
            reason = str(exc)
            if reason not in {
                "settlement_inputs_pending", "settlement_market_data_unavailable",
                "settlement_evidence_conflict", "settlement_outcomes_incomplete",
            }:
                reason = "settlement_unavailable"
            self._hooks.failure("settlement", reason, None)
        except Exception as exc:
            self._hooks.failure("settlement", f"settlement_unexpected:{type(exc).__name__}", None)
        else:
            success = True
            with self._lock:
                self._hooks.success("settlement", None)
        finally:
            with self._lock:
                self._finish_control(key, success=success)
                if success:
                    self._dependencies.cadence.record_point_result(
                        at.date().isoformat(),
                        SchedulePoint.CLOSE_QUOTES,
                        "-",
                        SchedulePointResult.COMPLETED,
                        at=ShanghaiNow(self._dependencies.clock.now()),
                    )

    def _reserve_control(self, key: str) -> bool:
        with self._lock:
            if key in self._control_pending or key in self._control_completed:
                return False
            self._control_pending.add(key)
            return True

    def _finish_control(self, key: str, *, success: bool) -> None:
        with self._lock:
            self._control_pending.discard(key)
            if not success:
                return
            self._control_completed[key] = None
            while len(self._control_completed) > 128:
                self._control_completed.popitem(last=False)
