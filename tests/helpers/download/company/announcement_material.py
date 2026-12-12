"""Commit source text under a fixed clock and exercise the ordinary company round."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from tests.helpers.download.company.sync_scope import SYNC_SCOPE
from trader.download.domain.company_evidence import CompanyDocumentExtraction, Disclosure
from trader.download.domain.company_sync import CompanySyncBudget, CompanySyncRoundResult
from trader.download.infra.company_sync_runtime import CompanySyncRuntime
from trader.infra.http_transport import RequestsHttpTransport

DISCLOSURE_DETAIL = "本公司将依照有关规定持续履行信息披露义务，相关内容请以本次正式公告为准。"
REPURCHASE_PLAN = "证券代码：600001 公告编号：2026-101\n关于回购股份的公告\n本公司拟回购股份，回购股份用于注销。" + DISCLOSURE_DETAIL
REPURCHASE_PROGRESS = "证券代码：600001 公告编号：2026-102\n关于回购股份进展的公告\n本公司就公告编号：2026-101所述方案披露实施进展。已实际回购股份占公司总股本的比例为0.2%，回购股份用于注销。" + DISCLOSURE_DETAIL


def CommitAnnouncement(
    runtime: CompanySyncRuntime,
    text: str,
    *,
    key: str = "investigation",
    title: str = "关于收到中国证券监督管理委员会立案告知书的公告",
    code: str = "600001",
    days: int = 1,
    when: datetime | None = None,
) -> Disclosure:
    item = Disclosure("cninfo", key, (code,), title, when if when is not None else SYNC_SCOPE.cutoff - timedelta(days=days),
        "https://static.cninfo.com.cn/finalpage/2026-11-16/one.PDF", hashlib.sha256((key + text).encode()).hexdigest())
    runtime.material.register_disclosures((item,))
    runtime.material.commit_document(item, CompanyDocumentExtraction(text, "text", b"p" * 32, "test_text"), SYNC_SCOPE.cutoff)
    return item


def RunAnnouncementRound(
    runtime: CompanySyncRuntime, transport: RequestsHttpTransport, *, steps: int = 80
) -> CompanySyncRoundResult:
    with transport:
        return runtime.run(SYNC_SCOPE.codes, SYNC_SCOPE.cutoff, CompanySyncBudget(100, 0, steps, 10),
            cancel_requested=lambda: False, monotonic=lambda: 0)
