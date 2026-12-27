"""Reference preparation feedback for the shared sync command."""

from collections.abc import Callable
from dataclasses import replace
from threading import Lock

from trader.download.application.prepare_reference import ReferenceCalendarProgress
from trader.download.application.progress_message import ProgressField, ProgressLevel, ProgressMessage, ProgressTask
from trader.download.domain.history_sync import HistoryStCheckProgress
from trader.download.entrypoints.st_preparation_feedback import StPreparationFeedback

_CALENDAR_FAILURES = {
    "calendar:reference_cache_invalid": "参考缓存无效",
    "calendar:refresh_unavailable": "刷新来源不可用",
    "calendar:connection_failed": "连接失败",
    "calendar:coverage_reduced": "刷新结果未覆盖原有日期",
    "calendar:conflict": "刷新结果与同日发布记录冲突",
    "calendar:timeout": "请求超时",
}


class ReferencePreparationProgress:
    """Send reference, ST and calendar observations to the command's progress stream."""

    def __init__(self, report: Callable[[ProgressMessage], None]) -> None:
        self._report = report
        self._lock = Lock()
        self._st = StPreparationFeedback()
        self._st_summary_sent = False

    def report_preparation(self, message: ProgressMessage) -> None:
        if message.task == self._st.task:
            with self._lock:
                if message.state == "开始":
                    self._st_summary_sent = False
                    self._st.reset()
                    # Only a pending batch opens periodic reporting. Cache hits go straight to the summary.
                    message = replace(message, heartbeat=False)
                elif message.state == "完成":
                    if self._st_summary_sent:
                        return
                else:
                    message = replace(message, immediate=True)
        self._report(message)

    def report_st(self, observation: HistoryStCheckProgress) -> None:
        with self._lock:
            self._st_summary_sent = observation.summary is not None
            messages = self._st.messages(observation)
        for message in messages:
            self._report(message)

    def report_calendar(self, progress: ReferenceCalendarProgress) -> None:
        if progress.status == "reused":
            detail = "已尝试刷新，保留同日已发布日历" if progress.failure else "无需请求，本地复用有效缓存（保留原来源）"
            status = "本地复用"
        elif progress.status == "complete":
            detail, status = "已取得 1/1 份，待参考发布", "完成"
        else:
            detail, status = "进度 0/? 份（总数待确认）", "进行中"
        level = ProgressLevel.WARNING if progress.failure else ProgressLevel.NORMAL
        fields: tuple[ProgressField, ...] = (ProgressField(detail, level), ProgressField(f"结果 {status}", level))
        if progress.failure:
            reason = _CALENDAR_FAILURES.get(progress.failure, "刷新原因未核对")
            fields += (ProgressField(f"原因 交易日历：{reason}", level),)
        finished = progress.status != "running"
        self._report(ProgressMessage(
            fields, task=ProgressTask("参考", "交易日历", "/".join(progress.sources) + "交易日历"),
            state="完成" if finished else "处理中", finished=finished, immediate=True,
        ))


__all__ = ["ReferencePreparationProgress"]
