"""Bounded issue index for the unified scheduler."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from trader.recommendation.application.runtime.cadence import PipelineTask
from trader.recommendation.domain.publication.models import Strategy

_ISSUE_HISTORY_CAPACITY = 20


@dataclass(frozen=True)
class RuntimeIssue:
    code: str
    severity: Literal["degraded", "error"]
    strategy: Strategy | None
    stage: str
    occurred_at: datetime
    last_occurred_at: datetime
    count: int
    recovery_status: Literal["active", "recovered"]
    resolved_at: datetime | None
    task: PipelineTask | None


@dataclass(frozen=True)
class RuntimeIssueSnapshot:
    last_error_code: str
    strategy_error_codes: tuple[tuple[str, str], ...]
    recent_errors: tuple[RuntimeIssue, ...]


class RuntimeIssueIndex:
    """Own issue identity, bounded history, recovery, and observable ordering."""

    def __init__(self) -> None:
        self._system_error_code = ""
        self._strategy_error_codes: dict[Strategy, str] = {}
        self._recent_errors: OrderedDict[tuple[str, PipelineTask | None, str], RuntimeIssue] = OrderedDict()

    def record(
        self,
        code: str,
        stage: str,
        strategy: Strategy | None,
        occurred_at: datetime,
        *,
        task: PipelineTask | None = None,
    ) -> None:
        key = (strategy.value if strategy is not None else "system", task, code)
        existing = self._recent_errors.pop(key, None)
        self._recent_errors[key] = RuntimeIssue(
            code=code,
            severity="error" if stage in {"seal", "settlement", "publish"} else "degraded",
            strategy=strategy,
            stage=stage,
            occurred_at=existing.occurred_at if existing is not None else occurred_at,
            last_occurred_at=occurred_at,
            count=existing.count + 1 if existing is not None else 1,
            recovery_status="active",
            resolved_at=None,
            task=task,
        )
        while len(self._recent_errors) > _ISSUE_HISTORY_CAPACITY:
            self._recent_errors.popitem(last=False)
        if strategy is None:
            self._system_error_code = code
        else:
            self._strategy_error_codes[strategy] = code

    def resolve(
        self,
        resolved_at: datetime,
        *,
        strategy: Strategy | None = None,
        stages: frozenset[str] | None = None,
        task: PipelineTask | None = None,
        code: str | None = None,
        same_day: bool = False,
    ) -> None:
        for key, issue in tuple(self._recent_errors.items()):
            if issue.recovery_status != "active":
                continue
            if code is not None and issue.code != code:
                continue
            if issue.strategy is not strategy:
                continue
            if stages is not None and issue.stage not in stages:
                continue
            if task is not None and issue.task is not task:
                continue
            if same_day and issue.last_occurred_at.date() != resolved_at.date():
                continue
            self._recent_errors[key] = replace(issue, recovery_status="recovered", resolved_at=resolved_at)
        if strategy is None:
            self._system_error_code = self._latest_unresolved_code(None)
        else:
            unresolved_code = self._latest_unresolved_code(strategy)
            if unresolved_code:
                self._strategy_error_codes[strategy] = unresolved_code
            else:
                self._strategy_error_codes.pop(strategy, None)

    def snapshot(self) -> RuntimeIssueSnapshot:
        last_error_code = self._system_error_code or next(reversed(self._strategy_error_codes.values()), "")
        return RuntimeIssueSnapshot(
            last_error_code=last_error_code,
            strategy_error_codes=tuple(
                (strategy.value, self._strategy_error_codes[strategy])
                for strategy in Strategy
                if strategy in self._strategy_error_codes
            ),
            recent_errors=tuple(
                sorted(
                    reversed(self._recent_errors.values()),
                    key=lambda issue: (
                        0 if issue.severity == "error" else 1,
                        0 if issue.recovery_status == "active" else 1,
                        -issue.last_occurred_at.timestamp(),
                    ),
                )
            ),
        )

    def _latest_unresolved_code(self, strategy: Strategy | None) -> str:
        for issue in reversed(self._recent_errors.values()):
            if issue.strategy is strategy and issue.recovery_status == "active":
                return issue.code
        return ""


__all__ = ["RuntimeIssue", "RuntimeIssueIndex", "RuntimeIssueSnapshot"]
