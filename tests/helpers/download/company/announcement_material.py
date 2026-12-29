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
ISSUER_INVESTIGATION = "证券代码：600001\n证券简称：测试公司\n公告编号：2026-001\n关于收到中国证券监督管理委员会立案告知书的公告\n本公司收到中国证券监督管理委员会出具的《立案告知书》。因本公司涉嫌信息披露违法违规，中国证券监督管理委员会决定对本公司立案调查。本公司将严格按照有关法律法规的规定和要求及时履行信息披露义务。"
OPTION_UNLOCK_TITLE = "首次公开发行前股票期权行权限售股上市流通公告"
OPTION_UNLOCK_NOTICE = "证券代码：600001 公告编号：2026-045\n本公司董事会保证公告内容真实、准确和完整。\n本次股票上市流通总数为2,034,800股。\n本次股票上市流通日期为2026年11月27日。\n本次上市流通的限售股数量为2,034,800股，股东数量为41人，占截至本公告披露之日公司总股本比例为0.024%。"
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
