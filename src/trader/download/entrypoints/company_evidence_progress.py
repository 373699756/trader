"""Small stderr-only incremental download progress adapter."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from math import ceil
from threading import Lock
from typing import Literal, TypeVar

from trader.download.application.company_failures import COMPANY_DIRECTORY_TIMEOUTS, CompanyFailureCode
from trader.download.application.company_round_progress import (
    CompanyFieldOutcomeCounts,
    CompanyFormalCoverage,
    CompanyRequestProgress,
)
from trader.download.application.progress_message import (
    ProgressField,
    ProgressLevel,
    ProgressMessage,
    ProgressRow,
    ProgressState,
    ProgressTask,
)
from trader.download.domain.company_annual_income import CompanyAnnualIncomeRequest
from trader.download.domain.company_evidence import (
    COMPANY_DOCUMENT_OCR_REQUIRED,
    CompanyInputValidationFailure,
    CompanyLatestFinancialQuery,
    CompanySourceFailure,
    DisclosurePartition,
    StructuredCompanyQuery,
)
from trader.download.domain.company_financial_report import CompanyFinancialReportRequest
from trader.download.domain.company_source_records import CompanyFinancialBatchCoverage
from trader.download.domain.company_sync import (
    CompanyAnnualIncomeDownloadProgress,
    CompanyDisclosureDownloadProgress,
    CompanyDocumentDownloadProgress,
    CompanyDocumentDownloadTarget,
    CompanyDownloadIssue,
    CompanyDownloadOperation,
    CompanyPledgeSnapshotProgress,
    CompanyRawCapacityProgress,
    CompanySourceBudgetError,
    CompanySourceCancelled,
    CompanySourceDownloadProgress,
    CompanyStructuredDownloadProgress,
    CompanySyncFamily,
    CompanySyncFamilyResult,
    CompanySyncInterrupted,
    CompanySyncRoundResult,
    CompanySyncRoundScope,
    CompanyUnusedReportProgress,
    UnconfirmedDirectoryRequestError,
)
from trader.download.domain.download_failure import DownloadValidationFailure
from trader.download.entrypoints.company_coverage_progress import (
    CompanyCoverageRate,
    CompanyFinancialBatchRows,
    CompanyFinancialBatchTotals,
    CompanyFormalCoverageRows,
    CompanyFormalCoverageSummary,
    CompanyProgressQuantity,
    CompanyRawCapacityFields,
)
from trader.download.entrypoints.company_result_feedback import (
    BuildCompanyRoundFinishMessage,
    ExplainCompanyRoundReason,
    ProjectCompanyRoundFamilyStatus,
)
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.infra.http_contracts import HttpAttempt
from trader.infra.progress_format import ProgressDuration, ShortProgressText
from trader.infra.serialization.canonical_codec import CanonicalDigest

_SOURCES = {"cninfo": "巨潮", "eastmoney": "东财", "eastmoney_news": "东财", "eastmoney_annual_income": "东财", "local": "本地"}


def _source_label(sources: tuple[str, ...]) -> str:
    return "/".join(dict.fromkeys(_SOURCES.get(source, source) for source in sources))


_COMPANY_ROUND_TASK = ProgressTask("company", "prepare", "公司轮次")
_COMPANY_COVERAGE_TASK = ProgressTask("company", "coverage", "正式库")
_COMPANY_REQUEST_TASK = ProgressTask("company", "requests", "请求账本")
_COMPANY_SOURCE_TASK = ProgressTask("company", "sources", "来源库")
_FAMILY_NAMES = {
    CompanySyncFamily.FINANCIAL: "东财财务",
    CompanySyncFamily.PLEDGE: "东财质押",
    CompanySyncFamily.UNLOCK: "东财解禁",
    CompanySyncFamily.ANNOUNCEMENTS: "巨潮公告",
    CompanySyncFamily.ANNUAL_INCOME: "东财年度营收",
    CompanySyncFamily.FIELDS: "本地字段核验",
}
_JournalStep = tuple[str, CompanySyncFamily, int]
_Snapshot = TypeVar("_Snapshot")
_logger = logging.getLogger(__name__)
@dataclass(slots=True)
class _CompanyFamilyRun:
    seconds: float | None = None
    acknowledged: int = 0
    latest: CompanySyncFamilyResult | None = None
    operation: CompanyDownloadOperation | None = None
    operation_at: float | None = None
    step: _JournalStep | None = None


class CompanyRoundProgress:
    """Display the current invocation separately from the persisted round."""

    def __init__(self, report: SyncProgress, monotonic: Callable[[], float]) -> None:
        self._report = report
        self._monotonic = monotonic
        self._lock = Lock()
        self._families = {family: _CompanyFamilyRun() for family in CompanySyncFamily}
        self._running: tuple[CompanySyncFamily, float] | None = None
        self._last_message: ProgressMessage | None = None
        self._last_feedback = float("-inf")
        self._started_at: float | None = None
        self._finished = False
        self._requests: CompanyRequestProgress | None = None
        self._new_requests = 0
        self._pages: dict[CompanySyncFamily, CompanyStructuredDownloadProgress] = {}
        self._latest_directory: CompanyDisclosureDownloadProgress | None = None
        self._directory_sample: tuple[int, float] | None = None
        self._accepted_directory_pages = 0
        self._timed_out_pages: set[tuple[str, DisclosurePartition]] = set()
        self._last_material_at: float | None = None
        self._documents_downloaded = 0
        self._documents_reused = 0
        self._documents_processed = 0
        self._unused_reports: set[CompanyUnusedReportProgress] = set()
        self._last_issue: tuple[CompanyDownloadIssue, _JournalStep | None] | None = None
        self._financial_batch: tuple[CompanyFinancialBatchCoverage, float] | None = None
        self._last_coverage: tuple[CompanyFieldOutcomeCounts, float] | None = None
        self._scope: CompanySyncRoundScope | None = None
        self._initial_fields: CompanyFieldOutcomeCounts | None = None
        self._next_coverage_check = 0.0
        self._next_financial_check = 0.0
        self._stopped: Callable[[], bool] | None = None
        self._read_fields: Callable[[CompanySyncRoundScope], CompanyFieldOutcomeCounts | None] | None = None
        self._read_financial: Callable[[CompanySyncRoundScope], CompanyFinancialBatchCoverage] | None = None
        self._read_ratio: Callable[[str, Literal["pledge", "unlock"]], CompanyStructuredDownloadProgress | None] | None = None
        self._read_pending: Callable[[CompanySyncRoundScope], int] | None = None
        self._pending: tuple[int, float] | None = None
        self._read_capacity: Callable[[Callable[[], None]], CompanyRawCapacityProgress] | None = None
        self._initial_capacity: CompanyRawCapacityProgress | None = None

    def configure_snapshots(
        self,
        *,
        stopped: Callable[[], bool],
        read_fields: Callable[[CompanySyncRoundScope], CompanyFieldOutcomeCounts | None],
        read_financial: Callable[[CompanySyncRoundScope], CompanyFinancialBatchCoverage],
        read_ratio: Callable[[str, Literal["pledge", "unlock"]], CompanyStructuredDownloadProgress | None],
        read_pending: Callable[[CompanySyncRoundScope], int],
        read_capacity: Callable[[Callable[[], None]], CompanyRawCapacityProgress],
    ) -> None:
        """Use the composition root's read-only ports on the work thread."""
        self._stopped, self._read_fields, self._read_financial, self._read_ratio = stopped, read_fields, read_financial, read_ratio
        self._read_pending = read_pending
        self._read_capacity = read_capacity

    def begin_scope(self, scope: CompanySyncRoundScope) -> None:
        if self._scope is None:
            self._sample_capacity(scope, initial=True)
        self._select_scope(scope)
        self._initial_fields = self._snapshot(self._read_fields, scope, "正式库", "本轮开始")
        self._next_coverage_check = self._monotonic() + 30.0
        self.report_coverage("本轮开始", self._initial_fields)
        self._sample_financial(scope, "本轮开始")
        count = self._snapshot(self._read_pending, scope, "来源库正文", "本轮开始")
        with self._lock:
            self._pending = (count, self._monotonic()) if count is not None else None
        if self._read_ratio is not None:
            for component in ("pledge", "unlock"):
                self._resume_ratio(scope, component)

    def _select_scope(self, scope: CompanySyncRoundScope) -> None:
        """Carry command counters across handoffs, never another population's evidence."""
        previous = self._scope
        if previous is not None and previous.identity == scope.identity:
            return
        with self._lock:
            self._scope = scope
            self._pages.clear()
            self._financial_batch = None
            self._initial_fields = None
            self._last_coverage = None
            self._pending = None
            self._latest_directory = None
            self._timed_out_pages.clear()
            self._directory_sample = None
            self._last_issue = None
            for timing in self._families.values():
                timing.latest = timing.operation = timing.operation_at = timing.step = None
            if previous is not None:
                self._last_message = ProgressMessage(
                    (ProgressField(f"切换至新轮次，固定总体{len(scope.codes)}股"),), task=_COMPANY_ROUND_TASK,
                )

    def _sample_capacity(self, scope: CompanySyncRoundScope, *, initial: bool) -> None:
        read = self._read_capacity
        if read is None:
            return
        deadline = self._monotonic() + 5

        def check() -> None:
            if self._stopped is not None and self._stopped():
                raise CompanySyncInterrupted("company_capacity_check_interrupted")
            if self._monotonic() >= deadline:
                raise TimeoutError("company_capacity_check_timeout")

        current = self._snapshot(lambda _: read(check), scope, "原件容量", "本轮开始" if initial else "本轮收尾")
        fields = (CompanyRawCapacityFields(current, self._initial_capacity) if current is not None else
                  (ProgressField("原件容量未核对", ProgressLevel.WARNING),))
        if initial:
            self._initial_capacity = current
        self._report(ProgressMessage(
            (ProgressField("启动时容量核对" if initial else "收尾容量核对"), *fields),
            task=_COMPANY_SOURCE_TASK, immediate=True, heartbeat=False, compact=True,
        ))

    def _resume_ratio(self, scope: CompanySyncRoundScope, component: Literal["pledge", "unlock"]) -> None:
        reader = self._read_ratio
        if reader is None:
            return
        page = self._snapshot(lambda selected: reader(selected.identity, component), scope, "来源库", "本轮开始")
        if page is not None:
            with self._lock:
                self._pages[page.family] = page

    def _snapshot(
        self, read: Callable[[CompanySyncRoundScope], _Snapshot | None] | None, scope: CompanySyncRoundScope, label: str,
        phase: str,
    ) -> _Snapshot | None:
        if read is None or self._stopped is not None and self._stopped():
            return None
        try:
            return read(scope)
        except CompanySourceCancelled:
            raise
        except InterruptedError:
            if self._stopped is None or not self._stopped():
                raise
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            code = CompanyFailureCode(exc)
            if code not in {"company_publication_identity_mismatch", "company_field_rules_unreproved",
                            "company_coverage_scope_invalid", "company_fields_unreadable", "timeout"}:
                code = type(exc).__name__
            round_id = self._requests.round_id[:12] if self._requests is not None else "未核对"
            _logger.warning("公司同步%s统计不可用 轮次=%s 阶段=%s category=%s", label, round_id, phase, code)
        return None

    def _sample_financial(self, scope: CompanySyncRoundScope, phase: str) -> bool:
        self._next_financial_check = self._monotonic() + 30.0
        coverage = self._snapshot(self._read_financial, scope, "来源库财务", phase)
        if coverage is None:
            return False
        self.set_financial_batch(coverage)
        if coverage.expected_pages is not None and coverage.expected_raw_rows is not None:
            page = CompanyStructuredDownloadProgress(CompanySyncFamily.FINANCIAL, coverage.accepted_pages,
                coverage.expected_pages, coverage.accepted_raw_rows, coverage.expected_raw_rows)
            with self._lock:
                self._pages[page.family] = page
        return True

    def _pending_at_finish(self, scope: CompanySyncRoundScope) -> str:
        count = self._snapshot(self._read_pending, scope, "来源库正文", "本轮收尾")
        if count is not None:
            return f"已登记待分析{count}篇"
        if self._pending is None:
            return "已登记待分析篇数未核对"
        count, at = self._pending
        return f"已登记待分析{count}篇（{ProgressDuration(self._monotonic() - at)}前核对）"

    def set_financial_batch(self, coverage: CompanyFinancialBatchCoverage) -> None:
        """Attach only the caller's read-only assessment of the exact frozen batch."""
        with self._lock:
            self._financial_batch = (coverage, self._monotonic())

    def observe_requests(self, latest: CompanyRequestProgress) -> None:
        with self._lock:
            if self._requests is not None and latest.round_id == self._requests.round_id:
                self._new_requests += latest.used - self._requests.used
            elif self._scope is not None and self._requests is not None:
                # The ledger switches first. Do not attach its new count to the preceding scope's heartbeat.
                self._last_message = None
            self._requests = latest

    def observe_request_failure(self, step: _JournalStep, number: int, attempt: HttpAttempt) -> None:
        """Report each committed failure, including attempts recovered within the same step."""
        with self._lock:
            if self._finished:
                return
            timing = self._families[step[1]]
            operation = timing.operation if timing.step == step else None
            if (
                operation is not None and operation.kind == "announcement_page"
                and isinstance(operation.target, DisclosurePartition)
                and attempt.method == "POST"
                and (attempt.failure in COMPANY_DIRECTORY_TIMEOUTS or attempt.failure == "HttpTimeout")
            ):
                self._timed_out_pages.add((step[0], operation.target))
        target = (ProgressField(_operation_text(operation)),) if operation is not None else ()
        host = attempt.host if re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", attempt.host) else "主机未核实"
        reason = attempt.failure if re.fullmatch(r"[a-zA-Z0-9_]{1,64}", attempt.failure) else "原因未核实"
        status = str(attempt.status_code) if attempt.status_code is not None else "未取得"
        self._report(ProgressMessage(
            (
                *_step_fields(step),
                *target,
                ProgressField(f"请求账本第{number}次 {host} 请求失败 [{reason}]", ProgressLevel.WARNING),
                ProgressField(f"HTTP 状态 {status}，调用耗时 {attempt.elapsed_seconds:.3f}秒，已收 {attempt.response_bytes}字节"),
            ),
            task=_COMPANY_SOURCE_TASK,
            immediate=True,
            heartbeat=False,
            compact=True,
        ))

    def download(self, event: CompanySourceDownloadProgress, step: _JournalStep | None) -> None:
        """Observe source operations and committed material without conflating the ledger."""
        if isinstance(event, CompanyDownloadOperation):
            with self._lock:
                timing = self._families[event.family]
                timing.operation, timing.step = event, step
                timing.operation_at = self._monotonic()
            return
        if isinstance(event, CompanyDownloadIssue):
            self._report_download_issue(event, step)
            return
        recovery: tuple[ProgressField, ...] = ()
        with self._lock:
            if self._finished:
                return
            if isinstance(event, CompanyUnusedReportProgress):
                self._unused_reports.add(event)
                return
            if isinstance(event, CompanyStructuredDownloadProgress):
                self._pages[event.family] = event
            elif isinstance(event, CompanyDisclosureDownloadProgress):
                self._observe_directory(event)
                if event.state == "accepted":
                    self._accepted_directory_pages += 1
                if step is not None and (step[0], event.partition) in self._timed_out_pages:
                    self._timed_out_pages.remove((step[0], event.partition))
                    if event.state in {"accepted", "reconciled", "recovered"}:
                        recovery = (*_step_fields(step), ProgressField("本页超时后已恢复", ProgressLevel.SUCCESS))
            elif isinstance(event, CompanyDocumentDownloadProgress):
                if event.state == "downloaded":
                    self._documents_downloaded += 1
                else:
                    self._documents_processed += 1
                    self._documents_reused += int(event.reused)
            if not isinstance(event, CompanyDisclosureDownloadProgress) or event.state != "split":
                self._last_material_at = self._monotonic()
        if isinstance(event, CompanyStructuredDownloadProgress):
            if event.accepted_pages not in {1, event.expected_pages}:
                return
        elif isinstance(event, CompanyDisclosureDownloadProgress) and event.state == "accepted":
            if not recovery and event.partition.page != 1 and event.accepted_rows != event.expected_rows:
                return
        elif isinstance(event, CompanyDisclosureDownloadProgress) and event.state == "split":
            return  # The specific split reason is reported by CompanyDownloadIssue.
        elif isinstance(event, CompanyDocumentDownloadProgress):
            return  # The summary and heartbeat already report the document counters.
        self._report(ProgressMessage(
            (*recovery, *_download_fields(event)), task=_COMPANY_SOURCE_TASK, immediate=True, heartbeat=False, compact=True,
        ))

    def _observe_directory(self, event: CompanyDisclosureDownloadProgress) -> None:
        previous = self._latest_directory
        self._latest_directory = event
        part = event.partition
        if (event.state != "accepted" or event.accepted_rows is None or event.expected_rows is None
            or event.accepted_rows >= event.expected_rows):
            self._directory_sample = None
        elif not (
            self._directory_sample is not None and previous is not None
            and previous.accepted_rows == part.received_rows and previous.expected_rows == event.expected_rows
            and replace(previous.partition, page=previous.partition.page + 1, received_rows=part.received_rows,
                        expected_rows=part.expected_rows) == part
        ):
            # The first committed page establishes a baseline, including on resumed runs.
            self._directory_sample = event.accepted_rows, self._monotonic()

    def _report_download_issue(self, issue: CompanyDownloadIssue, step: _JournalStep | None) -> None:
        with self._lock:
            if self._finished or self._last_issue == (issue, step):
                return
            self._last_issue = (issue, step)
        if issue.code == COMPANY_DOCUMENT_OCR_REQUIRED and issue.action == "retry":
            self._report(ProgressMessage(
                (*_step_fields(step), ProgressField(_operation_text(issue.operation)),
                 ProgressField(f"原件需要文字识别，转入 OCR [{issue.code}]")),
                task=_COMPANY_SOURCE_TASK, immediate=True, heartbeat=False, compact=True,
            ))
            return
        next_step = {
            "split": "已拆分范围，后续按新范围继续",
            "retry": "保留回执，按原重试条件核对",
            "defer": "已登记暂缓，满足原条件后补取",
            "skip": "本轮跳过该篇，保留待核记录，继续下一项",
            "stop": "保留断点，检查原因后续传",
        }[issue.action]
        explanation = ExplainCompanyRoundReason(issue.code)
        if issue.operation.kind == "announcement_page" and issue.action == "defer" and issue.code in COMPANY_DIRECTORY_TIMEOUTS:
            explanation = "本页目录请求超时"
            next_step = "本页已暂缓，继续处理其他可用资料。若收尾提示待续，到期后重跑原命令"
        outcome = "来源材料已接纳" if issue.material_accepted else "本次材料未接纳"
        retry_label = "后续轮次最早重试时间" if issue.action == "skip" else "可重试时间"
        retry_at = (ProgressField(f"{retry_label} {issue.retry_at.isoformat(timespec='seconds')}"),) if issue.retry_at else ()
        capacity = issue.capacity
        capacity_fields: tuple[ProgressField, ...] = ()
        if capacity is not None:
            limit = {"total_capacity": "原件总容量", "download_headroom": "下载预留", "physical_space": "磁盘余量"}[capacity.limit]
            capacity_fields = (ProgressField(
                f"{'分析' if capacity.analysis else '下载'}预约受限 [{capacity.limit}] {limit}，单位为字节 | "
                f"本次申请 {capacity.requested_bytes}，原件占用 {capacity.used_bytes}/{capacity.capacity_bytes}，"
                f"已预约 {capacity.held_bytes}（含分析 {capacity.analysis_held_bytes}），分析预留 {capacity.analysis_reserve_bytes}，"
                f"磁盘可用 {capacity.free_bytes}，最低保留 {capacity.free_reserve_bytes}"
            ),)
        self._report(ProgressMessage(
            (
                *_step_fields(step),
                ProgressField(_operation_text(issue.operation)),
                ProgressField(f"{explanation or '来源作业异常'} [{issue.code}]", ProgressLevel.WARNING),
                *capacity_fields,
                ProgressField(outcome),
                ProgressField(next_step),
                *retry_at,
            ), task=_COMPANY_SOURCE_TASK, immediate=True, heartbeat=False, compact=True,
        ))

    def observe_family(self, family: CompanySyncFamilyResult) -> None:
        self.advance(family)
        scope = self._scope
        now = self._monotonic()
        if scope is None:
            return
        if family.family is CompanySyncFamily.FINANCIAL and (
            now >= self._next_financial_check or family.result.processed_scope_complete
        ):
            self._sample_financial(scope, "同步中")
        if family.family is CompanySyncFamily.FIELDS and family.result.changed_codes and now >= self._next_coverage_check:
            self._next_coverage_check = now + 30.0
            current = self._snapshot(self._read_fields, scope, "正式库", "同步中")
            if current is not None:
                self.report_coverage("同步中", current)

    def observe_financial_scoring(self, scope: CompanySyncRoundScope) -> None:
        if scope == self._scope and (current := self._snapshot(self._read_fields, scope, "正式库", "评分观测发布")) is not None:
            self.report_coverage("同步中", current)

    def start(self, requested: int) -> None:
        message = ProgressMessage(
            (
                ProgressField(f"本次请求总体 {requested}股"),
                ProgressField("核对固定轮次、请求账本和资料完整性，恢复本地断点。"),
            ),
            task=_COMPANY_ROUND_TASK,
            state="开始",
        )
        with self._lock:
            self._started_at = self._monotonic()
            self._last_message = message
            self._last_feedback = self._started_at
        self._report.register_observer("company", self._heartbeat, task_key="prepare")
        self._report(message)

    def report_coverage(
        self,
        phase: Literal["本轮开始", "同步中", "本轮收尾"],
        counts: CompanyFieldOutcomeCounts | None,
        previous: CompanyFormalCoverage | None = None,
    ) -> None:
        """Emit a read-only snapshot supplied by the orchestration boundary."""
        coverage = counts.coverage if counts is not None else None
        fields: tuple[ProgressField, ...]
        rows: tuple[ProgressRow, ...]
        fields = (ProgressField(phase), ProgressField("来源 本地正式公司库"))
        if phase == "本轮收尾" and coverage is None and self._last_coverage is not None:
            counts, verified_at = self._last_coverage
            coverage = counts.coverage
            age = ProgressDuration(self._monotonic() - verified_at)
            fields += (ProgressField(f"收尾未重新核对，以下为{age}前已核对的正式快照", ProgressLevel.WARNING),)
        elif counts is not None and coverage is not None:
            last_snapshot = self._last_coverage
            self._last_coverage = (counts, self._monotonic())
            if phase == "同步中" and last_snapshot is not None and last_snapshot[0].publication_hash == counts.publication_hash:
                return
        if self._scope is not None:
            fields += (ProgressField(f"本轮资料截止 {self._scope.cutoff.isoformat(timespec='seconds')}"),)
        if counts is not None:
            fields += (ProgressField(f"发布 {counts.publication_hash[:12]}"),)
        if coverage is None:
            fields += (ProgressField("正式字段缺失比例未核对", ProgressLevel.WARNING),)
            rows = ()
        else:
            fields += (
                ProgressField(f"固定总体{coverage.stocks}股"),
                ProgressField(f"完整财务与风险覆盖缺口{CompanyCoverageRate(coverage.recommendation_missing, coverage.recommendation_expected)}"
                    "（每股8项财务和3项风险覆盖）"),
            )
            if coverage.financial_scoring_stocks is not None:
                fields += (ProgressField(f"D25已发布评分观测{CompanyCoverageRate(coverage.financial_scoring_stocks, coverage.stocks)}股"),)
            if phase == "本轮收尾":
                fields += CompanyFormalCoverageSummary(coverage, previous)
            rows = tuple(replace(row, label=f"正式库·{row.label}") for row in CompanyFormalCoverageRows(coverage))
        self._report(ProgressMessage(fields, task=_COMPANY_COVERAGE_TASK, finished=phase == "本轮收尾",
            immediate=True, heartbeat=False, compact=True, rows=rows, stage_width=52))

    @contextmanager
    def activity(self, family: CompanySyncFamily) -> Iterator[None]:
        started_at = self._monotonic()
        with self._lock:
            if self._running is not None or self._finished:
                raise ValueError("company_sync_progress_activity_invalid")
            self._running = (family, started_at)
            timing = self._families[family]
            timing.operation, timing.operation_at, timing.step = None, None, None
        try:
            yield
        except (
            CompanySyncInterrupted, CompanySourceCancelled, CompanyInputValidationFailure, CompanySourceFailure,
            DownloadValidationFailure, CompanySourceBudgetError, UnconfirmedDirectoryRequestError,
        ):
            raise
        except (OSError, sqlite3.Error, RuntimeError, ValueError) as exc:
            if timing.operation is not None or family is CompanySyncFamily.FIELDS:
                operation = _operation_text(timing.operation) if timing.operation is not None else "本地字段核验"
                self._report(ProgressMessage(
                    (
                        *_step_fields(timing.step),
                        ProgressField(operation),
                        ProgressField(f"本次步骤异常 [{CompanyFailureCode(exc)}]，提交状态见续传核对", ProgressLevel.ERROR),
                    ),
                    task=_COMPANY_SOURCE_TASK, state="失败", immediate=True, heartbeat=False,
                ))
            raise
        finally:
            with self._lock:
                timing = self._families[family]
                timing.seconds = (timing.seconds or 0.0) + self._monotonic() - started_at
                self._running = None

    def advance(self, family: CompanySyncFamilyResult) -> None:
        failure = family.result.failure
        # The family projection retains older unfilled pages across successful steps.
        pending_directory = (
            family.family is CompanySyncFamily.ANNOUNCEMENTS
            and failure in COMPANY_DIRECTORY_TIMEOUTS
            and "announcement_directory_retry" in family.result.gaps
            and family.result.can_continue
            and family.unknown_attempts == 0
        )
        state: ProgressState = "处理中"
        if failure == "source_attempt_unconfirmed":
            state = "阻塞"
        elif failure and not pending_directory:
            state = "失败"
        with self._lock:
            if self._finished:
                return
            timing = self._families[family.family]
            previous_gaps = timing.latest.result.gaps if timing.latest is not None else ()
            previous_failure = timing.latest.result.failure if timing.latest is not None else None
            show_issues = failure != previous_failure or frozenset(family.result.gaps) != frozenset(previous_gaps)
            timing.acknowledged += 1
            timing.latest = family
            operation, step = timing.operation, timing.step
            timing.operation, timing.operation_at, timing.step = None, None, None
            now = self._monotonic()
            message = ProgressMessage(
                (
                    ProgressField("最近确认调度步"),
                    ProgressField(f"{_FAMILY_NAMES[family.family]} 第{family.steps}步"),
                    *_family_progress_fields(family),
                ),
                task=_COMPANY_ROUND_TASK,
                state="处理中",
            )
            self._last_message = message
            if not show_issues and now - self._last_feedback < 5.0:
                return
            self._last_feedback = now
        if show_issues:
            location: tuple[ProgressField, ...] = ()
            if failure and operation is not None and not pending_directory:
                location = (ProgressField(_operation_text(operation)),)
            action = (ProgressField("来源输入未通过接纳校验，保留原回执"),) if failure and (
                "supplier_input_rejected" in family.result.gaps) else ()
            message = replace(
                message, fields=(*_step_fields(step), *message.fields, *location,
                                 *_family_issue_fields(family, pending_directory=pending_directory), *action),
                state=state, immediate=True,
            )
        else:
            with self._lock:
                message = replace(message, fields=(*message.fields, *self._heartbeat_fields(now)))
        self._report(message)

    def finish(
        self,
        result: CompanySyncRoundResult,
        *,
        fields: CompanyFieldOutcomeCounts | None = None,
        previous: CompanyFieldOutcomeCounts | None = None,
        time_limit_seconds: float | None = None,
        step_limit: int | None = None,
    ) -> None:
        stopped_at = self._monotonic()
        financial_fresh = False
        pending = ""
        if self._scope == result.scope:
            fields = self._snapshot(self._read_fields, result.scope, "正式库", "本轮收尾") if result.publication_hash else None
            previous = self._initial_fields
            financial_fresh = self._sample_financial(result.scope, "本轮收尾")
            pending = self._pending_at_finish(result.scope)
            self._sample_capacity(result.scope, initial=False)
        elif self._scope is not None:
            self._select_scope(result.scope)
        with self._lock:
            if self._running is not None:
                raise ValueError("company_sync_progress_activity_unfinished")
            self._finished = True
            started_at = self._started_at
            confirmed_steps = sum(item.acknowledged for item in self._families.values())
            financial_batch = self._financial_batch
            requests = self._request_fields()
            ledger = self._requests if self._requests is not None and self._requests.round_id == result.round_id else None
            source = self._source_fields(stopped_at)
            directory = self._latest_directory
            source_rows = tuple(
                ProgressRow(f"来源库·{_FAMILY_NAMES[page.family]}", _download_fields(page))
                for page in self._pages.values()
            )
        self._report.finish_owner("company")
        request_current = tuple(family.family for family in result.families) == result.scope.families and all(
            family.source_calls is not None and family.unknown_attempts is not None for family in result.families
        )
        if result.paused or started_at is not None:
            self._report(BuildCompanyRoundFinishMessage(
                result,
                _COMPANY_ROUND_TASK,
                elapsed_seconds=stopped_at - started_at if started_at is not None else None,
                time_limit_seconds=time_limit_seconds,
                confirmed_steps=confirmed_steps,
                step_limit=step_limit,
                ledger=ledger,
                request_current=request_current,
            ))
        published = fields if fields is not None and fields.publication_hash == result.publication_hash else None
        coverage = published.coverage if published is not None else None
        former = previous.coverage if previous is not None else None
        if started_at is not None:
            if not request_current:
                requests = (ProgressField("终态累计待核，以下为最近账本确认", ProgressLevel.WARNING), *requests)
            self._report(ProgressMessage(
                requests, task=_COMPANY_REQUEST_TASK, finished=True, heartbeat=False, compact=True,
            ))
            self._report(ProgressMessage(
                (ProgressField("本轮收尾"), *source, ProgressField(pending or "已登记待分析篇数未核对"),
                    *(_download_fields(directory) if directory is not None else ())),
                task=_COMPANY_SOURCE_TASK, finished=True, heartbeat=False, compact=True, rows=source_rows, stage_width=52,
            ))
        if financial_batch is not None:
            batch, verified_at = financial_batch
            details = CompanyFinancialBatchTotals(batch)
            if self._scope is not None and not financial_fresh:
                age = ProgressDuration(self._monotonic() - verified_at)
                details = (ProgressField(f"收尾未重新核对，以下为{age}前的来源统计", ProgressLevel.WARNING), *details)
            self._report(ProgressMessage(
                details,
                task=ProgressTask("company", "financial_values", "来源库·东财财报字段"),
                rows=CompanyFinancialBatchRows(batch), finished=True, heartbeat=False, compact=True, stage_width=52,
            ))
        elif started_at is not None:
            self._report(ProgressMessage(
                (ProgressField("财报字段统计未核对", ProgressLevel.WARNING),),
                task=_COMPANY_SOURCE_TASK, finished=True, heartbeat=False, compact=True,
            ))
        for family in result.families:
            timing = self._families[family.family]
            details = (*_family_progress_fields(family), *_family_issue_fields(family), *_invocation_fields(timing, family.family))
            database = "正式库" if family.family is CompanySyncFamily.FIELDS else "来源库"
            if family.family is CompanySyncFamily.FIELDS:
                details += _published_field_totals(published)
                if published is not None and previous is not None:
                    details += (ProgressField(f"本次正式已核字段净增{published.verified - previous.verified:+d}项"),)
            self._report(ProgressMessage(
                details,
                task=ProgressTask("company", family.family.value, f"{database}·{_FAMILY_NAMES[family.family]}"),
                state=ProjectCompanyRoundFamilyStatus(family, result),
                finished=True,
                stage_elapsed_seconds=timing.seconds if timing.seconds is not None else "not_run",
            ))
        if started_at is not None or coverage is not None or self._last_coverage is not None:
            self.report_coverage("本轮收尾", published, former if coverage is not None else None)

    def _request_fields(self) -> tuple[ProgressField, ...]:
        latest = self._requests
        if latest is None:
            return (ProgressField("请求累计未核对"),)
        return (
            ProgressField(f"轮次{latest.round_id[:12]}"),
            ProgressField(f"本次新增{self._new_requests}次"),
            ProgressField(f"轮次累计{latest.used}次（不限次数）" if latest.limit is None
                          else f"轮次累计{latest.used}/{latest.limit}次"),
            ProgressField(f"未确认{latest.unknown}次"),
        )

    def _source_fields(self, now: float) -> tuple[ProgressField, ...]:
        pages = []
        for family in (CompanySyncFamily.FINANCIAL, CompanySyncFamily.PLEDGE, CompanySyncFamily.UNLOCK):
            if family is CompanySyncFamily.FINANCIAL and self._financial_batch and self._financial_batch[0].market_prefix:
                batch = self._financial_batch[0]
                state = "逐股最新查询已闭合" if batch.pages_complete else "逐股最新查询中"
                value = f"{state}，已入库{batch.accepted_pages}页，已有报告{batch.latest_observed_stocks}/{batch.population}股"
            elif (page := self._pages.get(family)) is not None:
                value = f"{CompanyCoverageRate(page.accepted_pages, page.expected_pages)}页"
            else:
                value = "总页数待确认"
            pages.append(ProgressField(f"{_FAMILY_NAMES[family]} {value}"))
        elapsed = now - self._started_at if self._started_at is not None else 0.0
        throughput = (
            (ProgressField(f"本次目录新入库{self._accepted_directory_pages}页，平均"
                           f"{60 * self._accepted_directory_pages / elapsed:.2f}页/分"),)
            if elapsed > 0 and self._accepted_directory_pages else ()
        )
        return (
            *pages,
            *throughput,
            ProgressField(f"本次公告正文 下载{self._documents_downloaded}篇／复用{self._documents_reused}篇／"
                f"入库{self._documents_processed}篇"),
            *((ProgressField(f"已核无当前财务用途{len(self._unused_reports)}篇"),) if self._unused_reports else ()),
        )

    def _heartbeat_fields(self, now: float) -> tuple[ProgressField, ...]:
        material_age = (
            f"距最近入库 {ProgressDuration(now - self._last_material_at)}"
            if self._last_material_at is not None else "本次尚无来源入库回执"
        )
        details = [ProgressField(material_age), *self._source_fields(now)]
        directory = self._latest_directory
        if (directory is not None and directory.state in {"accepted", "recovered"}
            and directory.accepted_rows is not None and directory.expected_rows is not None
            and directory.accepted_rows < directory.expected_rows):
            remaining = directory.expected_rows - directory.accepted_rows
            estimate = ""
            if self._directory_sample is not None:
                baseline, started = self._directory_sample
                received = directory.accepted_rows - baseline
                if received > 0 and now > started:
                    seconds = ceil(remaining * (now - started) / received)
                    estimate = f"，按本段进度预计还需{ProgressDuration(seconds)}"
            details.append(ProgressField(f"最近目录分区 {_directory_scope(directory.partition)} 剩余{remaining}条{estimate}"))
        if self._pending is not None:
            details.append(ProgressField(f"本轮开始时已登记待分析{self._pending[0]}篇"))
        timing = self._families[CompanySyncFamily.FIELDS]
        elapsed = timing.seconds
        if self._running is not None and self._running[0] is CompanySyncFamily.FIELDS:
            elapsed = (elapsed or 0.0) + now - self._running[1]
        if elapsed is not None:
            latest = timing.latest
            step = ""
            if latest is not None:
                count = latest.result.accepted_inputs
                step = f"，最近确认第{latest.steps}步" + ("股数未核对" if count is None else f"核验{count}股")
            details.append(ProgressField(f"本次字段核验累计用时{ProgressDuration(elapsed)}{step}"))
        return (*details, *self._request_fields())

    def _heartbeat(self) -> ProgressMessage | None:
        with self._lock:
            now = self._monotonic()
            message = self._last_message
            if self._finished or message is None or now - self._last_feedback < 5.0:
                return None
            self._last_feedback = now
            details = self._heartbeat_fields(now)
            if self._running is None:
                return replace(message, fields=(*message.fields, *details), state="等待")
            family, started_at = self._running
            timing = self._families[family]
            if timing.operation_at is not None:
                started_at = timing.operation_at
            operation = _operation_text(timing.operation) if timing.operation is not None else _FAMILY_NAMES[family]
            current = ProgressField(f"当前执行 {operation} 已用 {ProgressDuration(now - started_at)}")
            return replace(message, fields=(current, *details, *message.fields), state="处理中", immediate=False)


def _invocation_fields(timing: _CompanyFamilyRun, family: CompanySyncFamily) -> tuple[ProgressField, ...]:
    if timing.seconds is None:
        description = (
            f"本次确认{timing.acknowledged}步，未派发族内作业"
            if timing.acknowledged else "本次未执行，沿用账本"
        )
        return (ProgressField(description),)
    duration = ProgressField(f"本次确认{timing.acknowledged}步，执行用时{timing.seconds:.2f}秒")
    if timing.latest is not None and family is CompanySyncFamily.FIELDS:
        return duration, ProgressField(f"本次最近确认核验{CompanyProgressQuantity(timing.latest.result.accepted_inputs)}股")
    return (duration,)


def _published_field_totals(fields: CompanyFieldOutcomeCounts | None) -> tuple[ProgressField, ...]:
    if fields is None:
        return (ProgressField("正式字段及待处理正文统计未核对", ProgressLevel.WARNING),)
    return (
        ProgressField(
            f"正式字段核实{fields.verified}项，有值待核{fields.present_unverified}项，"
            f"其他待核{fields.other_pending}项，已证未披露{fields.not_disclosed}项，不适用{fields.not_applicable}项"
        ),
        ProgressField(f"各股待处理正文合计{fields.pending_documents}篇次（正式库全发布）"),
    )


def _step_fields(step: _JournalStep | None) -> tuple[ProgressField, ...]:
    return () if step is None else (ProgressField(f"轮次{step[0][:12]} · {_FAMILY_NAMES[step[1]]}第{step[2]}步"),)


def _directory_scope(partition: DisclosurePartition) -> str:
    scope = f"巨潮·{_market_label(partition.market)} {partition.start}至{partition.end}"
    query = partition.query
    if query is None:
        return scope
    board = ShortProgressText(query.plate, 16) or "全板"
    codes = "、".join(item.code for item in query.securities[:3])
    suffix = f" 股票{codes}" if codes else ""
    return f"{scope} 板块{board}{suffix} 查询{CanonicalDigest(query)[:10]}"


def _operation_text(operation: CompanyDownloadOperation) -> str:
    target, kind = operation.target, operation.kind
    if kind == "pledge_snapshot":
        return "东财·确认质押快照日期"
    if isinstance(target, CompanyLatestFinancialQuery):
        group = f"定向查询{'、'.join(target.securities)}" if target.securities else "全市场按报告期倒序"
        return f"东财财务 {group} 第{target.page}页"
    if isinstance(target, StructuredCompanyQuery):
        return f"{_FAMILY_NAMES[operation.family]} {target.start}至{target.end} 第{target.page}页"
    if isinstance(target, DisclosurePartition):
        action = "恢复目录" if kind == "announcement_recover" else "目录"
        return f"{_directory_scope(target)} {action}第{target.page}页"
    if isinstance(target, CompanyDocumentDownloadTarget):
        action = "下载正文" if kind == "document_download" else f"提取正文（{_DOCUMENT_ROUTES[operation.route]}）"
        return f"{_source_label((target.source,))}·{action} 股票{target.code} 公告{ShortProgressText(target.official_id, 48)}"
    if isinstance(target, CompanyAnnualIncomeRequest):
        periods = "／".join(str(day) for day in target.report_dates)
        return f"东财·年度营收 股票{target.code} 报告期{periods}"
    if isinstance(target, CompanyFinancialReportRequest):
        return f"巨潮·核对财报目录 股票{target.code} 报告期{target.report_date} 披露或更新日{target.disclosed_at.date()}"
    return _FAMILY_NAMES[operation.family]


_DOCUMENT_ROUTES = {None: "本地", "standard": "标准", "ocr": "OCR", "limits": "扩展"}


def _raw_rows(rows: int | None, total: int | None) -> str:
    if total == 0:
        return "原始行0条，来源返回空集"
    return f"原始行{CompanyProgressQuantity(rows)}/{CompanyProgressQuantity(total)}条"


def _download_fields(
    event: CompanyStructuredDownloadProgress | CompanyDisclosureDownloadProgress
    | CompanyPledgeSnapshotProgress | CompanyAnnualIncomeDownloadProgress,
) -> tuple[ProgressField, ...]:
    if isinstance(event, CompanyStructuredDownloadProgress):
        state = "采集已闭合" if event.accepted_pages == event.expected_pages and event.accepted_rows == event.expected_rows else "采集中"
        return (
            ProgressField(f"{_FAMILY_NAMES[event.family]} {state}"),
            ProgressField(f"已入库{CompanyCoverageRate(event.accepted_pages, event.expected_pages)}页"),
            ProgressField(_raw_rows(event.accepted_rows, event.expected_rows)),
        )
    if isinstance(event, CompanyPledgeSnapshotProgress):
        return (ProgressField(f"东财质押 快照日期已确认 {event.day}"),)
    if isinstance(event, CompanyAnnualIncomeDownloadProgress):
        return (ProgressField(f"东财年度营收 股票{event.request.code} 已接纳{event.accepted_rows}条"),)
    location = _directory_scope(event.partition)
    if event.state == "split":
        return (ProgressField(f"最近目录动作 {location} 已拆分"),)
    if event.state == "reconciled":
        return (ProgressField(f"{location} 子查询覆盖已核对"), ProgressField(_raw_rows(event.accepted_rows, event.expected_rows)))
    state = "已恢复" if event.state == "recovered" else "已入库"
    total = max(1, ceil(event.expected_rows / event.partition.page_size)) if event.expected_rows is not None else None
    pages = f"{CompanyCoverageRate(event.partition.page, total)}页" if total is not None else f"{event.partition.page}页，总页数待确认"
    return (ProgressField(f"{location} {state} {pages}"), ProgressField(_raw_rows(event.accepted_rows, event.expected_rows)))


def _family_progress_fields(family: CompanySyncFamilyResult) -> tuple[ProgressField, ...]:
    accepted = (
        f"累计核验{CompanyProgressQuantity(family.accepted_inputs)}股次/{family.steps}步，累计变动{len(family.result.changed_codes)}股"
        if family.family is CompanySyncFamily.FIELDS
        else f"累计接纳输入{CompanyProgressQuantity(family.accepted_inputs)}项"
    )
    progress = ProgressField(
        f"{family.family.value} {accepted}，"
        f"本族请求预算已占用{CompanyProgressQuantity(family.source_calls)}，未知{CompanyProgressQuantity(family.unknown_attempts)}")
    if family.result.retry_after_seconds is not None:
        return progress, ProgressField(f"冷却{family.result.retry_after_seconds:g}秒后可复核，可随时取消")
    if family.family is CompanySyncFamily.ANNUAL_INCOME and family.result.business_complete and family.accepted_inputs == 0:
        return progress, ProgressField("本轮无待处理的合同营收任务。")
    return (progress,)


def _family_issue_fields(
    family: CompanySyncFamilyResult, *, pending_directory: bool = False,
) -> tuple[ProgressField, ...]:
    problem: tuple[ProgressField, ...] = ()
    if pending_directory:
        problem = (ProgressField(f"公告目录仍有超时页待补取 [{family.result.failure}]", ProgressLevel.WARNING),)
    elif family.result.failure is not None:
        problem = (ProgressField(f"错误 {family.result.failure}", ProgressLevel.ERROR),)
    fields = (
        ProgressField(f"缺口{len(family.result.gaps)}项"),
        *problem,
        *((ProgressField(f"缺口原因 {','.join(family.result.gaps)}", ProgressLevel.WARNING),) if family.result.gaps else ()),
    )
    reasons = tuple(dict.fromkeys(code for code in (family.result.failure, *family.result.gaps) if code is not None))
    explanations = tuple(text for code in reasons if (text := ExplainCompanyRoundReason(code)) is not None)
    if explanations:
        fields += (ProgressField(f"说明 {'。'.join(explanations)}。"),)
    return fields


def _market_label(market: str) -> str:
    return {"sse": "上交所", "szse": "深交所", "bse": "北交所"}[market]


__all__ = ["CompanyRoundProgress"]
