"""Admit report values backed by an exact supplier row and issuer original."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from trader.download.domain.company_announcement_numbers import ExtractCompanyAnnouncementNumbers
from trader.download.domain.company_evidence import CompanyDocument, CompanyFinancial, Disclosure
from trader.download.domain.company_financial_report import (
    CompanyFinancialOriginalPeriod,
    CompanyFinancialReportCell,
    CompanyFinancialReportField,
    ExtractCompanyFinancialReport,
)
from trader.download.domain.company_source_records import (
    CompanyFinancialSourceObservation,
    CompanyFinancialSourceValues,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_METRICS = re.compile(r"主要\s*会计\s*数据\s*和\s*财务\s*指标")
_METRICS_END = re.compile(r"[（(][二三][）)]\s*非经常性损益")
_AMOUNT = r"[-+]?[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?"
_PERCENT = _AMOUNT + r"[%％]?"
_PROFIT_LABEL = r"归属于上市公司股东(?:的)?净利润(?:[（(]元[）)])?"
_CORE_LABEL = r"归属于上市公司股东(?:的)?扣除非经常性损益(?:的)?净利润(?:[（(]元[）)])?"
_NATIVE_AMOUNT = re.compile(r"单位[:：]元币种[:：]人民币")
_BPS = r"(?:归属于上市公司(?:普通股)?股东的每股净资产|归属于母公司普通股股东的每股净资产)[（(]元[/／]股[）)]"
_SCALED_YUAN = re.compile(r"单位[:：](?:人民币(?:千|百万)元|(?:千|百万)元(?:币种[:：])?人民币)")
_PER_SHARE_YUAN = re.compile(r"归属于(?:本行普通股|上市公司普通股|母公司(?:普通股)?)股东的每股净资产[（(]元(?:[/／]股)?[）)]")
_BALANCE_HEADING = re.compile(r"(?m)^[ \t]*(?:[（(]一[）)]|[12]\.1)[ \t]*" + _METRICS.pattern + r"[ \t]*$")
_BALANCE_END = re.compile(r"(?m)^[ \t]*(?:[（(][二三][）)]|[12]\.2)\s*非经常性损益")
_HEADER_SYMBOLS = str.maketrans("（％）", "(%)")
_VALUE_CELL = re.compile(_PERCENT + r"|不适用|[-—－]{1,2}|/|(?:增加|减少)[0-9.]+个百分点")


@dataclass(frozen=True, slots=True)
class CompanyFinancialRevisionProof:
    """Authority evidence closing one issuer's original and correction window."""

    original: Disclosure
    report_date: date
    checked_from: date
    checked_through: datetime
    source_record_hash: str
    authority_evidence_hash: bytes
    confirmation: Disclosure | None = None
    confirmation_body_hash: bytes | None = None

    def __post_init__(self) -> None:
        if (self.checked_through.utcoffset() is None or self.original.published_at > self.checked_through
            or self.checked_from > self.report_date + timedelta(days=1)
            or self.checked_from > self.original.published_at.astimezone(_SHANGHAI).date()
            or len(self.original.codes) != 1 or self.original.kind != "announcement"
            or self.original.source not in {"cninfo", "sse", "szse", "bse"}
            or re.fullmatch(r"[0-9a-f]{64}", self.original.digest) is None
            or re.fullmatch(r"[0-9a-f]{64}", self.source_record_hash) is None or len(self.authority_evidence_hash) != 32):
            raise ValueError("company_financial_revision_proof_invalid")
        if self.confirmation is None and self.confirmation_body_hash is not None or self.confirmation is not None and (
            self.confirmation.codes != self.original.codes or self.confirmation.source != self.original.source
            or self.confirmation.identity == self.original.identity
            or not self.original.published_at < self.confirmation.published_at <= self.checked_through
            or self.confirmation_body_hash is None or len(self.confirmation_body_hash) != 32
        ):
            raise ValueError("company_financial_revision_confirmation_invalid")


@dataclass(frozen=True, slots=True)
class CompanyQualifiedFinancialOriginal:
    """A retained issuer document which passed the ordinary identity and revision window checks."""

    supplier: CompanyFinancialSourceObservation
    document: CompanyDocument
    body_hash: bytes
    revision: CompanyFinancialRevisionProof


@dataclass(frozen=True, slots=True)
class CompanyFinancialAdmission:
    """Visible values backed by exact supplier, issuer and revision evidence."""

    report: CompanyFinancial
    supplier: CompanyFinancialSourceObservation
    body_hash: bytes
    revision: CompanyFinancialRevisionProof

    def __post_init__(self) -> None:
        original = self.revision.original
        if ((self.report.code, self.report.report_date) != self.supplier.business_key
            or (self.report.code,) != original.codes or self.report.report_date != self.revision.report_date
            or self.report.published_at != original.published_at or self.supplier.record_hash != self.revision.source_record_hash
            or len(self.body_hash) != 32):
            raise ValueError("company_financial_admission_identity_invalid")


def MatchCompanyFinancialOriginal(
    supplier: CompanyFinancialSourceObservation,
    document: CompanyDocument,
    cutoff: datetime,
) -> CompanyFinancial | None:
    """Compare cumulative cells in a supported original, before revision admission."""
    row = supplier.financial
    publication = document.disclosure.published_at
    notice_day = supplier.source_notice_at.astimezone(_SHANGHAI).date()
    if cutoff.utcoffset() is None:
        raise ValueError("company_financial_admission_cutoff_invalid")
    if (
        not document.checked
        or document.terminal_failure
        or publication.astimezone(_SHANGHAI).date() != notice_day
        or publication > cutoff
        or supplier.observed_at > cutoff
        or supplier.source_updated_at is None
        or supplier.source_updated_at.astimezone(_SHANGHAI).date() != notice_day
    ):
        return None
    return ReadCompanyOriginalFinancialValues(row, document, compare_supplier=True)


def ReadCompanyOriginalFinancialValues(row: CompanyFinancial, document: CompanyDocument, *, compare_supplier: bool) -> CompanyFinancial | None:
    """Read current-period issuer values independently for audit, or reconcile them for admission."""
    original = ExtractCompanyFinancialReport(document)
    if original is None:
        # A scaled balance sheet can explicitly quote yuan per share even when
        # none of its aggregate amounts qualify for the four-column reader.
        if row.report_date.month != 9 or "每股净资产" not in "".join(document.text[:26000].split()):
            return None
        if document.disclosure.codes != (row.code,) or CompanyFinancialOriginalPeriod(document) != row.report_date:
            return None
        expected = row.book_value_per_share if compare_supplier else None
        value = _scaled_table_book_value(document.text, row.report_date, expected)
        if value is None:
            return None
        return CompanyFinancial(
            row.code,
            row.report_date,
            document.disclosure.published_at,
            basic_eps=None,
            book_value_per_share=value,
            revenue_growth_pct=None,
            net_profit_growth_pct=None,
            core_profit_growth_pct=None,
            roe_pct=None,
            parent_net_profit=None,
            core_net_profit=None,
        )
    if (original.code, original.report_date) != (row.code, row.report_date):
        return None
    if row.report_date.month != 9:
        return _period_report(row, document, compare_supplier=compare_supplier)
    total, core, growth = _cumulative_profits(document.text) or (None, None, None)
    if compare_supplier and ((row.parent_net_profit is not None and total is not None and Decimal(str(row.parent_net_profit)) != total)
        or (row.core_net_profit is not None and core is not None and Decimal(str(row.core_net_profit)) != core)):
        return None
    report = CompanyFinancial(
        row.code,
        row.report_date,
        document.disclosure.published_at,
        _verified_cell(original.cells, "basic_eps", row.basic_eps if compare_supplier else None),
        _book_value(_quarter_metrics(document.text), row.report_date, row.book_value_per_share if compare_supplier else None),
        _verified_cell(original.cells, "revenue_growth_pct", row.revenue_growth_pct if compare_supplier else None),
        _matching_ratio(row.net_profit_growth_pct if compare_supplier else None, growth) if growth is not None else None,
        _verified_cell(original.cells, "core_profit_growth_pct", row.core_profit_growth_pct if compare_supplier else None),
        _verified_cell(original.cells, "roe_pct", row.roe_pct if compare_supplier else None),
        float(total) if total is not None else None,
        float(core) if core is not None else None,
    )
    return report if any(value is not None for _, value in CompanyFinancialSourceValues(report)) else None


def ConfirmsCompanyFinancialOriginal(original: CompanyDocument, correction: CompanyDocument, report_date: date) -> bool:
    """Verify the issuer's original number, period and explicitly non-financial correction."""
    source = original.disclosure
    revised = correction.disclosure
    if (not original.checked or not correction.checked or original.terminal_failure or correction.terminal_failure
        or source.source != revised.source or len(source.codes) != 1 or source.codes != revised.codes
        or source.published_at >= revised.published_at):
        return False
    header = ExtractCompanyAnnouncementNumbers(original.text)
    # Official PDFs can put the number on a separate line under its label.
    correction_header = re.sub(r"(证券代码[：:]|公告编号[：:])[ \t]*\n[ \t]*(?=[0-9])", r"\1", correction.text[:2048])
    authority = ExtractCompanyAnnouncementNumbers(correction_header)
    if (header.issuer_codes != source.codes or authority.issuer_codes != source.codes or not header.own
        or not authority.own or authority.own == header.own):
        return False
    period = {3: "第一季度", 6: "半年度", 9: "第三季度", 12: "年度"}.get(report_date.month)
    day = source.published_at.astimezone(_SHANGHAI).date()
    citation = (rf"于{day.year}年0?{day.month}月0?{day.day}日披露了{re.escape(header.own)}号"
                rf"《{report_date.year}年{period}报告》")
    body = "".join(correction.text.split())
    references = tuple(re.finditer(citation, body))
    if len(references) != 1 or body.count("更正前") != 1 or body.count("更正后") != 1:
        return False
    preamble = body[:references[0].start()].replace("更正公告", "")
    if re.search(r"更正|修订|调整|重述|修改|变更|漏报|撤回|作废|补充", preamble):
        return False
    changes = body[references[0].end():]
    closure = re.search(r"除(?:以上|上述)更正内容外，(?:原公告|原报告)(?:的)?其他内容(?:保持)?不变。", changes)
    if closure is None:
        return False
    if re.search(r"利润|每股收益|净资产|营业收入|财务数据|会计数据|财务报表|财务指标|资产负债|现金流", body):
        return False
    if not re.search(r"在第二部分[“「]股东信息[”」]中对[“「]股东性质[”」]表述有误，现更正如下", changes):
        return False
    _, _, tables = changes[:closure.start()].partition("更正前")
    before, _, after = tables.partition("更正后")
    nature = r"境[内外](?:非国有法人|自然人|法人)?|国有法人"
    return (before != after and len(re.findall(nature, before)) == len(re.findall(nature, after)) == 1
            and re.sub(nature, "股东性质", before) == re.sub(nature, "股东性质", after))


def _verified_cell(
    cells: tuple[CompanyFinancialReportCell, ...], field: CompanyFinancialReportField, value: float | None,
) -> float | None:
    for cell in cells:
        if cell.field == field and cell.state == "numeric" and cell.value is not None:
            return _matching_ratio(value, Decimal(cell.raw_value.replace(",", "").rstrip("%％")))
    return None


def _matching_ratio(value: float | None, published: Decimal) -> float | None:
    """Retain the typed supplier value only if its displayed precision agrees."""
    if value is None:
        native = float(published)
        return native if math.isfinite(native) else None
    observed = Decimal(str(value))
    if observed == published:
        return value
    exponent = published.as_tuple().exponent
    if not isinstance(exponent, int) or len(published.as_tuple().digits) > 25:
        return None
    quantum = Decimal(1).scaleb(exponent)
    if abs(observed - published) >= quantum or observed.quantize(quantum, rounding=ROUND_HALF_UP) != published:
        return None
    return value


def _quarter_metrics(text: str) -> str:
    heading = _METRICS.search(text, 0, 12000)
    if heading is None:
        return ""
    section = text[heading.end():heading.end() + 14000]
    end = _METRICS_END.search(section)
    return section[:end.start()] if end is not None else ""


def _cumulative_profits(text: str) -> tuple[Decimal | None, Decimal | None, Decimal | None] | None:
    section = _quarter_metrics(text)
    if not section:
        return None

    labels: list[str] = []
    label_lines: list[int] = []
    rows: list[tuple[int, tuple[str, ...]]] = []
    lines = section.splitlines()
    for index, line in enumerate(lines):
        if rows and "本报告期末" in "".join(line.split()):
            break
        parts = tuple(re.split(r"\s{2,}", line.strip()))
        if len(parts) >= 4 and all(re.fullmatch(_PERCENT, part) for part in parts[-4:]):
            rows.append((index, parts[-4:]))
            parts = parts[:-4]
        label = "".join("".join(parts).split())
        labels.extend(label)
        label_lines.extend([index] * len(label))
    if not rows:
        return None
    header = "".join("".join(lines[:rows[0][0]]).split())
    yuan_header = _NATIVE_AMOUNT.search(header) is not None
    parent = _read_profit_row(_PROFIT_LABEL, "".join(labels), label_lines, rows, yuan_header)
    core = _read_profit_row(_CORE_LABEL, "".join(labels), label_lines, rows, yuan_header)
    if parent is None and core is None:
        return None
    growth = parent[1] if parent is not None else ""
    percent_unit = growth.endswith(("%", "％")) or re.search(r"[（(][%％][）)]", header) is not None
    return (parent[0] if parent is not None else None, core[0] if core is not None else None,
            Decimal(growth.replace(",", "").rstrip("%％")) if growth and percent_unit else None)


def _table_cells(section: str, pattern: str, count: int) -> tuple[str, ...]:
    matches: list[tuple[str, ...]] = []
    lines = section.splitlines()
    for index, line in enumerate(lines):
        cells = re.split(r"\s{2,}", line.strip())
        if len(cells) not in (count, count + 1) or not all(_VALUE_CELL.fullmatch(cell) for cell in cells[-count:]):
            continue
        label = "".join(cells[0].split()) if len(cells) == count + 1 else ""
        if not label and 0 < index < len(lines) - 1:
            label = "".join(lines[index - 1].split()) + "".join(lines[index + 1].split())
        if re.fullmatch(pattern, label):
            matches.append(tuple(cells[-count:]))
    return matches[0] if len(matches) == 1 else ()


def _scaled_table_book_value(text: str, period: date, expected: float | None) -> float | None:
    """Read just the explicitly denominated current BPS cell of a three-column balance sheet."""
    headings = tuple(_BALANCE_HEADING.finditer(text, 0, 12000))
    if len(headings) != 1:
        return None
    body = text[headings[0].end():headings[0].end() + 14000]
    end = _BALANCE_END.search(body)
    if end is None:
        return None
    lines = [line.strip() for line in body[:end.start()].splitlines() if line.strip()]
    compact = ["".join(line.split()).translate(_HEADER_SYMBOLS) for line in lines]
    section = "".join(compact)
    if section.count("每股净资产") != 1 or re.search(r"美元|港元|欧元|调整前|调整后|[√✓☑\uf052]是", section):
        return None

    start = _balance_rows_start(compact, period.year)
    if start is None:
        return None
    units = [line for line in compact[:start] if line.startswith(("单位：", "单位:"))]
    if len(units) != 1 or not _SCALED_YUAN.fullmatch(units[0]):
        return None
    for index in range(start, min(start + 24, len(lines))):
        if re.match(r"单位[:：]|注[:：]|项目|本报告期|上年度末|[0-9]{4}年|[0-9]+\.[0-9]+[\u4e00-\u9fff]", compact[index]):
            break
        cells = re.split(r"\s{2,}", lines[index])
        if len(cells) == 4:
            label = "".join(cells[0].split())
        elif len(cells) == 3 and index > start and index + 1 < len(lines):
            label = compact[index - 1] + compact[index + 1]
        else:
            continue
        if (
            _PER_SHARE_YUAN.fullmatch(label)
            and re.fullmatch(_AMOUNT, cells[-3])
            and re.fullmatch(_AMOUNT, cells[-2])
            and re.fullmatch(_PERCENT, cells[-1])
        ):
            return _matching_ratio(expected, Decimal(cells[-3].replace(",", "")))
    return None


def _balance_rows_start(compact: list[str], year: int) -> int | None:
    """Require exactly one table ordered as current end, prior year end, change."""
    starts = []
    for index, line in enumerate(compact):
        if line == "项目本报告期末上年度末":
            if compact[index + 1:index + 2] == ["增减变动幅度(%)"]:
                starts.append(index + 2)
            elif compact[index + 1:index + 3] == ["增减变动幅", "度(%)"]:
                starts.append(index + 3)
        elif line == f"项目{year}年9月30日{year - 1}年12月31日比上年末增减(%)":
            starts.append(index + 1)
        elif compact[index:index + 3] == [f"{year}年{year - 1}年较上年末", "项目", "9月30日12月31日增减(%)"]:
            starts.append(index + 3)
    return starts[0] if len(starts) == 1 else None


def _book_value(body: str, report_date: date, expected: float | None) -> float | None:
    """Only an explicitly labelled per-share net asset in the current end-date column."""
    header = rf"(?:本报告期末\s{{2,}}上年度末|{report_date.year}年末\s{{2,}}{report_date.year - 1}年末)"
    tables = tuple(re.finditer(r"(?m)^[^\S\n]*" + header + r"[^\n]*\n", body))
    if len(tables) != 1:
        return None
    rows = []
    for line in body[tables[0].end():].splitlines()[:15]:
        if not line.strip():
            continue
        cells = re.split(r"\s{2,}", line.strip())
        if len(cells) < 3 or not all(_VALUE_CELL.fullmatch(cell) for cell in cells[1:]):
            break
        if re.fullmatch(_BPS, "".join(cells[0].split())):
            rows.append(cells[1])
    if len(rows) != 1 or not re.fullmatch(_AMOUNT, rows[0]):
        return None
    return _matching_ratio(expected, Decimal(rows[0].replace(",", "")))


def _period_report(row: CompanyFinancial, document: CompanyDocument, *, compare_supplier: bool) -> CompanyFinancial | None:
    """First-quarter and half-year current-period columns, or a labelled annual column."""
    heading = _METRICS.search(document.text, 0, 32000) or re.search(r"主要\s*会计\s*数据", document.text[:32000])
    if heading is None:
        return None
    section = document.text[heading.end():heading.end() + 9000]
    end = re.search(r"(?m)^\s*(?:[（(][二三][）)]\s*非经常性损益|[一二三四五六七八九十]+[、．]|(?:第[二三四]节))", section)
    if end is not None:
        section = section[:end.start()]
    section = section.partition("公司主要会计数据和财务指标的说明")[0]
    year = row.report_date.year
    if row.report_date.month == 12:
        columns = rf"{year}年\s{{2,}}{year - 1}年\s{{2,}}本年比上年增减(?:[（(]%[）)])?\s{{2,}}{year - 2}年"
        count = 4
    else:
        columns = r"本报告期\s{2,}上年同期\s{2,}本报告期比上年同期增减(?:[（(]%[）)])?"
        count = 3
    headers = tuple(re.finditer(r"(?m)^[^\S\n]*" + columns + r"[^\S\n]*$", section))
    if re.search(r"美元|港元|欧元|万元|亿元|千元|调整前|调整后|[√✓☑]是", section):
        return None
    if len(headers) == 1:
        header = section[:headers[0].end()]
        table = section[headers[0].end():]
    elif row.report_date.month == 6:
        wrapped = re.search(r"(?m)^[ \t]*本报告期[ \t]{2,}本报告期比上年\s*主要会计数据[ \t]{2,}上年同期"
                            r"\s*[（(]1[－—-]6月[）)][ \t]{2,}同期增减[（(][%％][）)][ \t]*$", section)
        if wrapped is None:
            return None
        header = section[:wrapped.end()]
        table = section[wrapped.end():]
    else:
        return None
    table = re.split(r"(?m)^\s*(?:本报告期末|[0-9]{4}年末)\s{2,}", table, maxsplit=1)[0]
    currency = _NATIVE_AMOUNT.search("".join(header.split())) is not None
    quoted_pct = re.search(r"增减[（(][%％][）)]", "".join(header.split())) is not None
    ratio_table = table
    if row.report_date.month == 6:
        metrics = re.search(r"(?m)^\s*[（(]二[）)]\s*主要财务指标\s*\n"
                            r"[ \t]*本报告期[ \t]{2,}本报告期比上年同期\s*主要财务指标[ \t]{2,}上年同期"
                            r"\s*[（(]1[－—-]6月[）)][ \t]{2,}增减[（(][%％][）)][ \t]*$", section)
        if metrics is not None:
            ratio_table = section[metrics.end():]
    profits = []
    growths = []
    for label, expected, expected_growth in (
        (_PROFIT_LABEL, row.parent_net_profit, row.net_profit_growth_pct),
        (_CORE_LABEL, row.core_net_profit, row.core_profit_growth_pct),
    ):
        cells = _table_cells(table, label if currency else label + r"(?<=[）)])", count)
        amount = Decimal(cells[0].replace(",", "")) if cells and re.fullmatch(_AMOUNT, cells[0]) else None
        value = float(amount) if amount is not None and (not compare_supplier or expected is None or Decimal(str(expected)) == amount) else None
        profits.append(value if value is not None and math.isfinite(value) else None)
        growths.append(_matching_ratio(expected_growth if compare_supplier else None, Decimal(cells[2].rstrip("%％").replace(",", "")))
                       if profits[-1] is not None and re.fullmatch(_PERCENT, cells[2])
                       and (quoted_pct or cells[2].endswith(("%", "％"))) else None)
    def metric(label: str, expected: float | None, column: int, percent: bool = False) -> float | None:
        selected = table if column == 2 else ratio_table
        cells = _table_cells(selected, label, count)
        if not cells:
            return None
        raw = cells[column]
        if percent and not raw.endswith(("%", "％")):
            if column == 2 and not quoted_pct:
                return None
            if column == 0 and not _table_cells(selected, r"加权平均净资产收益率[（(][%％][）)]", count):
                return None
        value = raw.rstrip("%％")
        return _matching_ratio(expected if compare_supplier else None, Decimal(value.replace(",", ""))) if re.fullmatch(_AMOUNT, value) else None

    report = CompanyFinancial(
        row.code, row.report_date, document.disclosure.published_at,
        metric(r"基本每股收益[（(]元[/／]股[）)]", row.basic_eps, 0),
        _book_value(section, row.report_date, row.book_value_per_share if compare_supplier else None),
        metric(r"营业总收入(?:[（(]元[）)])?", row.revenue_growth_pct, 2, True),
        growths[0], growths[1], metric(r"加权平均净资产收益率(?:[（(][%％][）)])?", row.roe_pct, 0, True),
        profits[0], profits[1],
    )
    return report if any(value is not None for _, value in CompanyFinancialSourceValues(report)) else None


def _read_profit_row(
    pattern: str,
    labels: str,
    label_lines: list[int],
    rows: list[tuple[int, tuple[str, ...]]],
    yuan_header: bool,
) -> tuple[Decimal, str] | None:
    matches = tuple(re.finditer(pattern, labels))
    if len(matches) != 1:
        return None
    match = matches[0]
    if not yuan_header and not match[0].endswith(("元）", "元)")):
        return None
    first, last = label_lines[match.start()], label_lines[match.end() - 1]
    candidates = tuple(values for index, values in rows if first <= index <= last)
    if not candidates:
        candidates = tuple(values for index, values in rows if index == last + 1)
    if len(candidates) != 1 or re.fullmatch(_AMOUNT, candidates[0][2]) is None:
        return None
    values = candidates[0]
    return Decimal(values[2].replace(",", "")), values[3]


__all__ = [
    "CompanyFinancialAdmission", "CompanyFinancialRevisionProof", "CompanyQualifiedFinancialOriginal",
    "ConfirmsCompanyFinancialOriginal", "MatchCompanyFinancialOriginal", "ReadCompanyOriginalFinancialValues",
]
