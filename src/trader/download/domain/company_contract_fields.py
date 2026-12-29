"""One parser owns contract measurements and the source statements proving them."""

from __future__ import annotations

import re
import hashlib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from trader.download.domain.company_events import ContractMeasurements
from trader.download.domain.company_field_results import CompanyFieldName, CompanyFieldUnit


COMPANY_CONTRACT_FIELD_RULES = (
    ("contract_amount", "explicit_cny_contract_amount"),
    ("annual_revenue", "explicit_cny_annual_operating_revenue"),
    ("revenue_report_date", "explicit_contract_revenue_year"),
    ("revenue_disclosed_at", "explicit_annual_report_disclosure"),
    ("contract_revenue_pct", "comparable_contract_revenue_ratio"),
    ("amount_basis", "explicit_comparable_contract_basis"),
)
_BINDING_PATTERN = r"合同已生效|合同自签署之日起生效|已签[订署]正式合同|已正式签[订署](?:相关)?合同"
_BINDING_NEGATION = (
    r"(?:尚未|并未|未曾|没有|不会|并非|不是|未|不|拟|计划|预计|将|如果|如(?!下)|若|一旦|是否|能否)[^。；;，,]{0,40}$"
)
_BINDING_BOUNDARY = r"[。；;！？!?]|公告如下[：:]|情况如下[：:]"
_BINDING_DISPUTE = (
    r"框架协议|意向协议|中标候选"
    r"|(?:未|不|没有|尚待|待)(?:能|曾|正式|实际|予以|完全)?生效"
    r"|(?:尚需|须经|需经|尚待|有待|将于|预计|拟于|待批准|待审批)[^。；;]{0,40}生效"
    r"|(?:批准|审批|核准|审议通过|获批|备案)(?:通过)?(?:之日(?:起)?|后)(?:方可|才能|才|始|正式)?生效"
    r"|(?:不|未|无|没有)(?:具有?|具备|产生|发生|构成|形成)?(?:任何|实际|正式)?(?:法律)?(?:约束力|效力)"
    r"|(?:合同|协议)(?:已|已经|仍|尚)?(?:无效|失效|被撤销|被解除)"
    r"|(?:生效条件|生效前提)(?:仍|尚)?未(?:满足|达成|成就)"
)
_CURRENT_CONTRACT = (
    r"(?:^|(?<=[，,。；;：:！？!?]))(?:本次|此次|本|新|该)?(?:签[署订]的?)?"
    r"(?:正式|重大|日常经营|经营)?(?:合同|协议)"
)
_REVENUE_RATIO = re.compile(
    rf"(?:^|(?<=[，,。；;：:）)元])|{_CURRENT_CONTRACT}(?:的?(?:总?金额|签约价|额|总?价款?))?)约?"
    r"(?:占|为|是|相当于)(?:本公司|公司|上市公司)?(?:(?P<year>20[0-9]{2})年度?|(?:上一?|最近一(?:个)?)年度)?"
    r"(?:经审计的?)?(?:营业收入|营收)的?(?:比例|比重)?(?:约为|为约|是约|约是|为|是|约)?[：:]?"
    r"(?P<statement>[^，,。；;！？!?]*)"
)
_CHINESE_DIGITS = str.maketrans("零一二三四五六七八九", "0123456789")
COMPANY_CONTRACT_BINDING_DIGEST = hashlib.sha256(
    "\0".join((_BINDING_PATTERN, _BINDING_NEGATION, _BINDING_BOUNDARY, _BINDING_DISPUTE)).encode("utf-8"),
).digest()


@dataclass(frozen=True, slots=True)
class CompanyContractField:
    field: CompanyFieldName
    value: float | str | date | datetime
    statements: tuple[tuple[str, CompanyFieldUnit], ...]


@dataclass(frozen=True, slots=True)
class CompanyContractFields:
    measurements: ContractMeasurements
    fields: tuple[CompanyContractField, ...]


_CONTRACT_ACTOR = re.compile(
    r"(?P<outside>子公司|参股公司)|"
    r"(?P<issuer>(?:本公司|上市公司|(?:^|[，,：:])公司)"
    r"(?=已|于|拟|与|将|根据|就|决定|经|近日|最近|签署|签订|订立|采购|购买|订购|中标|承包|承接|终止|解除|撤销|取消|履行|"
    r"收到[^。；;]{0,80}中标|被确定为[^。；;]{0,80}中标|为[^。；;]{0,120}中标))|"
    r"(?P<action>合同(?:已生效|自签署之日起生效)|签署|签订|订立|采购|购买|订购|中标|承包|承接|终止|解除|撤销|取消|履行合同)"
)


class CompanyContractActor(Enum):
    ISSUER = "issuer"
    OUTSIDE = "outside"
    UNVERIFIED = "unverified"


def IdentifyCompanyContractActor(title: str, body: str) -> CompanyContractActor:
    if any(marker in title for marker in ("公司及", "公司与", "公司和")):
        return CompanyContractActor.UNVERIFIED
    issuer, outside = False, False
    for sentence in re.split(r"[。；;！？!?]", body):
        actor: CompanyContractActor | None = None
        issuer_action = False
        has_subsidiary = False
        for token in _CONTRACT_ACTOR.finditer(sentence):
            if token.lastgroup == "action" and token.group() in {"签署", "签订"} and re.match(
                r"方|主体|概况|情况|事宜|流程|程序", sentence[token.end():]
            ):
                continue
            if token.lastgroup == "outside":
                prefix = sentence[max(0, token.start() - 24):token.start()]
                if actor is CompanyContractActor.ISSUER:
                    return CompanyContractActor.UNVERIFIED
                if re.search(r"(?:公司|本公司|上市公司)(?:及|与|和)(?:其)?(?:全资|控股)?$", prefix):
                    return CompanyContractActor.UNVERIFIED
                if re.search(r"(?:不是|并非|不属于|不涉及|不含|不包括|未涉及)[^，,]{0,8}$", prefix):
                    return CompanyContractActor.UNVERIFIED
                actor = CompanyContractActor.OUTSIDE
                has_subsidiary = True
            elif token.lastgroup == "issuer":
                actor = CompanyContractActor.ISSUER
            elif actor is CompanyContractActor.OUTSIDE:
                outside = True
            elif actor is CompanyContractActor.ISSUER:
                issuer, issuer_action = True, True
            elif re.search(
                r"公司(?:于[^。；;]{0,30}|已|拟|与[^。；;]{0,30})?$",
                sentence[max(0, token.start() - 64):token.start()],
            ):
                # A legal name or undeclared alias is not proof that every
                # contract belongs to the previously mentioned subsidiary.
                return CompanyContractActor.UNVERIFIED
        if issuer_action and has_subsidiary:
            # Roles in a shared sentence may be counterparties or co-signers.
            # Its numeric fields cannot safely share one issuer scope.
            return CompanyContractActor.UNVERIFIED
    if issuer and not outside:
        return CompanyContractActor.ISSUER
    return CompanyContractActor.OUTSIDE if outside and not issuer else CompanyContractActor.UNVERIFIED


def ExtractCompanyContractFields(body: str, published: datetime) -> CompanyContractFields:
    """Parse verified, whitespace-compacted subject text and retain its statements."""
    if published.utcoffset() is None:
        raise ValueError("company_contract_fields_time_invalid")
    binding = any(
        re.search(_BINDING_NEGATION, re.split(_BINDING_BOUNDARY, body[:match.start()])[-1]) is None
        for match in re.finditer(_BINDING_PATTERN, body)
    ) and re.search(_BINDING_DISPUTE, body) is None
    amount = _single_amount(
        rf"{_CURRENT_CONTRACT}的?(?:额|总?金额)(?:[（(](?:不含税|含税)[）)])?"
        r"(?:为|约为)?[：:]?人民币([0-9]+(?:[,，][0-9]{3})*(?:\.[0-9]+)?)(亿|万)?元", body,
    )
    revenue = _single_amount(
        r"(20[0-9]{2})年度(?:经审计的)?营业收入(?:为|合计)?[：:]?人民币([0-9]+(?:[,，][0-9]{3})*(?:\.[0-9]+)?)(亿|万)?元", body,
    )
    disclosure = _annual_report_disclosure(body, int(revenue[1]), published) if revenue else None
    disclosed = disclosure[0] if disclosure is not None else None
    amount_net = _net_statement(body, amount) if amount is not None else None
    revenue_net = _net_statement(body, revenue) if revenue is not None else None
    comparable = amount_net is not None and revenue_net is not None and disclosed is not None
    contract_amount = float(amount[1].replace(",", "").replace("，", "")) * _amount_unit(amount[2]) if amount else None
    annual_revenue = float(revenue[2].replace(",", "").replace("，", "")) * _amount_unit(revenue[3]) if revenue else None
    references = tuple(re.finditer(r"(20[0-9]{2})(?:年度|年)(?:经审计的?)?营业收入", body))
    reference_years = {int(match[1]) for match in references}
    reference_date = date(int(revenue[1]), 12, 31) if revenue else (
        date(next(iter(reference_years)), 12, 31) if len(reference_years) == 1 else None
    )
    ratio = 100 * contract_amount / annual_revenue if (
        comparable and contract_amount is not None and annual_revenue is not None and annual_revenue > 0
    ) else None
    declared = tuple(_REVENUE_RATIO.finditer(body))
    if ratio is None or reference_date is None or any(
        not _consistent_ratio(match, reference_date.year, ratio) for match in declared
    ):
        comparable, ratio = False, None
    measurements = ContractMeasurements(
        contract_amount, annual_revenue, reference_date, disclosed, ratio, binding,
        "comparable" if comparable else "unknown",
    )
    fields: list[CompanyContractField] = []
    if amount is not None and contract_amount is not None:
        fields.append(CompanyContractField("contract_amount", contract_amount, ((amount[0], "cny"),)))
    if revenue is not None and annual_revenue is not None and reference_date is not None and reference_date < published.date():
        fields.append(CompanyContractField("annual_revenue", annual_revenue, ((revenue[0], "cny"),)))
    year_statement = revenue[0] if revenue is not None else references[0][0] if references else None
    if reference_date is not None and reference_date < published.date() and year_statement is not None:
        fields.append(CompanyContractField("revenue_report_date", reference_date, ((year_statement, "date"),)))
    if disclosure is not None:
        fields.append(CompanyContractField("revenue_disclosed_at", disclosure[0], ((disclosure[1], "time"),)))
    if comparable and amount_net is not None and revenue_net is not None and disclosure is not None:
        inputs: tuple[tuple[str, CompanyFieldUnit], ...] = (
            (amount_net, "cny"), (revenue_net, "cny"), (disclosure[1], "time"),
        )
        fields.append(CompanyContractField("amount_basis", "comparable", inputs))
        if ratio is not None:
            inputs += tuple((match[0], "percent") for match in declared)
            fields.append(CompanyContractField("contract_revenue_pct", ratio, inputs))
    return CompanyContractFields(measurements, tuple(fields))


def _single_measurement(pattern: str, body: str) -> re.Match[str] | None:
    matches = tuple(re.finditer(pattern, body))
    return matches[0] if len(matches) == 1 else None


def _single_amount(pattern: str, body: str) -> re.Match[str] | None:
    match = _single_measurement(pattern, body)
    if match is None:
        return None
    # A match ending at 元 can be just the lower bound or the first instalment.
    suffix = re.sub(r"^整?(?:[（(](?:不含税|含税)[）)])?", "", body[match.end():], count=1)
    if suffix and suffix[0] not in "。；;！？!?，," and not suffix.startswith(("占", "约占")):
        return None
    if re.match(r"[，,。；;](?:另(?:加|付|需|有|计|收)|还需|外加|加上|加计|以及|并加|至|到|人民币|[0-9]+(?:\.[0-9]+)?[亿万]?元)", suffix):
        return None
    return match


def _consistent_ratio(match: re.Match[str], year: int, ratio: float) -> bool:
    if match["year"] is not None and int(match["year"]) != year:
        return False
    # Recognizing the comparison is independent of parsing its value. An
    # unsupported expression cannot be treated as an absent disclosure.
    percentage = _declared_percentage(match["statement"])
    if percentage is None:
        return False
    # A disclosed percentage can be rounded to the number of decimals printed.
    digits = len(percentage.partition(".")[2])
    half_unit = Decimal("0.5").scaleb(-digits)
    difference = Decimal(str(ratio)) - Decimal(percentage)
    return -half_unit <= difference < half_unit


def _declared_percentage(statement: str) -> str | None:
    value = statement.removesuffix("左右")
    numeric = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)[%％]", value)
    if numeric is not None:
        return numeric[1]
    chinese = re.fullmatch(
        r"百分之([零一二三四五六七八九]|[一二三四五六七八九]?十[一二三四五六七八九]?|一百)(?:点([零一二三四五六七八九]+))?",
        value,
    )
    if chinese is None:
        return None
    whole = "100" if chinese[1] == "一百" else chinese[1].translate(_CHINESE_DIGITS)
    if "十" in whole:
        tens, units = whole.split("十")
        whole = (tens or "1") + (units or "0")
    return whole + ("." + chinese[2].translate(_CHINESE_DIGITS) if chinese[2] is not None else "")


def _net_statement(body: str, match: re.Match[str]) -> str | None:
    start = max(body.rfind(separator, 0, match.start()) for separator in ("；", "。", "，", ",")) + 1
    ends = tuple(body.find(separator, match.end()) for separator in ("；", "。", "，", ","))
    end = min((position for position in ends if position >= 0), default=len(body))
    clause = body[start:end]
    return clause if "不含税" in clause and "含税" not in clause.replace("不含税", "") else None


def _annual_report_disclosure(body: str, year: int, published: datetime) -> tuple[datetime, str] | None:
    match = _single_measurement(
        rf"(?:{year}年?年度报告|该年度报告|上述年度报告)于(20\d{{2}})[年/-](\d{{1,2}})[月/-](\d{{1,2}})日?(?:披露|公告)", body,
    )
    if match is None:
        return None
    try:
        disclosed = datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=published.tzinfo)
    except ValueError:
        return None
    return (disclosed, match[0]) if date(year, 12, 31) < disclosed.date() < published.date() else None


def _amount_unit(unit: str | None) -> int:
    return 100_000_000 if unit == "亿" else 10_000 if unit == "万" else 1


__all__ = [
    "COMPANY_CONTRACT_BINDING_DIGEST",
    "COMPANY_CONTRACT_FIELD_RULES",
    "CompanyContractActor",
    "IdentifyCompanyContractActor",
    "CompanyContractField",
    "CompanyContractFields",
    "ExtractCompanyContractFields",
]
