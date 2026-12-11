"""Cross-check a frozen pledge snapshot against supplied ChinaClear and Eastmoney source files."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from itertools import islice
from pathlib import Path
from zipfile import ZipFile

from openpyxl import load_workbook

from trader.infra.sqlite_connection import SqliteConnection

_REGISTER_HEADER = ("统计日期", "证券代码", "证券简称", "质押笔数(笔)", "无限售股份质押数量(万)", "有限售股份质押数量(万)", "A股总股本(万)", "质押比例（%）")
_HUNDREDTH = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class PledgeRegisterFiles:
    register: Path
    capital: Path


@dataclass(frozen=True, slots=True)
class _RegisteredBalance:
    unrestricted: Decimal
    restricted: Decimal
    capital: Decimal
    ratio: Decimal


@dataclass(frozen=True, slots=True)
class PledgeRegisterComparison:
    code: str
    registered: _RegisteredBalance
    observed_ratio: Decimal
    total_shares: int | None
    a_shares: int | None
    notice_day: date | None
    notice_id: str
    result: str


@dataclass(frozen=True, slots=True)
class PledgeRegisterAudit:
    day: date
    register_sha256: str
    capital_sha256: str
    register_stocks: int
    capital_records: int
    observed_stocks: int
    register_observations: int
    matching_ratios: int
    zero_ratios_with_balance: int
    rows: tuple[PledgeRegisterComparison, ...]

    @property
    def matching_denominators(self) -> int:
        return sum(row.result == "同口径分母在披露精度下一致" for row in self.rows)


def _bounded_read(path: Path) -> bytes:
    with path.open("rb") as stream:
        content = stream.read(2 * 1024 * 1024 + 1)
    if len(content) > 2 * 1024 * 1024:
        raise ValueError("质押审计原件超过 2 MiB")
    return content


def _displayed(value: object) -> Decimal:
    if not re.fullmatch(r"[0-9]{1,14}(?:\.[0-9]{1,2})?", str(value)):
        raise ValueError("中登质押周报数值或披露精度不符")
    return Decimal(str(value))


def _read_register(content: bytes, day: date) -> dict[str, _RegisteredBalance]:
    with ZipFile(BytesIO(content)) as workbook_zip:
        entries = workbook_zip.infolist()
        if len(entries) > 128 or sum(x.file_size for x in entries) > 16 * 1024 * 1024:
            raise ValueError("中登质押周报展开后超限")
    book = load_workbook(BytesIO(content), read_only=True)
    try:
        sheet = book["股票质押信息"]
        # The weekly export declares only the title cell as its worksheet dimension.
        sheet.reset_dimensions()
        rows = iter(sheet.iter_rows(values_only=True, max_col=9))
        title = next(rows, ())
        if not title or title[0] != "单一股票质押比例(中国结算每周公布)":
            raise ValueError("中登质押周报标题不符")
        next(rows, None)
        if next(rows, ())[1:] != _REGISTER_HEADER:
            raise ValueError("中登质押周报列名或单位不符")
        balances: dict[str, _RegisteredBalance] = {}
        for index, row in enumerate(islice(rows, 10001)):
            _, stat_day, code, _, _, unrestricted, restricted, capital, ratio = row
            if index == 10000 or str(stat_day) != day.strftime("%Y%m%d"):
                raise ValueError("中登质押周报日期不符合本轮快照或超出行数上限")
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code) or code in balances:
                raise ValueError("中登质押周报证券身份无效或重复")
            balance = _RegisteredBalance(_displayed(unrestricted), _displayed(restricted), _displayed(capital), _displayed(ratio))
            if balance.capital <= 0 or balance.ratio > 100:
                raise ValueError("中登质押周报分母或比例超出范围")
            balances[code] = balance
        if not balances:
            raise ValueError("中登质押周报没有证券")
        return balances
    finally:
        book.close()


def _positive_shares(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _provider_day(value: object) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        return None


def AuditPledgeRegister(
    files: PledgeRegisterFiles, source: SqliteConnection, scope: str, stocks: set[str], cutoff: datetime,
) -> PledgeRegisterAudit:
    """Compare displayed units at the frozen observation date without admitting exact pledged shares."""
    frozen = source.run("SELECT day FROM company_pledge_day WHERE scope=?", (scope,)).fetchone()
    if frozen is None:
        raise ValueError("本轮尚未冻结质押日期")
    day = date.fromisoformat(frozen[0])
    if day > cutoff.date():
        raise ValueError("质押快照日期晚于本轮截止日")
    register_raw = _bounded_read(files.register)
    balances = _read_register(register_raw, day)
    capital_raw = _bounded_read(files.capital)
    payload = json.loads(capital_raw)
    result = payload.get("result") if isinstance(payload, dict) and payload.get("success") is True else None
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise ValueError("缺少股本供应商结果")
    records = result["data"]
    if result.get("pages") != 1 or result.get("count") != len(records) or not 1 <= len(records) <= 1000:
        raise ValueError("需要完整的一页同日股本样本")
    observed = {code: Decimal(str(ratio)) for code, ratio in source.run(
        "SELECT code,ratio FROM company_ratio_observation WHERE scope=? AND component='pledge' AND day=? AND ratio IS NOT NULL",
        (scope, day.isoformat()),
    ) if code in stocks}
    compared: list[PledgeRegisterComparison] = []
    seen: set[str] = set()
    for row in records:
        if not isinstance(row, dict) or _provider_day(row.get("END_DATE")) != day:
            raise ValueError("股本样本生效日期不符合本轮质押快照")
        code = row.get("SECURITY_CODE")
        if code not in observed or code not in balances:
            continue
        if code in seen:
            raise ValueError("同日股本样本证券身份重复")
        seen.add(code)
        balance = balances[code]
        total = _positive_shares(row.get("TOTAL_SHARES"))
        a_shares = _positive_shares(row.get("TOTAL_A_SHARES"))
        notice = _provider_day(row.get("NOTICE_DATE"))
        notice_id = str(row.get("INFO_CODE") or "")
        venue = "SH" if code.startswith("6") else "SZ" if code.startswith(("0", "3")) else None
        if venue is None or row.get("SECUCODE") != f"{code}.{venue}" or row.get("IS_USE") != "1":
            status = "证券身份或有效状态未核实"
        elif not re.fullmatch(r"AN[0-9]+", notice_id) or notice is None or notice >= cutoff.date():
            status = "披露日或公告标识不足以证明截止时已披露"
        elif a_shares is None or total is None or a_shares != total:
            status = "A股股本与发行人总股本口径不一致或缺值"
        elif (Decimal(a_shares) / 10000).quantize(_HUNDREDTH, rounding=ROUND_HALF_UP) != balance.capital:
            status = "同日股本与中登A股分母不一致"
        elif observed[code] != balance.ratio:
            status = "本轮比例与中登披露不一致"
        else:
            status = "同口径分母在披露精度下一致"
        compared.append(PledgeRegisterComparison(code, balance, observed[code], total, a_shares, notice, notice_id, status))
    available = observed.keys() & balances.keys()
    zero_with_balance = sum(observed[code] == balances[code].ratio == 0 and
        (balances[code].restricted > 0 or balances[code].unrestricted > 0) for code in available)
    return PledgeRegisterAudit(day, hashlib.sha256(register_raw).hexdigest(), hashlib.sha256(capital_raw).hexdigest(),
        len(balances), len(records), len(observed), len(available), sum(balances[k].ratio == observed[k] for k in available),
        zero_with_balance, tuple(sorted(compared, key=lambda item: item.code)))
