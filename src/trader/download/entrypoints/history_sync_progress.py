"""Compact human-readable stderr projection for interactive history synchronization."""

from __future__ import annotations

from trader.infra.progress_format import ProgressDuration

import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Lock

from trader.download.application.progress_message import (
    ProgressLevel,
    ProgressMessage,
    ProgressState,
    ProgressTask,
)
from trader.download.infra.progress_projection import (
    FormatProgressField,
    ProgressNumber,
)
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.application.stock_download_progress import StockDownloadProgress
from trader.download.infra.progress_projection import FormatStockDownloadProgress
from trader.download.domain.history_maintenance import HistoryMaintenanceStatus
from trader.download.domain.history_supplier_failure import BAOSTOCK_BLACKLIST_REASONS, HISTORY_SUPPLIER_PENDING_REASONS
from trader.download.domain.history_sync import HistorySyncProgress, HistorySyncProgressStage, HistorySyncProgressState
from trader.download.entrypoints.history_download_display import HistoryDownloadDisplay
from trader.download.infra.terminal_progress import TerminalDownloadProgress

_STAGE_LABELS: dict[HistorySyncProgressStage, str] = {
    "initializing": "初始化",
    "disk_profile": "历史磁盘",
    "loading_context": "加载上下文",
    "supplier_login": "供应商登录",
    "supplier_calendar": "交易日历",
    "supplier_universe": "股票总体",
    "supplier_industry": "行业快照",
    "supplier_daily_raw": "未复权日线",
    "supplier_daily_qfq": "前复权日线",
    "supplier_routing": "下载来源",
    "tencent_history": "Tencent下载",
    "history_st_reference": "历史ST名单",
    "history_published_gaps": "活动历史缺口",
    "baostock_repair": "BaoStock补缺",
    "history_gap_inventory": "统计历史缺口",
    "persisting_partitions": "正式月库提交",
    "preparing_partitions": "准备月分片",
    "downloading_codes": "股票下载",
    "preparing_publication": "发布准备",
    "checking_partitions": "年库变更检查",
    "sealing_partitions": "数据库文件校验",
    "publishing_snapshot": "发布快照",
    "confirming_download": "下载断点提交",
    "synchronization": "同步流程",
}
_STATE_LABELS: dict[HistorySyncProgressState, ProgressState] = {
    "started": "开始",
    "waiting": "等待",
    "retrying": "重试",
    "obtained": "处理中",
    "completed": "完成",
    "failed": "失败",
    "cancelled": "取消",
}
_ITEM_LABELS: dict[HistorySyncProgressStage, str] = {
    "disk_profile": "类型",
    "supplier_calendar": "日期范围",
    "supplier_industry": "股票代码",
    "supplier_daily_raw": "股票",
    "supplier_daily_qfq": "股票",
    "downloading_codes": "股票",
    "tencent_history": "股票",
    "persisting_partitions": "月份",
    "sealing_partitions": "数据库",
    "checking_partitions": "数据库",
    "history_published_gaps": "月份",
    "baostock_repair": "股票",
}
_VERIFICATION_STAGES = frozenset({"checking_partitions", "sealing_partitions"})
_RESULT_LABELS = {
    "completed": "同步完成",
    "already_current": "已是最新",
    "already_running": "已有同步运行",
    "cancelled": "同步已取消",
    "blocked": "同步阻塞",
    "failed": "同步失败",
}
_COUNT_STAGES = frozenset(
    {
        "history_st_reference",
        "history_published_gaps",
        "baostock_repair",
        "downloading_codes",
        "tencent_history",
        "persisting_partitions",
        "sealing_partitions",
        "checking_partitions",
        "supplier_industry",
    }
)
_DAILY_STAGES = frozenset({"supplier_daily_raw", "supplier_daily_qfq"})
_LOCAL_PREPARATION_LABELS = {
    "catalog_schema": "初始化历史控制库",
    "published_state": "读取历史发布与断点",
    "planning_tasks": "规划历史下载任务",
    "resuming_tasks": "恢复历史下载任务",
    "saving_tasks": "保存历史下载任务",
    "repair_index": "读取历史修复索引",
    "replaying_repairs": "恢复历史价格修复",
    "reading_tasks": "读取历史下载任务",
    "reading_gaps": "读取历史价格缺口",
}


@dataclass(frozen=True)
class _TencentRequestTotals:
    calls: int = 0
    failures: int = 0
    retries: int = 0
    seconds: float = 0.0

    def add(self, progress: HistorySyncProgress) -> _TencentRequestTotals:
        return _TencentRequestTotals(
            self.calls + 1,
            self.failures + int(progress.state == "failed"),
            self.retries + int(progress.attempt > 1),
            self.seconds + progress.call_elapsed_seconds,
        )

    def summarize(self, label: str) -> str:
        return f"{label} HTTP累计 {self.seconds:.3f}秒 {self.calls}次 失败{self.failures} 同端重试{self.retries}"


def _reuse_summary_parts(progress: HistorySyncProgress) -> tuple[str, ...]:
    if (
        progress.stage == "tencent_history"
        and progress.current_item is not None
        and progress.supplier_source is None
        and progress.state != "failed"
    ):
        return ("无新增或缺口，复用",)
    return ()


def _summary_parts(progress: HistorySyncProgress) -> tuple[str, ...]:
    if progress.tencent_summary is not None:
        parts = _download_summary_parts(progress)
        if progress.pipeline is not None:
            pipeline = progress.pipeline
            parts += (
                f"网络累计 {ProgressDuration(pipeline.download_seconds)}",
                f"恢复读库累计 {ProgressDuration(pipeline.read_seconds)}",
                f"校验累计 {ProgressDuration(pipeline.validation_seconds)}",
                f"落库累计 {ProgressDuration(pipeline.write_seconds)}",
                f"回压 {ProgressDuration(pipeline.backpressure_seconds)}",
            )
        return parts
    if progress.pipeline is not None:
        pipeline = progress.pipeline
        return (
            f"任务已处理 {ProgressNumber(pipeline.downloaded_codes)}/{ProgressNumber(progress.total_units)}",
            f"本轮网络返回 {ProgressNumber(pipeline.network_completed_codes)}股",
            f"本轮本地复用 {ProgressNumber(pipeline.reused_codes)}股",
            f"已确认 {ProgressNumber(progress.completed_units)}/{ProgressNumber(progress.total_units)}",
            f"待确认 {ProgressNumber(pipeline.queued_codes - pipeline.writing_codes)}股",
            f"提交中 {ProgressNumber(pipeline.writing_codes)}股",
        )
    return _download_summary_parts(progress)


def _download_summary_parts(progress: HistorySyncProgress) -> tuple[str, ...]:
    if progress.state == "obtained":
        return ("获取成功，待落库",)
    if progress.required_free_bytes is not None:
        return (f"保守可用空间需求 {progress.required_free_bytes / 1024**3:.2f} GiB",)
    if progress.cache_hit is not None:
        parts: tuple[str, ...] = ("缓存复用" if progress.cache_hit else "供应商查询",)
        if progress.industry_missing_codes is not None:
            parts += (f"缺行业 {ProgressNumber(progress.industry_missing_codes)} 股",)
        return parts
    if progress.tencent_summary is not None:
        summary = progress.tencent_summary
        return (
            f"完整 {ProgressNumber(summary.succeeded_codes)} 股",
            f"部分 {ProgressNumber(summary.partial_codes)} 股",
            f"失败 {ProgressNumber(summary.failed_codes)} 股",
            f"其中待重试 {ProgressNumber(summary.pending_codes)} 股",
            f"其中本地复用 {ProgressNumber(summary.reused_codes)} 股",
            f"重叠冲突 {ProgressNumber(summary.overlap_conflicts)} 股",
            f"其它失败 {ProgressNumber(summary.other_failures)} 股",
        )
    if progress.gap_summary is not None:
        gap_summary = progress.gap_summary
        return (
            f"价格对待补 {ProgressNumber(gap_summary.price_pair_cells)} 股日",
            f"本轮Tencent失败 {ProgressNumber(gap_summary.failed_codes)} 股",
        )
    if progress.repair_summary is not None:
        repair = progress.repair_summary
        notice: tuple[str, ...] = ()
        if progress.failure_reason in BAOSTOCK_BLACKLIST_REASONS:
            notice = (
                "BaoStock 返回黑名单（10001011），本轮补缺已停止",
                f"剩余 {ProgressNumber(progress.total_units - progress.completed_units)} 股未请求",
            )
        return notice + (
            f"已尝试 {ProgressNumber(repair.attempted)} 股",
            f"已修复 {ProgressNumber(repair.repaired)} 股",
            f"未修复 {ProgressNumber(repair.attempted - repair.repaired)} 股",
            f"旧缺口不重试 {ProgressNumber(repair.skipped)} 股",
            f"供应商累计 {repair.supplier_seconds:.3f}秒",
            f"查来源 {repair.source_seconds:.3f}秒",
            f"尾窗合并前读取 {repair.price_read_seconds:.3f}秒、替换前读取 {repair.recheck_read_seconds:.3f}秒"
            f"（其中开库 {repair.connection_seconds:.3f}、查询 {repair.query_seconds:.3f}、解码 {repair.decode_seconds:.3f}秒）",
            f"窗口校验 {repair.qualification_seconds:.3f}秒",
            f"替换落库与回放 {repair.persistence_seconds:.3f}秒",
        )
    if progress.st_summary is not None:
        st_summary = progress.st_summary
        return (
            f"已核实非ST {ProgressNumber(st_summary.clear)}",
            f"当前或曾ST排除 {ProgressNumber(st_summary.ever_st)}",
            f"待核继续下载 {ProgressNumber(st_summary.unknown)}",
        )
    return _reuse_summary_parts(progress)


def _price_coverage_parts(progress: HistorySyncProgress) -> tuple[str, ...]:
    coverage = progress.price_coverage
    if coverage is None:
        return ()
    return (
        f"raw {ProgressNumber(coverage.raw)}/{ProgressNumber(coverage.expected)}",
        f"qfq {ProgressNumber(coverage.qfq)}/{ProgressNumber(coverage.expected)}",
        f"配对 {ProgressNumber(coverage.paired)}/{ProgressNumber(coverage.expected)}",
    )


class StderrHistorySyncProgress:
    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic, report: SyncProgress | None = None) -> None:
        self._lock = Lock()
        self._output = report or SyncProgress(TerminalDownloadProgress(), monotonic)
        self._stock_counts: tuple[int, int] | None = None
        self._repair_counts: tuple[int, int] | None = None
        self._daily_stage: HistorySyncProgressStage | None = None
        self._last_progress: tuple[HistorySyncProgressStage, str | None] | None = None
        self._specific_failure: tuple[HistorySyncProgressStage, str | None] | None = None
        self._route: HistorySyncProgress | None = None
        self._verification_updates: dict[HistorySyncProgressStage, HistorySyncProgress] = {}
        self._loading_context = False
        self._industry_completion: HistorySyncProgress | None = None
        self._download_display = HistoryDownloadDisplay(monotonic)
        self._download_failures: set[tuple[str | None, str | None]] = set()
        self._raw_requests = _TencentRequestTotals()
        self._qfq_requests = _TencentRequestTotals()
        self._output.register_observer("history", self.heartbeat_message, task_key="prices")

    def heartbeat_message(self) -> ProgressMessage | None:
        with self._lock:
            return self._download_display.heartbeat_message()

    def publish(self, progress: HistorySyncProgress) -> None:
        with self._lock:
            self._publish(progress)

    def run(self, operation: Callable[[], HistoryMaintenanceStatus]) -> HistoryMaintenanceStatus:
        try:
            result = operation()
            self.publish_result(result)
            return result
        finally:
            self._output.finish_owner("history")

    def _publish(self, progress: HistorySyncProgress) -> None:
        if progress.stage in _DAILY_STAGES and progress.supplier_source == "tencent":
            if progress.stage == "supplier_daily_raw":
                self._raw_requests = self._raw_requests.add(progress)
            else:
                self._qfq_requests = self._qfq_requests.add(progress)
            return
        if progress.stage == "loading_context":
            if progress.state == "started":
                self._loading_context = True
                self._industry_completion = None
            elif progress.state in {"completed", "failed", "cancelled"}:
                completion = self._industry_completion
                self._loading_context = False
                self._industry_completion = None
                if progress.state == "completed" and completion is not None:
                    self._publish(completion)
                self._output.finish(ProgressTask("history", "supplier_industry", _STAGE_LABELS["supplier_industry"]))
        if progress.stage == "baostock_repair":
            self._repair_counts = (progress.completed_units, progress.total_units)
            if progress.current_item is not None or progress.state == "completed":
                self._finish_daily_stage()
        repair_retry = (
            progress.stage in _DAILY_STAGES and self._repair_counts is not None and progress.state == "retrying"
        )
        if progress.stage in _DAILY_STAGES and self._repair_counts is not None and not repair_retry:
            return
        if progress.stage in _DAILY_STAGES:
            if self._daily_stage != progress.stage:
                self._finish_daily_stage()
            self._daily_stage = progress.stage
        if (
            progress.stage == "persisting_partitions" and progress.state == "waiting"
            and progress.current_item is None and progress.completed_units == 0 and progress.total_units == 1
            and progress.failure_reason is None and progress.failure_detail is None
        ):
            return
        if progress.stage == "supplier_routing":
            self._route = progress
        if progress.stage in {"downloading_codes", "tencent_history"}:
            self._stock_counts = (progress.completed_units, progress.total_units)
        self._last_progress = (progress.stage, progress.current_item)
        self._record_failure(progress)
        industry_completion_pending = False
        if progress.stage == "supplier_industry" and self._loading_context:
            if progress.state in {"failed", "retrying", "cancelled"} or progress.failure_reason is not None or progress.failure_detail is not None:
                self._industry_completion = None
            elif progress.state == "completed" and progress.completed_units == progress.total_units:
                self._industry_completion = progress
                if progress.current_item == "capco":
                    return
                industry_completion_pending = True
        if self._should_suppress(progress):
            return
        verification_started_before = progress.stage in self._verification_updates
        if self._suppress_unchanged_verification(progress):
            return
        if progress.stage == "tencent_history" and progress.state == "failed" and progress.current_item is None:
            self._download_display.finish()
        if progress.stage == "tencent_history" and (
            progress.pipeline is not None or progress.request is not None or progress.state in {"started", "cancelled"}
        ):
            message = self._download_display.update(progress)
            if message is None and progress.state == "waiting" and progress.request is None:
                message = self._download_display.heartbeat_message()
            if message is not None:
                self._output(message)
            if progress.tencent_summary is None:
                diagnostic = progress.failure_reason is not None or progress.price_coverage is not None and progress.price_coverage.missing
                identity = progress.current_item, progress.failure_reason
                if diagnostic and progress.current_item is not None and identity not in self._download_failures:
                    self._download_failures.add(identity)
                    self._output(self._stock_download_line(progress))
                return
        if (
            progress.stage == "tencent_history"
            and progress.current_item is not None
            and (
                progress.pipeline is None or progress.failure_reason is not None
                or progress.failure_detail is not None
                or progress.price_coverage is not None and progress.price_coverage.missing
            )
        ):
            message = self._stock_download_line(progress)
            self._output(message)
            return
        parts = self._progress_parts(progress)
        key = progress.current_item or "initializing" if progress.stage == "initializing" else progress.stage
        label = _LOCAL_PREPARATION_LABELS.get(key, _STAGE_LABELS[progress.stage])
        if progress.stage == "tencent_history":
            key = "prices"
        level = _progress_level(progress)
        self._output(
            ProgressMessage(
                tuple(
                    FormatProgressField(
                        part,
                        0,
                        level=level
                        if index == 2
                        or (progress.failure_reason is not None and part == f"错误 {progress.failure_reason}")
                        else ProgressLevel.NORMAL,
                    )
                    for index, part in enumerate(parts)
                ),
                task=ProgressTask("history", key, label),
                state="处理中" if industry_completion_pending
                      or progress.state == "completed" and progress.stage in _COUNT_STAGES and progress.completed_units < progress.total_units
                      or progress.stage in _VERIFICATION_STAGES and progress.state == "started" and verification_started_before
                      else _STATE_LABELS[progress.state],
                immediate=progress.stage == "baostock_repair" or progress.stage in _VERIFICATION_STAGES,
                heartbeat=not repair_retry and progress.stage not in _VERIFICATION_STAGES and progress.stage != "loading_context",
                heartbeat_interval_seconds=30.0 if progress.stage == "supplier_industry" else 5.0,
                finished=not industry_completion_pending and (progress.stage == "baostock_repair"
                         or progress.failure_reason in BAOSTOCK_BLACKLIST_REASONS
                         or progress.state == "completed" and (progress.stage not in _COUNT_STAGES or progress.completed_units == progress.total_units)
                         or progress.state == "cancelled"),
            )
        )

    def _suppress_unchanged_verification(self, progress: HistorySyncProgress) -> bool:
        if progress.stage not in _VERIFICATION_STAGES:
            return False
        if progress.state in {"failed", "retrying", "cancelled"}:
            return False
        previous = self._verification_updates.get(progress.stage)
        if previous is not None and (previous.completed_units, previous.total_units) == (progress.completed_units, progress.total_units):
            terminal = progress.state == "completed" and progress.completed_units == progress.total_units
            if not terminal or previous.state == "completed":
                return True
        self._verification_updates[progress.stage] = progress
        return False

    def _stock_download_line(self, progress: HistorySyncProgress) -> ProgressMessage:
        code = progress.current_item
        if code is None:
            raise ValueError("stock download progress requires a stock code")
        coverage = progress.price_coverage
        target = coverage.expected if coverage is not None else progress.requested_sessions
        source_download = progress.supplier_source == "tencent"
        if not source_download:
            coverage = None
            target = None
        if progress.failure_reason in HISTORY_SUPPLIER_PENDING_REASONS:
            result = "待重试"
        elif progress.failure_reason is not None:
            result = "失败"
        elif not source_download:
            result = "复用"
        elif coverage is not None and coverage.missing:
            result = "部分"
        else:
            result = "合格"
        extra = (
            f"本次请求 {progress.requested_sessions or 0}日",
            *((f"请求窗口 {progress.requested_from}～{progress.requested_to}",) if progress.requested_from else ()),
            *_reuse_summary_parts(progress),
            *((f"诊断 {progress.failure_detail}",) if progress.failure_detail else ()),
            *(("旧窗来自 BaoStock，腾讯整窗复查未到 20 个交易日，不能跨源追加前复权价",)
              if progress.failure_reason == "price_source_basis_conflict" else ()),
            *(("后续 保留缺口，继续后续股票；补缺依现有策略",) if progress.failure_reason else ()),
        )
        message = FormatStockDownloadProgress(
            StockDownloadProgress(
                command="sync history",
                completed=progress.completed_units,
                total=progress.total_units,
                code=code,
                name=progress.current_name,
                action="Tencent下载" if source_download else "本地复用",
                result=result,
                target=target,
                raw=coverage.raw if coverage is not None else None,
                qfq=coverage.qfq if coverage is not None else None,
                paired=coverage.paired if coverage is not None else None,
                missing=coverage.missing if coverage is not None else None,
                inferred_suspended=coverage.inferred_suspended if coverage is not None else 0,
                reason=progress.failure_reason or ("无新增日期且无待补缺口" if not source_download else "无"),
                extra=extra,
            ),
        )
        if progress.pipeline is not None or progress.request is not None:
            return replace(message, immediate=True)
        return message

    def _record_failure(self, progress: HistorySyncProgress) -> None:
        if progress.state == "completed" and (
            self._specific_failure == self._last_progress
            or progress.stage.startswith("supplier_")
            and self._specific_failure is not None
            and self._specific_failure[0].startswith("supplier_")
        ):
            self._specific_failure = None
        elif progress.state == "failed" and (
            self._specific_failure is None
            or progress.stage.startswith("supplier_")
            or progress.failure_detail is not None
        ):
            self._specific_failure = self._last_progress

    def _should_suppress(self, progress: HistorySyncProgress) -> bool:
        if progress.stage in _DAILY_STAGES and progress.state == "completed":
            self._output.finish(ProgressTask("history", progress.stage, _STAGE_LABELS[progress.stage]))
        return progress.stage == "supplier_routing" or (
            progress.stage in _DAILY_STAGES and progress.state == "completed"
        ) or (
            progress.stage == "loading_context" and progress.state == "failed"
            and self._specific_failure is not None
        )

    def _finish_daily_stage(self) -> None:
        if self._daily_stage is not None:
            self._output.finish(ProgressTask("history", self._daily_stage, _STAGE_LABELS[self._daily_stage]))
            self._daily_stage = None

    def _progress_parts(self, progress: HistorySyncProgress) -> list[str]:
        parts: list[str] = []
        if progress.stage in _COUNT_STAGES and progress.failure_detail is None:
            parts.append(
                f"{ProgressNumber(progress.completed_units)}/{ProgressNumber(progress.total_units)}"
                if progress.stage == "tencent_history"
                else _format_count(progress.completed_units, progress.total_units)
            )
        if progress.stage == "initializing" and progress.total_units > 1:
            parts.append(f"股票 {_format_count(progress.completed_units, progress.total_units)}")
        compact_pipeline = progress.stage == "tencent_history" and progress.pipeline is not None
        if progress.current_item is not None and not compact_pipeline and not (
            progress.stage == "initializing" and progress.current_item in _LOCAL_PREPARATION_LABELS
        ):
            description = _item_description(progress.stage, progress.current_item)
            if description is not None:
                parts.append(description)
        if not compact_pipeline:
            parts.extend(_price_coverage_parts(progress))
        parts.extend(_summary_parts(progress))
        if progress.tencent_summary is not None and (self._raw_requests.calls or self._qfq_requests.calls):
            parts.extend((
                self._raw_requests.summarize("未复权"),
                self._qfq_requests.summarize("前复权"),
            ))
        if (
            progress.stage in {"downloading_codes", "tencent_history"}
            and (
                progress.supplier_source is not None
                or progress.stage == "downloading_codes"
                and self._route is not None
            )
            and progress.stage != "tencent_history"
        ):
            if progress.stage == "downloading_codes" and self._route is not None:
                source = "Tencent" if self._route.supplier_source == "tencent" else "BaoStock"
                requested = self._route.requested_sessions
            else:
                source = "Tencent" if progress.supplier_source == "tencent" else "BaoStock"
                requested = progress.requested_sessions
            parts.extend((f"来源 {source}", f"请求 {requested} 日"))
        if (
            progress.data_source is not None
            and progress.stage not in {"tencent_history", "baostock_repair"}
            and not any(part.startswith("来源 ") for part in parts)
        ):
            parts.append(f"来源 {progress.data_source}")
        if progress.stage in _DAILY_STAGES:
            counts = self._repair_counts if self._repair_counts is not None else self._stock_counts
            if counts is not None:
                parts.append(f"总进度 {_format_count(*counts)}")
        if progress.max_attempts > 1:
            parts.append(f"尝试 {progress.attempt}/{progress.max_attempts}")
        if progress.retry_delay_seconds is not None:
            parts.append(f"等待 {ProgressDuration(progress.retry_delay_seconds)} 后重试")
        if progress.call_elapsed_seconds > 0.0:
            parts.append(f"调用 {ProgressDuration(progress.call_elapsed_seconds)}")
        if progress.failure_reason is not None:
            parts.append(f"错误 {progress.failure_reason}")
        if progress.failure_detail is not None:
            parts.append(f"诊断 {progress.failure_detail}")
        return parts

    def _result_parts(self, status: HistoryMaintenanceStatus) -> list[str]:
        parts = [_RESULT_LABELS[status.state]]
        if status.state in {"completed", "already_current"} and status.unresolved_price_cells:
            parts[0] = "历史已发布" if status.published else "同步结束"
        if status.state == "failed":
            location = self._specific_failure
            if location is not None:
                stage, current_item = location
                parts.append(_STAGE_LABELS[stage])
                if current_item is not None:
                    description = _item_description(stage, current_item)
                    if description is not None:
                        parts.append(description)
            else:
                parts.append("故障位置未知")
        if status.state in {"failed", "blocked"}:
            if status.reason is not None:
                parts.append("停牌复核待续" if status.reason == "history_review_deferred" else f"错误 {status.reason}")
        if status.unresolved_price_cells:
            if status.state in {"completed", "already_current"}:
                parts.append("价格缺口待补")
                if status.reason in BAOSTOCK_BLACKLIST_REASONS:
                    parts.append("请联系 BaoStock 管理员解除黑名单（10001011），恢复访问后重跑 ./run.sh sync history")
            parts.append(f"未修复价格缺口 {status.unresolved_price_cells} 股日")
            if status.price_gap_summary is not None:
                summary = status.price_gap_summary
                parts.append(f"涉及 {summary.stocks} 股 | 日期 {summary.first_date}～{summary.last_date}")
                parts.extend(f"{item.reason} {item.cells} 股日" for item in summary.reasons)
        if status.industry_readiness is not None and not status.industry_readiness.ready:
            readiness = status.industry_readiness
            parts.append(f"历史行业整窗覆盖 {readiness.point_in_time_codes}/{readiness.requested_codes} 股")
            if readiness.failure_category is not None:
                parts.append(f"行业核验异常 {readiness.failure_category}")
        return parts

    def publish_result(self, status: HistoryMaintenanceStatus) -> None:
        with self._lock:
            self._download_display.finish()
            self._output.finish_owner("history")
        parts = self._result_parts(status)
        # Final persisted gap state supersedes recoverable per-attempt failures.
        level = _maintenance_result_level(status)
        self._output(
            ProgressMessage(
                tuple(
                    FormatProgressField(
                        part,
                        level=ProgressLevel.WARNING
                        if part.startswith(("历史行业整窗覆盖 ", "行业核验异常 "))
                        else level
                        if index == 1
                        or index == len(parts) - 1
                        or part == f"错误 {status.reason}"
                        or part == "价格缺口待补"
                        or part == f"未修复价格缺口 {status.unresolved_price_cells} 股日"
                        else ProgressLevel.NORMAL,
                    )
                    for index, part in enumerate(parts)
                ),
                task=ProgressTask("history", "result", "结果汇总"),
                state="失败" if status.state in {"failed", "blocked"} else "取消" if status.state == "cancelled"
                else "等待" if status.needs_retry else "完成",
                finished=True,
            )
        )


def _item_description(stage: HistorySyncProgressStage, item: str) -> str | None:
    if stage == "supplier_industry" and item == "capco":
        return None
    return f"{_ITEM_LABELS.get(stage, '当前')} {item}"


def _format_count(completed: int, total: int) -> str:
    percent = 100.0 if total == 0 else completed / total * 100.0
    return f"{ProgressNumber(completed)}/{ProgressNumber(total)} ({percent:6.2f}%)"


def _progress_level(progress: HistorySyncProgress) -> ProgressLevel:
    level = ProgressLevel.NORMAL
    if (
        progress.stage == "history_st_reference"
        and progress.completed_units < progress.total_units
        and progress.state == "completed"
    ):
        level = ProgressLevel.NORMAL
    elif progress.failure_reason in HISTORY_SUPPLIER_PENDING_REASONS or progress.state in {"retrying", "cancelled"}:
        level = ProgressLevel.WARNING
    elif progress.state == "failed":
        level = ProgressLevel.WARNING if progress.attempt < progress.max_attempts else ProgressLevel.ERROR
    elif progress.price_coverage is not None and progress.price_coverage.missing:
        level = ProgressLevel.WARNING
    elif progress.industry_missing_codes:
        level = ProgressLevel.WARNING
    elif progress.tencent_summary is not None:
        summary = progress.tencent_summary
        level = (
            ProgressLevel.ERROR
            if summary.failed_codes
            else (ProgressLevel.WARNING if summary.partial_codes or summary.pending_codes else ProgressLevel.SUCCESS)
        )
    elif progress.state == "completed":
        level = ProgressLevel.SUCCESS
    return level


def _maintenance_result_level(status: HistoryMaintenanceStatus) -> ProgressLevel:
    if status.state in {"failed", "blocked"}:
        return ProgressLevel.ERROR
    if status.state == "cancelled" or status.unresolved_price_cells:
        return ProgressLevel.WARNING
    if status.state in {"completed", "already_current"}:
        return ProgressLevel.SUCCESS
    return ProgressLevel.NORMAL


__all__ = ["StderrHistorySyncProgress"]
