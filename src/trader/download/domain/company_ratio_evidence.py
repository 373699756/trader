"""Require affirmative issuer responsibility for a measured capital ratio."""

import re
from decimal import Decimal

_ASSURANCE = re.compile(
    r"本公司(?:及)?(?:董事会(?:及)?(?:全体(?:董事|成员))?)?保证"
    r"(?:本公告|公告|信息披露|披露的信息)(?:的)?(?:内容)?"
    r"(?:真实[、，,]准确(?:[、，,]|和)完整|不存在(?:任何)?虚假记载)"
)
_UNCERTAIN = (
    "不保证", "不能保证", "无法保证", "不予保证", "未经核实", "尚待", "待核", "有误",
    "已失效", "作废", "撤销", "初步统计", "另行核实", "仅供参考", "以另行公告为准", "示例", "假设",
)


def HasCompanyRatioAssurance(compact: str, *, before: int = 1200) -> bool:
    return _ASSURANCE.search(compact[:min(before, 1200)]) is not None and not any(marker in compact for marker in _UNCERTAIN)


def CompanySharePercentage(shares: int, total: int) -> Decimal:
    """Compare at the disclosed precision but retain the exact basis for threshold decisions."""
    if total <= 0 or not 0 <= shares <= total:
        raise ValueError("company_share_count_invalid")
    return Decimal(shares * 100) / total


__all__ = ["CompanySharePercentage", "HasCompanyRatioAssurance"]
