"""Group ST check failures for one reference preparation without hiding the first diagnostic."""

from collections import Counter

from trader.download.application.progress_message import ProgressField, ProgressLevel, ProgressMessage, ProgressTask
from trader.download.domain.history_sync import HistoryStCheckFailure, HistoryStCheckProgress
from trader.infra.progress_format import ShortProgressText

_REASONS = {
    "http_403": "请求被拒绝",
    "http_429": "请求过于频繁",
    "history_st_timeout": "超时",
    "history_st_connection_failed": "连接失败",
    "history_st_decode_failed": "解码失败",
    "history_st_name_history_missing": "缺少更名历史字段",
}


def _first_failure(failure: HistoryStCheckFailure) -> ProgressMessage:
    label = _REASONS.get(failure.reason, "核验异常")
    return ProgressMessage(tuple(ProgressField(value, ProgressLevel.WARNING) for value in (
        "来源 新浪", f"股票 {failure.code} {ShortProgressText(failure.name, 20)}",
        f"{label}，原因码 {failure.reason}", f"诊断 {failure.diagnostic}",
        f"尝试 {failure.attempts}/{failure.maximum_attempts}",
        f"核验累计 {failure.elapsed_seconds:.3f}秒", f"单次超时上限 {failure.timeout_seconds:.3f}秒",
        "结果 待核unknown，继续下载", "后续 不阻断本轮同步，下次ST核验重查", "同类仅显示首例",
    )), task=ProgressTask("参考", "ST单股核验", "ST单股核验"), state="失败", finished=True,
       stock_failure_code=failure.code, immediate=True, heartbeat=False)


class StPreparationFeedback:
    task = ProgressTask("参考", "ST资格", "ST资格")

    def __init__(self) -> None:
        self._empty = 0
        self._failures: Counter[str] = Counter()

    def reset(self) -> None:
        self._empty = 0
        self._failures.clear()

    def messages(self, observation: HistoryStCheckProgress) -> tuple[ProgressMessage, ...]:
        messages = []
        for failure in observation.failures:
            if failure.is_empty_history:
                self._empty += 1
                continue
            self._failures[failure.reason] += 1
            if self._failures[failure.reason] == 1:
                messages.append(_first_failure(failure))
        messages.append(self._progress(observation))
        if observation.summary is not None:
            self.reset()
        return tuple(messages)

    def _progress(self, observation: HistoryStCheckProgress) -> ProgressMessage:
        summary = observation.summary
        if summary is None:
            fields = [
                ProgressField(f"已核验 {observation.processed}/{observation.total}股"),
                ProgressField(f"已保存 {observation.persisted}股"),
            ]
            if observation.request_limit is not None:
                fields.append(ProgressField(f"并发上限 {observation.request_limit}"))
        else:
            fields = [
                ProgressField(f"总计 {summary.total}股"),
                ProgressField(f"排除 {summary.ever_st}股"),
                ProgressField(f"放行 {summary.clear + summary.unknown}股（非ST {summary.clear}股，待核 {summary.unknown}股）"),
            ]
        if self._failures:
            counts = "，".join(f"{_REASONS.get(reason, reason)} {count}股" for reason, count in self._failures.most_common())
            fields.append(ProgressField(f"核验异常 {self._failures.total()}股（{counts}）", ProgressLevel.WARNING))
        if summary is None:
            return ProgressMessage(tuple(fields), task=self.task, heartbeat_interval_seconds=30.0, throttle_to_heartbeat=True)
        if self._empty:
            fields.append(ProgressField(f"曾用名为空 {self._empty}股"))
        if observation.reused_empty_histories:
            fields.append(ProgressField(f"复用当日空历史 {observation.reused_empty_histories}股"))
        if observation.check_report_unreadable:
            fields.append(ProgressField("ST检查记录不可读，未复用空历史", ProgressLevel.WARNING))
        if observation.check_report_unsaved:
            fields.append(ProgressField("本轮ST检查记录未保存", ProgressLevel.WARNING))
        if summary.unknown:
            empty = self._empty + observation.reused_empty_histories
            if empty and not observation.check_report_unsaved:
                follow_up = "空历史次日重查" + ("，其他待核下次重查" if summary.unknown > empty else "")
                fields.append(ProgressField(follow_up, ProgressLevel.WARNING))
            else:
                fields.append(ProgressField("待核下次重查", ProgressLevel.WARNING))
        fields.append(ProgressField("来源 本地缓存（原来源 新浪）" if observation.cache_only else "来源 新浪"))
        return ProgressMessage(tuple(fields), task=self.task, state="完成", finished=True)
