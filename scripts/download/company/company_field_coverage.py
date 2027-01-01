"""Report per-stock field coverage from local company databases and export an Excel workbook."""

from __future__ import annotations

import argparse
import time
from collections import Counter, defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from shutil import disk_usage
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from scripts.core.contracts import ToolOutcome
from scripts.core.paths import PROJECT_ROOT
from scripts.download.company.company_column_coverage import CompanyColumnCoverage, ReadCompanyColumnCoverage
from scripts.download.company.company_field_workbook import WriteCompanyFieldWorkbook
from scripts.download.company.company_pledge_register_audit import (
    AuditPledgeRegister,
    PledgeRegisterAudit,
    PledgeRegisterFiles,
)
from scripts.download.company.company_source_qualification import ReadCompanyFinancialPages
from scripts.download.company.output_paths import RequireIsolatedReplay
from trader.download.application.company_financial_producer import ResolveCompanyFinancialScoringQuery
from trader.download.domain.company_events import CompanyDataState, CompanyRiskType
from trader.download.domain.company_evidence import CompanyFinancial
from trader.download.domain.company_source_records import (
    CompanyFinancialField,
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
)
from trader.download.domain.company_sync import CompanySyncFamily, CompanySyncPhasePlan, CompanySyncRoundScope
from trader.download.infra.company_fact_rows import ReadCompanyFactRows
from trader.download.infra.company_facts_index import CompanyPublicationIdentity, ReadCompanyPublicationIdentity
from trader.download.infra.company_facts_protocol import (
    DATA_STATES,
    REVIEW_REASONS,
    REVIEW_SCOPES,
    RISK_TYPES,
    DecodeCompanyLabel,
    EncodeCompanyTime,
)
from trader.download.infra.company_financial_observations import (
    CompanyFinancialScoringSelection,
    ReadCompanyFinancialObservations,
    ReadCompanyFinancialScoringSelection,
    ReadRoundLatestCompanyFinancialObservations,
)
from trader.download.infra.company_financial_publication import (
    CompanyFinancialIssuerEvidence,
    CompanyFinancialSourceProof,
    ReadCompanyFinancialIssuerEvidence,
    ReadCompanyFinancialSourceProofs,
)
from trader.infra.serialization.sealing import PublishImmutableFile
from trader.infra.settings import LoadRuntimeSettings
from trader.infra.settings.data_paths import DataPaths
from trader.infra.sqlite_connection import SQLiteConnection, SQLiteConnectionOptions, SQLiteSession, SQLiteTransaction


@dataclass(frozen=True, slots=True)
class CoverageMetric:
    category: str
    field: str
    present: int
    note: str
    records: int | None = None


@dataclass(frozen=True, slots=True)
class EventFieldCoverage:
    field: str
    applicable: int
    present: int
    verified: int
    with_missing_event: int


@dataclass(frozen=True, slots=True, order=True)
class FinancialComparison:
    """One mutually exclusive field category per stock and formal report purpose."""

    purpose: str
    field: str
    source_period: str
    formal_period: str
    source_present: bool
    formal_present: bool
    comparison: str
    source_status: str
    issuer_receipt: str
    field_evidence: str
    d25_receipt: str


@dataclass(frozen=True, slots=True)
class FinancialCoverage:
    category: FinancialComparison
    stocks: int
    sample_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FieldReasonCoverage:
    field: str
    state: str
    reason: str
    records: int
    stocks: int


@dataclass(frozen=True, slots=True)
class CompanyFieldReport:
    round_id: str
    cutoff: datetime
    observed_at: datetime
    publication: str
    population: int
    metrics: tuple[CoverageMetric, ...]
    events: tuple[EventFieldCoverage, ...]
    missing_financial: tuple[tuple[str, tuple[str, ...]], ...]
    columns: tuple[CompanyColumnCoverage, ...]
    pledge_register: PledgeRegisterAudit | None
    financial_coverage: tuple[FinancialCoverage, ...]
    field_reasons: tuple[FieldReasonCoverage, ...]
    source_snapshot_bytes: int


_FINANCIAL: dict[CompanyFinancialField, str] = {
    "basic_eps": "每股收益（EPS）", "book_value_per_share": "每股净资产（BPS）",
    "revenue_growth_pct": "营业收入同比", "net_profit_growth_pct": "归母净利润同比",
    "core_profit_growth_pct": "扣非净利润同比", "roe_pct": "净资产收益率（ROE）",
    "parent_net_profit": "归母净利润", "core_net_profit": "扣非净利润",
}
_LATEST_COLUMNS = {
    "basic_eps": "eps", "book_value_per_share": "bps",
    "revenue_growth_pct": "revenue_growth_pct", "net_profit_growth_pct": "profit_growth_pct",
    "core_profit_growth_pct": "core_profit_growth_pct", "roe_pct": "roe_pct",
    "parent_net_profit": "parent_profit", "core_net_profit": "core_profit",
}
_EVENTS = {
    "planned_pct": "计划减持比例", "start_date": "减持开始日期", "end_date": "减持结束日期",
    "completion_disclosed_at": "减持完成披露时间", "actual_pct": "回购或增持实际比例", "repurchase_purpose": "回购用途",
    "contract_amount": "合同金额", "annual_revenue": "合同对照年度收入", "revenue_report_date": "合同对照收入报告期",
    "revenue_disclosed_at": "对照收入披露时间", "contract_revenue_pct": "合同金额占营收比例", "amount_basis": "合同金额口径",
}
_READ_ONLY = SQLiteConnectionOptions(read_only=True, query_only=True)
_SOURCE_LIMIT = 1024**3
_AUDIT_SECONDS = 600


@contextmanager
def _receipt_snapshot(
    source: SQLiteConnection, data_directory: Path, deadline: float,
) -> Iterator[tuple[SQLiteConnection, int]]:
    """Give SQLite issuer cardinality statistics without writing to the collection database."""
    with TemporaryDirectory(prefix="company-field-audit-") as directory:
        root = Path(directory)
        RequireIsolatedReplay(root, (PROJECT_ROOT, data_directory))
        size = source.run("PRAGMA page_count").require_one()[0] * source.run("PRAGMA page_size").require_one()[0]
        if size > _SOURCE_LIMIT or disk_usage(root).free < 2 * size:
            raise ValueError("公司来源库超过 1 GiB 或临时可用空间不足来源库的两倍")
        with SQLiteSession(root / "source.sqlite3", cancel_requested=lambda: time.monotonic() >= deadline) as replica:
            source.backup_to(replica, deadline=deadline, monotonic=time.monotonic)
            replica.run("ANALYZE disclosures")
            replica.run("ANALYZE disclosure_codes")
            replica.run("PRAGMA query_only=ON")
            with SQLiteTransaction(replica):
                yield replica, size


def _events(
    connection: SQLiteConnection, codes: set[str],
) -> tuple[tuple[EventFieldCoverage, ...], tuple[FieldReasonCoverage, ...]]:
    # One stock can have several applicable events, some with a value and others still missing.
    by_field: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    reasons: dict[tuple[str, str, str], Counter[str]] = defaultdict(Counter)
    for field, code, state, reason, applicable in connection.run(
        "SELECT field,code,state,reason,applicable FROM company_field_result"
    ):
        if code not in codes:
            continue
        reasons[_EVENTS[field], state, reason][code] += 1
        if applicable:
            by_field[field][code].add(state)
    for code, scope, reason in connection.run("SELECT code,scope,reason FROM company_review"):
        if code in codes:
            reasons[DecodeCompanyLabel(REVIEW_SCOPES, scope), "review", DecodeCompanyLabel(REVIEW_REASONS, reason)][code] += 1
    output = []
    with_value = {"verified", "present_unverified"}
    for field, label in _EVENTS.items():
        stocks = by_field[field]
        output.append(EventFieldCoverage(label, len(stocks), sum(bool(s & with_value) for s in stocks.values()),
            sum("verified" in s for s in stocks.values()), sum(bool(s - with_value) for s in stocks.values())))
    return tuple(output), tuple(
        FieldReasonCoverage(*key, sum(records.values()), len(records)) for key, records in sorted(reasons.items())
    )


def _comparison(
    source_period: date | None, formal_period: date | None, source_value: float | None, formal_value: float | None,
) -> str:
    if source_period is None:
        return "本轮无来源报告"
    if formal_period is None:
        return "正式报告缺失"
    if source_period != formal_period:
        return "正式报告较旧" if formal_period < source_period else "正式报告较新"
    if source_value is None:
        return "双方缺值" if formal_value is None else "仅正式有值"
    if formal_value is None:
        return "仅供应商有值"
    return "同值" if source_value == formal_value else "数值冲突"


def _source_status(observation: CompanyFinancialSourceObservation | None, revisions: Counter[tuple[str, date]]) -> str:
    if observation is None:
        return "无来源"
    if revisions[observation.business_key] > 1:
        return "同期多修订"
    if observation.source_updated_at is None:
        return "更新日缺失"
    zone = ZoneInfo("Asia/Shanghai")
    if observation.source_updated_at.astimezone(zone).date() != observation.source_notice_at.astimezone(zone).date():
        return "更新日与通知日不同"
    return "单条且同日"


def _issuer_status(
    issuer: CompanyFinancialIssuerEvidence | None, item: CompanyFinancialSourceObservation | None,
) -> str:
    if issuer is None:
        return "未追溯到整报原件"
    if item is None:
        return "有原件回执，本轮无来源"
    return "回执来源报与本轮相同" if issuer.supplier_report == item.financial else "回执来源报与本轮不同"


def _field_evidence(
    issuer: CompanyFinancialIssuerEvidence | None, direct: tuple[CompanyFinancialSourceProof, ...],
    field: CompanyFinancialField, value: float | None,
) -> str:
    """A report receipt only attests a supplier-null completion where the exact proof agrees."""
    for proof in direct:
        if proof.field == field and proof.value == value:
            return "原件已补证" if proof.state == "numeric" else f"原件字段回执 {proof.state}"
    if value is None:
        return "正式缺值"
    if issuer is None:
        return "正式有值，原件证据不足"
    supplied = dict(CompanyFinancialSourceValues(issuer.supplier_report))[field]
    if supplied is None and any(
        proof.field == field and proof.state == "numeric" and proof.value == value for proof in issuer.completed_fields
    ):
        return "原件已补证"
    if supplied == value:
        return "与回执来源同值"
    return "原件未证实该值"


def _financial_coverage(
    source: SQLiteConnection,
    formal: SQLiteConnection,
    codes: tuple[str, ...],
    observations: tuple[CompanyFinancialSourceObservation, ...],
    selection: CompanyFinancialScoringSelection,
    identity: CompanyPublicationIdentity,
    observed_at: datetime,
) -> tuple[FinancialCoverage, ...]:
    """Join only by stock, compare values only in the same period, and keep D25 separate."""
    by_code = {item.financial.code: item for item in observations}
    revisions = Counter(
        item.business_key for item in ReadCompanyFinancialObservations(source, codes) if item.observed_at <= observed_at
    )
    readable = {item.observation.financial.code: item.observation.record_hash for item in selection.readable}
    conflicts = {code for code, _ in selection.conflicting_records}
    # A candidate receipt is not proof. Only the formal reader may verify the exact report and state.
    attempted = {code for (code,) in formal.run(
        """SELECT DISTINCT code FROM company_input_receipt WHERE outcome='field_attempted'
           AND policy_id GLOB 'financial_source:*' AND published_at<=?""", (EncodeCompanyTime(observed_at),),
    )}
    groups: dict[FinancialComparison, list[str]] = defaultdict(list)
    for offset in range(0, len(codes), 512):
        batch = codes[offset:offset + 512]
        facts = {fact.code: fact for fact in ReadCompanyFactRows(formal, batch)}
        for code in batch:
            item = by_code.get(code)
            source_period = item.financial.report_date if item else None
            values = dict(CompanyFinancialSourceValues(item.financial)) if item else {}
            source_status = _source_status(item, revisions)
            if code in conflicts:
                d25 = "同期冲突"
            elif code not in readable:
                d25 = "无可读观测"
            elif item is not None and item.record_hash == readable[code]:
                d25 = "本轮来源可读"
            else:
                d25 = "其他来源记录可读"
            fact = facts.get(code)
            receipts: dict[CompanyFinancial, CompanyFinancialIssuerEvidence | None] = {}
            direct: dict[CompanyFinancial, tuple[CompanyFinancialSourceProof, ...]] = {}
            for purpose, report in (("保留财报", fact.financial if fact else None),
                                    ("最新财报", fact.latest_financial if fact else None)):
                formal_period = report.report_date if report else None
                formal_values = dict(CompanyFinancialSourceValues(report)) if report else {}
                if report is not None and report not in receipts:
                    receipts[report] = ReadCompanyFinancialIssuerEvidence(
                        source, formal, report, observed_at, identity.extraction_hash,
                    ) if identity.published_at <= observed_at else None
                    bound = receipts[report]
                    if (code in attempted and item is not None
                        and (bound is None or bound.supplier_report == item.financial)
                        and item.observed_at <= observed_at and identity.published_at <= observed_at
                        and revisions[item.business_key] == 1 and report.report_date == source_period
                        and report.published_at == item.financial.published_at):
                        direct[report] = ReadCompanyFinancialSourceProofs(source, formal, item.financial, report, observed_at)
                issuer = receipts[report] if report else None
                proofs = direct.get(report, ()) if report else ()
                receipt = _issuer_status(issuer, item) if report else "无正式报告"
                for field, label in _FINANCIAL.items():
                    supplied, published = values.get(field), formal_values.get(field)
                    category = FinancialComparison(
                        purpose, label, source_period.isoformat() if source_period else "",
                        formal_period.isoformat() if formal_period else "", supplied is not None, published is not None,
                        _comparison(source_period, formal_period, supplied, published), source_status,
                        receipt, _field_evidence(issuer, proofs, field, published), d25,
                    )
                    groups[category].append(code)
    return tuple(FinancialCoverage(key, len(members), tuple(members[:5])) for key, members in sorted(groups.items()))


def _formal_metrics(connection: SQLiteConnection, population: set[str]) -> list[CoverageMetric]:
    states = [tuple(row)[1:] for row in connection.run(
        "SELECT code,finance_state,pledge_state,unlock_state,announcement_state FROM company_facts") if row[0] in population]
    metrics = []
    for index, label in enumerate(("财报八项", "质押比例", "未来解禁窗口", "年度公告风险窗口")):
        counts = Counter(row[index] for row in states)
        complete = counts[DATA_STATES[CompanyDataState.COMPLETE]]
        metrics.append(CoverageMetric("正式完整核验", label, complete, "完成全部核验的股票。"))
        metrics.append(CoverageMetric("正式至少部分覆盖", label, complete + counts[DATA_STATES[CompanyDataState.PARTIAL]],
            "包含已取得部分证据和已完整核验的股票。"))
    for label, table in (("已登记公告风险", "company_risk_event"), ("已登记四级硬风险", "company_risk_event WHERE level=4"),
                         ("已登记永久排除", "company_exclusion"), ("已登记回购、增持或合同", "company_positive_event"),
                         ("至少一笔已核解禁", "company_unlock"), ("有正式公告链接", "company_document_link")):
        rows = Counter(code for (code,) in connection.run(f"SELECT code FROM {table}") if code in population)
        metrics.append(CoverageMetric("正式记录覆盖", label, len(rows),
            "有此类正式记录。未判断事件当前是否仍生效。无记录的股票保留未知。", sum(rows.values())))
    for label, kind in (("已登记发行人警示", CompanyRiskType.REGULATORY_WARNING),
                        ("已登记立案调查", CompanyRiskType.OFFICIAL_INVESTIGATION),
                        ("已登记减持风险", CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION)):
        stocks = connection.run("SELECT code FROM company_risk_event WHERE risk_type=?", (RISK_TYPES[kind],))
        rows = Counter(code for (code,) in stocks if code in population)
        metrics.append(CoverageMetric("正式记录覆盖", label, len(rows), "按已登记事件的证券去重。", sum(rows.values())))
    return metrics


def ReadCompanyFieldReport(
    paths: DataPaths, observed_at: datetime, pledge_files: PledgeRegisterFiles | None = None,
) -> CompanyFieldReport:
    """Capture a stable read of the latest journal population, supplier inputs and formal publication."""
    for path in (paths.company_sync, paths.company_sources, paths.company):
        if not path.is_file():
            raise FileNotFoundError(f"缺少公司同步数据库 {path.name}")
    deadline = time.monotonic() + _AUDIT_SECONDS

    def expired() -> bool:
        return time.monotonic() >= deadline

    with (SQLiteSession(paths.company_sync, _READ_ONLY, cancel_requested=expired) as journal,
          SQLiteSession(paths.company_sources, _READ_ONLY, cancel_requested=expired) as source,
          SQLiteSession(paths.company, _READ_ONLY, cancel_requested=expired) as formal):
        connections = (journal, source, formal)
        versions = tuple(c.run("PRAGMA data_version").require_one()[0] for c in connections)
        with SQLiteTransaction(journal):
            last = journal.run("SELECT round_id,cutoff FROM company_sync_round ORDER BY active DESC,cutoff DESC,round_id LIMIT 1").fetchone()
            if last is None:
                raise ValueError("公司库尚无同步轮次")
            round_id, cutoff = last
            plans = {CompanySyncFamily(row[0]): row[1] for row in journal.run(
                "SELECT family,request_hash FROM company_sync_plan WHERE round_id=? ORDER BY position", (round_id,))}
            codes = tuple(row[0] for row in journal.run("SELECT code FROM company_sync_code WHERE round_id=? ORDER BY code", (round_id,)))
            scope = CompanySyncRoundScope(codes, datetime.fromisoformat(cutoff), tuple(plans))
            if CompanySyncFamily.FINANCIAL not in plans:
                raise ValueError("本轮没有财务采集计划")
            query = ResolveCompanyFinancialScoringQuery(scope.cutoff, CompanySyncPhasePlan(
                CompanySyncFamily.FINANCIAL, plans[CompanySyncFamily.FINANCIAL]))
        stocks = set(codes)
        with SQLiteTransaction(source):
            pledge_register = AuditPledgeRegister(pledge_files, source, scope.identity, stocks, scope.cutoff) if pledge_files else None
            financial_scope, pages = ReadCompanyFinancialPages(source, query, scope)
            reports = ReadRoundLatestCompanyFinancialObservations(source, financial_scope)
            ratios: dict[str, set[str]] = defaultdict(set)
            for component, code in source.run("SELECT DISTINCT component,code FROM company_ratio_observation WHERE scope=? AND ratio IS NOT NULL",
                                              (scope.identity,)):
                if code in stocks:
                    ratios[component].add(code)
            start = scope.cutoff.date() - timedelta(days=365)
            announcements = tuple(source.run(
                """SELECT c.code, MAX(d.body_checked AND d.body_retained AND length(d.body_hash)=32)
                   FROM disclosures d JOIN disclosure_codes c ON c.disclosure_id=d.id
                   WHERE d.kind='announcement' AND d.published_at>=? AND d.published_at<=?
                   GROUP BY c.code""", (start.isoformat(), scope.cutoff.isoformat()),
            ))
        by_code = {item.financial.code: item for item in reports if item.financial.code in stocks}
        if len(by_code) != len(reports):
            raise ValueError("本轮逐股最新财报含重复股票或范围外记录")
        note = "本轮财务分页已闭合。" if pages.closed else "本轮财务分页尚未闭合，当前为暂计。"
        counts: Counter[str] = Counter()
        missing = []
        for code in codes:
            observation = by_code.get(code)
            if observation is None:
                missing.append((code, tuple(_FINANCIAL.values())))
                continue
            absent = []
            for key, value in CompanyFinancialSourceValues(observation.financial):
                if value is None:
                    absent.append(_FINANCIAL[key])
                else:
                    counts[key] += 1
            if absent:
                missing.append((code, tuple(absent)))
        with SQLiteTransaction(source), SQLiteTransaction(formal):
            identity = ReadCompanyPublicationIdentity(formal)
            if identity is None:
                raise ValueError("公司库尚无正式发布")
            selection = ReadCompanyFinancialScoringSelection(formal, codes, observed_at, identity.extraction_hash)
            formal_metrics = _formal_metrics(formal, stocks)
            events, reasons = _events(formal, stocks)
            with _receipt_snapshot(source, paths.company_sources.parent, deadline) as (replica, size):
                comparison = _financial_coverage(replica, formal, codes, reports, selection, identity, observed_at)
            columns = ReadCompanyColumnCoverage(formal, codes)
        latest = {c.field: c.present for c in columns if c.table == "company_latest_financial" and c.present is not None}
        metrics = []
        for field, label in _FINANCIAL.items():
            metrics.append(CoverageMetric("最新财务来源", label, counts[field], note))
            metrics.append(CoverageMetric("正式最新披露财报", label, latest[_LATEST_COLUMNS[field]],
                "正式最新财报中该项有值。与本轮来源的报告期可能不同，单项有值不代表八项齐备。"))
        metrics.extend((CoverageMetric("最新财务来源", "八项财务全部有值", len(codes) - len(missing), note),
                        CoverageMetric("最新财务来源", "报告期、披露日", len(by_code), note)))
        metrics.extend((
            CoverageMetric("结构化来源", "质押日期、比例", len(ratios["pledge"]), "显示为 0.00% 的来源比例也计为有值，舍入后仍可能有质押余额。"),
            CoverageMetric("结构化来源", "未来解禁日期、比例", len(ratios["unlock"]), "至少有一条有值观测，无记录时解禁状态仍待核。"),
            CoverageMetric("公告来源", "至少一条公告目录", sum(code in stocks for code, _ in announcements),
                           f"按披露时间从 {start} 至本轮截止统计，按股票去重。单条记录不能证明全窗已覆盖。"),
            CoverageMetric("公告来源", "至少一份留存正文", sum(code in stocks and bool(retained) for code, retained in announcements),
                           "同一披露窗口内，来源库标记正文已核、已留存且有正文摘要。这里未逐篇重读原件。"),
        ))
        matches = sum(x.observation.financial.code in by_code and
            by_code[x.observation.financial.code].record_hash == x.observation.record_hash for x in selection.readable)
        metrics.append(CoverageMetric("D25正式读取", "与本轮最新来源报告一致", matches, "以报表检查时刻读取，逐股核对来源记录摘要。"))
        conflicts = {code for code, _ in selection.conflicting_records}
        metrics.append(CoverageMetric("D25财报冲突", "最新可见报告期有多份有效记录", len(conflicts),
            "按股票去重。冲突股票不提供该期评分观测，无冲突也可能缺少可用报告。"))
        metrics.extend(formal_metrics)
        if versions != tuple(c.run("PRAGMA data_version").require_one()[0] for c in connections):
            raise ValueError("读取期间公司库发生提交，请重新运行以生成同一快照的统计")
    return CompanyFieldReport(round_id, scope.cutoff, observed_at, identity.content_hash.hex(), len(codes),
                              tuple(metrics), events, tuple(missing), columns, pledge_register, comparison, reasons, size)


def Run(action_identity: str, arguments: list[str]) -> ToolOutcome:
    if action_identity != "company-field-coverage":
        raise ValueError("unknown_company_field_coverage_action")
    parser = argparse.ArgumentParser(
        description="只读统计公司字段缺值并导出 Excel。临时复制来源库（上限 1 GiB，需两倍可用空间），数据库核对限时 600 秒。",
        allow_abbrev=False,
    )
    parser.add_argument("--runtime-config", type=Path, default=PROJECT_ROOT / "config/runtime.json")
    parser.add_argument("--output", type=Path, help="新的 .xlsx 文件，默认写入配置的运行目录 reports/ 下。")
    parser.add_argument("--pledge-register", type=Path, help="中登对应冻结质押日的单一股票质押比例周报原始工作簿。")
    parser.add_argument("--pledge-capital", type=Path, help="同日东方财富 RPT_F10_EH_EQUITY 股本单页完整原始 JSON，须与中登周报同时提供。")
    args = parser.parse_args(arguments)
    if (args.pledge_register is None) != (args.pledge_capital is None):
        raise ValueError("质押核对应同时提供中登周报和股本原件")
    pledge_files = PledgeRegisterFiles(args.pledge_register, args.pledge_capital) if args.pledge_register is not None else None
    settings = LoadRuntimeSettings(args.runtime_config.expanduser().resolve(), offline=True)
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    path = args.output or settings.runtime_dir / "reports" / f"公司字段缺值统计-{now:%Y%m%d-%H%M%S-%f}.xlsx"
    path = path.expanduser().absolute()
    if path.suffix.lower() != ".xlsx" or path.exists() or path.is_symlink():
        raise ValueError("请指定新的 .xlsx 文件路径")
    report = ReadCompanyFieldReport(settings.data_paths, now, pledge_files)
    with TemporaryDirectory() as directory:
        staged = Path(directory) / "fields.xlsx"
        with staged.open("wb") as stream:
            WriteCompanyFieldWorkbook(stream, report)
        if not PublishImmutableFile(path, staged):
            raise FileExistsError(path)
    result: dict[str, object] = {"status": "passed", "workbook": str(path), "cutoff": report.cutoff.isoformat(),
        "stocks": report.population, "stocks_with_missing_financials": len(report.missing_financial),
        "physical_columns": len(report.columns)}
    if audit := report.pledge_register:
        result["pledge_register"] = {"day": audit.day.isoformat(), "register_stocks": audit.register_stocks,
            "capital_records": audit.capital_records, "observed_stocks": audit.observed_stocks,
            "register_observations": audit.register_observations, "matching_ratios": audit.matching_ratios,
            "zero_ratios_with_positive_register_balance": audit.zero_ratios_with_balance,
            "compared_stocks": len(audit.rows), "matching_denominators": audit.matching_denominators,
            "exact_pledged_shares_proved": 0}
    return ToolOutcome(0, result)
