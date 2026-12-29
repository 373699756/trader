"""A command counts newly committed requests while each fixed round keeps its own budget."""

from dataclasses import replace
from datetime import timedelta
from time import monotonic

import pytest

from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from tests.helpers.shared.configuration import SQLitePolicyFixture
from trader.download.domain.company_sync import (
    CompanySourceBudgetError,
    CompanySyncFamily,
    CompanySyncPhasePlan,
    CompanySyncPhaseState,
    CompanySyncRoundResult,
    CompanySyncStepResult,
)
from trader.download.entrypoints.company_evidence_progress import CompanyRoundProgress
from trader.download.entrypoints.sync_progress import SyncProgress
from trader.download.infra.company_sync_journal import SQLiteCompanySyncRoundJournal
from trader.infra.http_contracts import HttpAttempt, HttpRequest


def test_progress_adds_committed_calls_without_refilling_either_round(tmp_path):
    messages = []
    progress = CompanyRoundProgress(SyncProgress(messages.append, monotonic), monotonic)
    journal = SQLiteCompanySyncRoundJournal(
        tmp_path / "journal.sqlite3", sqlite_policy=SQLitePolicyFixture(), publication_identity=lambda: "",
        observe_requests=progress.observe_requests,
    )
    journal.initialize()
    family = CompanySyncFamily.ANNOUNCEMENTS
    plans = (CompanySyncPhasePlan(family, "a" * 64),)
    first = replace(SYNC_SCOPE, families=(family,))
    second = replace(first, cutoff=first.cutoff + timedelta(days=1))
    progress.start(len(first.codes))
    for scope, limit in ((first, 3), (second, 2)):
        round_id = journal.begin(scope, plans, max_source_calls=limit)
        progress.begin_scope(scope)
        journal.start(round_id, family, CompanySyncPhaseState("a" * 64, True))
        for page in range(limit):
            journal.authorize_request(HttpRequest("POST", f"https://example.test/page/{page}", 1))
            journal.observe_attempt(HttpAttempt("example.test", "POST", 0.2, 1, 200, ""))
        with pytest.raises(CompanySourceBudgetError):
            journal.authorize_request(HttpRequest("POST", "https://example.test/extra", 1))
        journal.finish(round_id, family, CompanySyncStepResult(True, False, pending_count=0))
        assert journal.source_calls(round_id) == limit and journal.can_refresh(round_id)
        if scope == first:
            journal.finish_refresh(round_id)
    current = journal.family(round_id, family)
    assert current is not None and current.unknown_attempts == 0
    progress.finish(CompanySyncRoundResult(round_id, second, (current,), False, False, ""))
    ledger = next(message for message in messages if message.task.key == "requests")
    text = " ".join(field.text for field in ledger.fields)
    assert "本次新增5次" in text and "轮次累计2/2次" in text and "未确认0次" in text
