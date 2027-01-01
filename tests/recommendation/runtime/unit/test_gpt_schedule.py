"""The market clock supplies only due slots, independently of quote and scoring cadence."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tests.helpers.recommendation.config_documents import RUNTIME_CONFIG, RuntimeDocument, WriteRuntimeConfig
from trader.infra.settings import ConfigurationError, LoadRuntimeSettings
from trader.recommendation.application.runtime.gpt_schedule import GptProgress, GptTask, PlanGptDay
from trader.recommendation.application.runtime.schedule import SHANGHAI
from trader.recommendation.infra.policy_settings import BuildGptDayPolicy

DAY = datetime(2027, 1, 4, tzinfo=SHANGHAI)


@pytest.fixture(scope="module")
def schedule():
    return BuildGptDayPolicy(LoadRuntimeSettings(RUNTIME_CONFIG, offline=True).gpt_schedule)


def _plan(schedule, hour, minute, progress=None, *, second=0):
    now = DAY.replace(hour=hour, minute=minute, second=second).astimezone(timezone.utc)
    return PlanGptDay(now, schedule, enabled=True, is_primary=True, is_trading_day=True, progress=progress)


@pytest.mark.parametrize(("key", "value"), [
    ("prepare_time", "09:30"), ("market_scan_time", "14:36"), ("publish_time", "14:46"),
    ("first_review_time", "14:20"), ("second_review_time", "14:57"), ("request_cutoff", "14:58"),
    ("news_times", ["09:35", "12:00", "14:20", "14:40"]),
    ("news_times", ["09:35", "13:15", "14:20", "14:43"]),
    ("news_times", ["9:35", "13:15", "14:20", "14:40"]),
    ("news_times", ["09:35", "13:15", "14:20"]),
    ("market_batch_size", 101), ("review_batch_size", 3), ("review_batch_limit", 13),
    ("review_batch_limit", 11), ("hotspot_stock_limit", 3), ("top_k", True), ("event_search_limit", 9),
])
def test_schedule_rejects_bad_order_lunch_and_capacity(tmp_path, key, value):
    raw = RuntimeDocument()
    raw["gpt"].update({"enabled": True, key: value})
    with pytest.raises(ConfigurationError):
        LoadRuntimeSettings(WriteRuntimeConfig(tmp_path, raw), offline=True)


def test_disabled_preview_and_nontrading_plans_never_dispatch(schedule):
    for enabled, primary, trading in ((False, True, True), (True, False, True), (True, True, False)):
        plan = PlanGptDay(
            DAY.replace(hour=14, minute=36), schedule, enabled=enabled, is_primary=primary, is_trading_day=trading
        )
        assert not plan.slots
        assert plan.prepare_at == (DAY.replace(hour=8) if trading else None)
    with pytest.raises(ValueError, match="timezone-aware"):
        PlanGptDay(datetime(2027, 1, 4), schedule, enabled=True, is_primary=True, is_trading_day=True)


@pytest.mark.parametrize(("hour", "minute", "state"), [
    (8, 0, "before_open"), (11, 30, "lunch"), (12, 15, "lunch"),
    (14, 57, "cutoff"), (15, 0, "after_close"), (15, 1, "after_close"),
])
def test_closed_windows(schedule, hour, minute, state):
    plan = _plan(schedule, hour, minute)
    assert plan.state == state and plan.slots == ()


def test_missed_news_coalesces_and_completed_slots_survive_restart(schedule):
    progress = GptProgress(DAY.date(), scan_seconds=300, final_seconds=60)
    slots = _plan(schedule, 14, 36, progress).slots
    assert [item.task for item in slots] == [GptTask.NEWS, GptTask.MARKET_SCAN, GptTask.FIRST_REVIEW]
    assert slots[0].scheduled_at == DAY.replace(hour=14, minute=20)
    assert slots[0].deadline_at == DAY.replace(hour=14, minute=40)
    completed = replace(progress, finished=frozenset(slot.task_id for slot in slots))
    assert _plan(schedule, 14, 37, completed).slots == ()
    assert [item.task for item in _plan(schedule, 14, 40, completed).slots] == [GptTask.NEWS]
    assert GptTask.MARKET_SCAN not in [item.task for item in _plan(schedule, 14, 37, progress).slots]
    assert _plan(schedule, 9, 35).slots[0].deadline_at == DAY.replace(hour=11, minute=30)


def test_finals_require_same_day_coverage_and_time_until_publication(schedule):
    progress = GptProgress(DAY.date(), scan_complete=True, baseline_complete=True, final_seconds=15)
    tasks = _plan(schedule, 14, 42, progress).slots
    assert [slot.task for slot in tasks] == [GptTask.NEWS, GptTask.FINAL_TOMORROW, GptTask.FINAL_D25]
    restart = replace(progress, finished=frozenset(item.task_id for item in tasks[:2]))
    assert [slot.task for slot in _plan(schedule, 14, 44, restart).slots] == [GptTask.FINAL_D25]
    assert not _plan(schedule, 14, 44, restart, second=59).slots
    yesterday = replace(progress, trade_date=DAY.date() - timedelta(days=1))
    assert [i.task for i in _plan(schedule, 14, 42, yesterday).slots] == [GptTask.NEWS, GptTask.FIRST_REVIEW]
    late = _plan(schedule, 14, 46)
    assert late.state == "read_originals" and [i.task for i in late.slots] == [GptTask.NEWS, GptTask.FIRST_REVIEW]
    assert _plan(schedule, 14, 45, restart).state == "read_originals"
    assert not _plan(schedule, 14, 50, restart).slots
    changed = replace(restart, review_changed=True)
    assert [i.task for i in _plan(schedule, 14, 50, changed).slots] == [GptTask.SECOND_REVIEW]
