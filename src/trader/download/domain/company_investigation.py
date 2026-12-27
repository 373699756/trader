"""Identify the investigated party independently of the issuer's disclosure statement."""

import re

_ISSUER = r"(?:本公司|上市公司|(?:^|[，,。；;：:])公司)"
_REGULATOR = (
    r"(?:中国证券监督管理委员会|中国证监会|证监会|[\u4e00-\u9fff]{2,5}证监局)"
    r"(?:[（(]以下简称[：:]?[“\"]?(?:中国)?证监会[”\"]?[）)])?"
)
_ISSUER_RECEIPT = re.compile(
    rf"{_ISSUER}(?:于[年月日0-9近日前]{{1,14}}|近日)?(?:收到|接到|获送达)"
    rf"(?:{_REGULATOR})?(?:(?:向|对)(?:本公司|上市公司|公司))?(?:出具的?|下发的?|送达的?)?《?立案告知书"
)
_ISSUER_CASE = re.compile(rf"(?:决定对(?:本公司|上市公司)立案|{_ISSUER}被立案)")
_OTHER_PARTY = re.compile(
    r"(?:子公司|参股公司|董事(?!会)|监事(?!会)|高级管理人员|高管|总经理|股东|实际控制人)"
    r"[^。；;，,]{0,48}(?:立案|调查)"
    r"|对(?!(?:本公司|上市公司|公司)(?:立案|出具|送达|下发))[^。；;，,]{1,48}立案"
    r"|(?:当事人|立案对象|调查对象|被调查人)(?:为|是|[：:])(?!(?:本公司|上市公司|公司)(?:[。；;，,]|$))"
)


def IsCompanyInvestigationNotice(text: str) -> bool:
    return any(marker in text for marker in ("立案告知书", "收到立案", "决定立案", "被立案"))


def HasIssuerInvestigationEvidence(title: str, body: str) -> bool:
    """Require a direct receipt or investigation and reject conflicting named targets."""
    text = body.replace(title, "", 1) if title.endswith("公告") else body
    if _OTHER_PARTY.search(text):
        return False
    return _ISSUER_RECEIPT.search(text) is not None or _ISSUER_CASE.search(text) is not None


__all__ = ["HasIssuerInvestigationEvidence", "IsCompanyInvestigationNotice"]
