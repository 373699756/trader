"""A handoff or command exit fences stale heartbeat snapshots."""

from datetime import datetime
from threading import Event, Thread
from zoneinfo import ZoneInfo

from tests.helpers.download.company_round import CompanySyncRoundFixture
from trader.download.application.progress_message import ProgressField, ProgressMessage, ProgressTask
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.download.entrypoints.sync_progress import SyncProgress


def test_terminal_rejects_an_already_constructed_heartbeat_snapshot():
    messages = []
    shared = SyncProgress(messages.append, lambda: 0.0)
    report = CompanyRoundProgress(shared, lambda: 0.0)
    report.start(1)
    snapshot_ready, release = Event(), Event()

    def observer():
        snapshot = ProgressMessage(
            (ProgressField("过期进度"),), task=ProgressTask("company", "prepare", "公司轮次"), immediate=True,
        )
        snapshot_ready.set()
        assert release.wait(5)
        return snapshot

    shared.register_observer("company", observer, task_key="prepare")
    thread = Thread(target=shared.heartbeat)
    thread.start()
    try:
        assert snapshot_ready.wait(5)
        report.finish(CompanySyncRoundFixture(datetime(2026, 12, 27, tzinfo=ZoneInfo("Asia/Shanghai"))))
        count = len(messages)
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(messages) == count
    assert any(message.finished and message.task.key == "prepare" for message in messages)
    assert all("过期进度" not in field.text for message in messages for field in message.fields)
