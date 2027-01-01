"""Render company field coverage for the supplied snapshot as a filterable Excel workbook."""

from __future__ import annotations

from typing import TYPE_CHECKING, BinaryIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

if TYPE_CHECKING:
    from scripts.download.company.company_field_coverage import CompanyFieldReport


def _sheet(book: Workbook, title: str, columns: tuple[tuple[str, int], ...]) -> Worksheet:
    sheet = book.create_sheet(title)
    sheet.append([name for name, _ in columns])
    for i, (_, width) in enumerate(columns, 1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    return sheet


def _fraction(count: int, denominator: int) -> float | None:
    return count / denominator if denominator else None


def _style(sheet: Worksheet, *, percent: tuple[int, ...] = (), height: int = 25) -> None:
    sheet.freeze_panes = "B2"
    sheet.auto_filter.ref = sheet.dimensions
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 30
    header_fill = PatternFill("solid", fgColor="17465B")
    header_font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF")
    wrapped = Alignment(vertical="center", wrap_text=True)
    for cell in sheet[1]:
        cell.fill, cell.font, cell.alignment = header_fill, header_font, wrapped
    shaded = PatternFill("solid", fgColor="EAF2F3")
    standard = Alignment(vertical="center")
    last_column = sheet.max_column
    for row in sheet.iter_rows(min_row=2):
        sheet.row_dimensions[row[0].row].height = height
        for cell in row:
            if cell.row % 2 == 0:
                cell.fill = shaded
            cell.alignment = wrapped if cell.column == last_column else standard
            if isinstance(cell.value, str):
                cell.data_type = "s"
            elif cell.column in percent:
                cell.number_format = "0.00%"
            elif isinstance(cell.value, int):
                cell.number_format = "#,##0"


def WriteCompanyFieldWorkbook(stream: BinaryIO, report: CompanyFieldReport) -> None:
    """Write the coverage sheets to an already-open binary stream."""
    book = Workbook()
    book.remove(book["Sheet"])
    total = report.population
    guide = _sheet(book, "统计口径", (("项目", 29), ("内容", 110)))
    for row in (
        ("范围", f"{total:,} 只股票，来源轮次截止 {report.cutoff.isoformat()}。"),
        ("来源轮次", report.round_id),
        ("观察时间", report.observed_at.isoformat()),
        ("正式发布", report.publication),
        ("临时空间", f"仅在临时副本统计原件索引。来源库复制 {report.source_snapshot_bytes:,} 字节，限 1 GiB，需两倍可用空间。数据库核对限时 600 秒，副本用后清理。"),
        ("最新来源", "每股使用本轮最新可用报告。0 为有效数值。来源与正式覆盖页分别列出来源观测和正式已发布的值。"),
        ("财务逐期核对", "按正式用途、字段分别覆盖全池，每股只计一次。来源与正式报告期相同才比较数值。缺报告、跨期和有报告但字段为空分开统计。"),
        ("每股净资产（BPS）", "核对原件中唯一的期末列、每股净资产行、元／股单位与披露精度。BPS 与 EPS 用于估值。"),
        ("营业收入同比", "核对累计同比列和百分数单位，区分营业收入与营业总收入。三项同比用于成长和正式恶化判断，ROE 和两项净利润用于质量。"),
        ("来源修订", "截至观察时点，按同股同报告期的不同供应商记录计多修订。D25 另核评分回执，仅可补充质量、估值和成长评分。"),
        ("整报原件回执", "比较回执绑定的供应商报告与本轮报告的证券、报告期、披露时刻和八项值。报告相同不保证来源修订相同，也不代表该字段已补证。"),
        ("字段证据", "正式有值表示已发布。仅回执绑定的来源字段为空且原件补证字段及数值完全匹配才记已补证。同值只表示数值相同。独立原件字段回执保留已核状态。"),
        ("核对范围", "本表核对已登记的回执，未重新提取原件。缺值不推断为不适用，未登记具体原因时仍需回看原件。"),
        ("财报与风险过滤", "八项齐全才计入完整财报。已核实的最新归母净利润或扣非净利润为负时，亏损规则可独立生效。"),
        ("全池无值率", "全池无值股数除以本轮股票总数。同一字段在多条适用事件中有任一有效值，该股即计为有值。"),
        ("适用股票", "已有正式事件且字段适用的股票。有值股和已核股各自去重。有一条适用事件缺值也会计入最右列。"),
        ("事件与待核原因", "事件字段列出正式状态和原因。review 为另行登记的待核记录。各组按证券去重，同股可跨组，股数不得跨组相加。仅明确 not_applicable 计不适用。"),
        ("覆盖与缺值", "来源有值、正式事实有值、完成核验分别统计。缺少某类事件记录仍需核对窗口覆盖。"),
        ("财务缺值", f"{len(report.missing_financial):,} 只股票，合计 {sum(len(fields) for _, fields in report.missing_financial):,} 个缺值项。未取得本轮报告的股票计入八个缺项，可与报告日期覆盖数对照。"),
        ("物理列", "SQL 非 NULL 值包括零、未知状态、空字符串及旧观测。同一股票有多行只计一次。工程表的逐股统计留空。"),
        ("比例", "分母为零时，比例留空。"),
    ):
        guide.append(row)
    if audit := report.pledge_register:
        guide.append(("质押周报统计日", audit.day.isoformat()))
        guide.append(("中登周报 SHA-256", audit.register_sha256))
        guide.append(("东方财富股本原件 SHA-256", audit.capital_sha256))
        guide.append(("质押核对", f"中登 {audit.register_stocks} 股，本轮有比例 {audit.observed_stocks} 股，交集 {audit.register_observations} 股，比例一致 {audit.matching_ratios} 股。同日股本样本 {audit.capital_records} 条，三方交集 {len(audit.rows)} 股。"))
        guide.append(("显示为零的比例", f"本轮与中登同时显示 0.00% 且中登分列质押余额为正的股票有 {audit.zero_ratios_with_balance} 只。"))
        guide.append(("质押核对时点", "周报统计日、股本生效日均为本轮质押日。股本只有披露日期，须早于轮次截止日。周报事后读取，未证明截止时可得。"))
        guide.append(("已质押余额的精度", "中登分列的质押量以万股保留两位，精度为百股。精确已质押股数仍待核对。"))
        pledge = _sheet(book, "质押原件核对", (("股票代码", 16), ("中登无限售质押（万股）", 27),
            ("中登有限售质押（万股）", 27), ("中登A股总股本（万股）", 27), ("中登质押比例（%）", 24),
            ("本轮质押比例（%）", 23), ("股本表总股本（股）", 25), ("股本表A股（股）", 25),
            ("股本披露日", 18), ("股本公告标识", 32), ("核对结果", 57)))
        for comparison in audit.rows:
            pledge.append((comparison.code, float(comparison.registered.unrestricted), float(comparison.registered.restricted),
                float(comparison.registered.capital), float(comparison.registered.ratio), float(comparison.observed_ratio),
                comparison.total_shares, comparison.a_shares, comparison.notice_day.isoformat() if comparison.notice_day else None,
                comparison.notice_id, comparison.result))
        _style(pledge, height=32)
    _style(guide, height=38)

    main = _sheet(book, "来源与正式覆盖", (
        ("类别", 23), ("字段或指标", 32), ("有值或满足条件股数", 23), ("无值或未满足股数", 23),
        ("股票总数", 16), ("有值或满足比例", 22), ("无值或未满足比例", 24), ("正式记录条数", 19), ("说明", 86),
    ))
    for metric in report.metrics:
        missing = total - metric.present
        main.append((metric.category, metric.field, metric.present, missing, total,
                     _fraction(metric.present, total), _fraction(missing, total), metric.records, metric.note))
    _style(main, percent=(6, 7))

    financial = _sheet(book, "财务逐期核对", (
        ("正式用途", 16), ("字段", 28), ("来源报告期", 18), ("正式报告期", 18), ("来源有值", 16),
        ("正式有值", 16), ("比较结果", 22), ("来源修订", 27), ("整报原件回执", 32),
        ("字段证据", 34), ("D25 评分观测", 26), ("股数", 14), ("示例代码（最多五只）", 47),
    ))
    for group in report.financial_coverage:
        item = group.category
        financial.append((item.purpose, item.field, item.source_period, item.formal_period,
                          "是" if item.source_present else "否", "是" if item.formal_present else "否",
                          item.comparison, item.source_status, item.issuer_receipt, item.field_evidence,
                          item.d25_receipt, group.stocks, "、".join(group.sample_codes)))
    _style(financial)

    events = _sheet(book, "事件字段适用范围", (
        ("事件字段", 31), ("适用股数", 17), ("至少一项有值股数", 22), ("至少一项已核股数", 22),
        ("全池无值股数", 21), ("全池无值率", 19), ("适用但全无值股数", 25), ("适用无值率", 19),
        ("至少一条适用事件缺值股数", 32),
    ))
    for event in report.events:
        missing = total - event.present
        missing_applicable = event.applicable - event.present
        events.append((event.field, event.applicable, event.present, event.verified,
                       missing, _fraction(missing, total), missing_applicable, _fraction(missing_applicable, event.applicable),
                       event.with_missing_event))
    _style(events, percent=(6, 8))

    reasons = _sheet(book, "事件与待核原因", (
        ("字段或待核范围", 31), ("状态", 32), ("记录数", 16), ("组内去重股数", 22), ("登记原因", 80),
    ))
    for reason in report.field_reasons:
        reasons.append((reason.field, reason.state, reason.records, reason.stocks, reason.reason))
    _style(reasons, height=32)

    detail = _sheet(book, "财务缺值股票", (("股票代码", 20), ("本股缺值项数", 23), ("最新来源缺值字段", 65)))
    for code, fields in sorted(report.missing_financial):
        detail.append((code, len(fields), "、".join(fields)))
    _style(detail)

    physical = _sheet(book, "正式库全部物理列", (
        ("表", 34), ("列", 31), ("有记录股票", 20), ("有非NULL值股票", 22),
        ("全池无值股票", 20), ("全池无值率", 18), ("口径", 96),
    ))
    for column in report.columns:
        without_value = total - column.present if column.present is not None else None
        physical.append((column.table, column.field, column.stocks_with_rows, column.present, without_value,
                         _fraction(without_value, total) if without_value is not None else None, column.note))
    _style(physical, percent=(6,), height=38)
    book.save(stream)
