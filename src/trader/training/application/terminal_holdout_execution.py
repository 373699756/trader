"""Evaluate both terminal parents and publish immutable research conclusions."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from trader.training.application.cross_strategy_conclusion import (
    CrossStrategyConclusion,
    CrossStrategyConclusionService,
)
from trader.training.application.d25_terminal_holdout import D25TerminalHoldoutService
from trader.training.application.resources import TrainingMemoryAdmissionPort
from trader.training.application.tomorrow_point_in_time_holdout import TomorrowPointInTimeHoldoutService
from trader.training.domain.evaluation.research_plan import ResearchExecutionPlan
from trader.training.domain.evaluation.terminal_holdout import (
    TerminalHoldoutParentState,
    TerminalHoldoutRow,
    TerminalStrategy,
)
from trader.training.domain.evaluation.terminal_inputs import TerminalHoldoutEvidence

_STRATEGIES: tuple[TerminalStrategy, ...] = ("tomorrow", "d25")


class TerminalHoldoutAlreadyOpenedError(RuntimeError):
    """A durable opening record forbids reading the same experiment again."""


class ResearchCancelledError(InterruptedError):
    """The research command was cancelled without reopening its partition."""


class TerminalPreparedInputsPort(Protocol):
    @property
    def memory_bytes(self) -> int: ...

    def open_once(self) -> tuple[tuple[TerminalHoldoutRow, ...], tuple[TerminalHoldoutRow, ...]]: ...


class TerminalMetadataPort(Protocol):
    def check_unopened(self, parents: tuple[TerminalHoldoutParentState, TerminalHoldoutParentState]) -> None:
        """Reject previously used dates without accessing outcome files."""
        ...

    def inspect(self) -> TerminalHoldoutEvidence:
        """Read bounded metadata, without opening any outcomes."""
        ...


class TerminalHoldoutDataPort(TerminalMetadataPort, Protocol):
    def prepare(
        self, evidence: TerminalHoldoutEvidence, strategies: tuple[TerminalStrategy, ...]
    ) -> AbstractContextManager[TerminalPreparedInputsPort]:
        """Pin ordinary descriptors and sizes without reading outcome bytes."""
        ...


class TerminalParentsPort(Protocol):
    def read(self) -> tuple[TerminalHoldoutParentState, TerminalHoldoutParentState]: ...


class TerminalConclusionPublicationPort(Protocol):
    def check_output(self, *, opening: bool) -> None: ...

    def publish(self, conclusion: CrossStrategyConclusion) -> None: ...


@dataclass(frozen=True, slots=True)
class TerminalPreflightReport:
    """Verified declarations only. No outcome file has been pinned or read."""

    plan_hash: str
    minimum_sessions: int
    parents: tuple[TerminalHoldoutParentState, TerminalHoldoutParentState]
    evidence: TerminalHoldoutEvidence | None

    @property
    def strategies(self) -> tuple[TerminalStrategy, ...]:
        return tuple(
            strategy for strategy, parent in zip(_STRATEGIES, self.parents, strict=True)
            if parent.ready and self.evidence is not None
        )

    @property
    def complete(self) -> bool:
        return self.strategies == _STRATEGIES


def InspectTerminalHoldout(
    parents: TerminalParentsPort, holdout_source: TerminalMetadataPort, plan: ResearchExecutionPlan,
    *, now: Callable[[], datetime], cancel_requested: Callable[[], bool],
) -> TerminalPreflightReport:
    """Check the same sealed parents and plan on every preflight and actual opening."""
    if cancel_requested():
        raise ResearchCancelledError("research_cancelled")
    states = parents.read()
    if any(parent.already_opened for parent in states):
        raise TerminalHoldoutAlreadyOpenedError("terminal_holdout_already_opened")
    evidence = None
    if any(parent.ready for parent in states):
        inspected_at = now()
        for strategy, parent in zip(_STRATEGIES, states, strict=True):
            if parent.ready:
                plan.validate_terminal_parent(strategy, parent)
                if parent.registration is None:
                    raise ValueError("terminal_registration_missing")
                parent.registration.validate_before_read(inspected_at)
        holdout_source.check_unopened(states)
        evidence = holdout_source.inspect()
        evidence.validate(plan, states)
        for partition, parent in zip((evidence.tomorrow, evidence.d25), states, strict=True):
            state = partition.state_registration
            if parent.ready and state is not None and state.registered_at > inspected_at:
                raise ValueError("terminal_state_registered_after_read")
    if cancel_requested():
        raise ResearchCancelledError("research_cancelled")
    return TerminalPreflightReport(plan.content_hash, plan.settings.terminal_holdout_sessions, states, evidence)


class ExecuteTerminalHoldout:
    def __init__(
        self,
        parents: TerminalParentsPort,
        holdout_source: TerminalHoldoutDataPort,
        publisher: TerminalConclusionPublicationPort,
        plan: ResearchExecutionPlan,
        memory_admission: TrainingMemoryAdmissionPort,
        *,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        cancel_requested: Callable[[], bool],
        admission_timeout_seconds: float = 30.0,
    ) -> None:
        self._parents = parents
        self._holdout_source = holdout_source
        self._publisher = publisher
        self._plan = plan
        if not 0 < admission_timeout_seconds <= 60:
            raise ValueError("research_admission_timeout_invalid")
        self._memory = memory_admission
        self._now, self._monotonic, self._cancel = now, monotonic, cancel_requested
        self._admission_timeout = admission_timeout_seconds

    def _check_cancel(self) -> None:
        if self._cancel():
            raise ResearchCancelledError("research_cancelled")

    def execute(self) -> CrossStrategyConclusion:
        preflight = InspectTerminalHoldout(
            self._parents, self._holdout_source, self._plan, now=self._now, cancel_requested=self._cancel,
        )
        tomorrow_parent, d25_parent = preflight.parents
        evidence = preflight.evidence
        self._publisher.check_output(opening=evidence is not None)
        tomorrow_rows: tuple[TerminalHoldoutRow, ...] = ()
        d25_rows: tuple[TerminalHoldoutRow, ...] = ()
        if evidence is not None:
            with self._holdout_source.prepare(evidence, preflight.strategies) as prepared:
                deadline = self._monotonic() + self._admission_timeout

                def heartbeat() -> None:
                    self._check_cancel()
                    if self._monotonic() >= deadline:
                        raise TimeoutError("research_memory_admission_timeout")

                with self._memory.reserve(prepared.memory_bytes, heartbeat):
                    self._check_cancel()
                    if self._parents.read() != preflight.parents:
                        raise ValueError("terminal_parents_changed_during_admission")
                    self._publisher.check_output(opening=True)
                    tomorrow_rows, d25_rows = prepared.open_once()
                    self._check_cancel()
                    return self._evaluate(tomorrow_rows, d25_rows, tomorrow_parent, d25_parent, evidence_hash=evidence.content_hash)
        return self._evaluate(tomorrow_rows, d25_rows, tomorrow_parent, d25_parent)

    def _evaluate(
        self, tomorrow_rows: tuple[TerminalHoldoutRow, ...], d25_rows: tuple[TerminalHoldoutRow, ...],
        tomorrow_parent: TerminalHoldoutParentState, d25_parent: TerminalHoldoutParentState,
        *, evidence_hash: str | None = None,
    ) -> CrossStrategyConclusion:
        tomorrow = TomorrowPointInTimeHoldoutService(
            tomorrow_rows, tomorrow_parent, action_threshold=self._plan.settings.tomorrow_action_threshold,
        ).execute()
        self._check_cancel()
        d25 = D25TerminalHoldoutService(
            d25_rows, d25_parent, action_threshold=self._plan.settings.d25_action_threshold,
        ).execute()
        self._check_cancel()
        tomorrow = replace(tomorrow, evidence_hash=evidence_hash)
        d25 = replace(d25, evidence_hash=evidence_hash)
        conclusion = CrossStrategyConclusionService().execute(tomorrow, d25)
        self._publisher.publish(conclusion)
        return conclusion
