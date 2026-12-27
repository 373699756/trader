"""Identify the investigated party independently of the issuer's disclosure statement."""

import re

_ISSUER = r"(?:本公司|上市公司|(?:^|[，,。；;：:])公司)"
_REGULATOR = (
    r"(?:中国证券监督管理委员会|中国证监会|证监会|[\u4e00-\u9fff]{2,5}证监局)"
    r"(?:[（(](?:以下)?简称[：:]?[“\"]?(?:中国)?证监会[”\"]?[）)])?"
)
_ISSUER_RECEIPT = re.compile(
    rf"{_ISSUER}(?:于[年月日0-9近日前]{{1,14}}|近日)?(?:收到|接到|获送达)"
    rf"(?:{_REGULATOR})?(?:(?:向|对)(?:本公司|上市公司|公司))?(?:出具的?|下发的?|送达的?)?《?立案告知书"
)
_DECISION = rf"(?:^|[。；;，,])(?:{_REGULATOR})?决定对"
_SIGNER_NAME = r"(?P<name>[\u4e00-\u9fff（）()A-Za-z0-9]{2,52}股份有限公司)"
_ISSUER_CASE = re.compile(rf"(?:{_DECISION}(?:本公司|上市公司)立案|{_ISSUER}被立案)")
_NAMED_RECEIPT = re.compile(
    r"(?:^|[。；;])(?:一、公司收到立案告知书的情况)?"
    rf"{_SIGNER_NAME}"
    r"[（(](?:以下)?简称[“\"]公司[”\"][）)](?:于(?:今日|近日|\d{4}年\d{1,2}月\d{1,2}日))?收到"
    rf"{_REGULATOR}(?:对公司)?(?:出具的|下发的)?《(?:中国证券监督管理委员会)?立案告知书》"
)
_COMPANY_DECISION = re.compile(rf"{_DECISION}公司立案(?:调查)?(?=[。；;]|$)")
_PENDING_DECISION = re.compile(r"(?:尚未|未曾|未|拟|可能|是否)决定对(?:本公司|上市公司|公司)立案")
_SIGNATURE = re.compile(rf"[。；;]\d{{0,3}}{_SIGNER_NAME}董事会")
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
    if _OTHER_PARTY.search(text) or _PENDING_DECISION.search(text):
        return False
    if _ISSUER_RECEIPT.search(text) or _ISSUER_CASE.search(text):
        return True
    # “公司” alone is ambiguous. Bind the recipient to the signing issuer and
    # require a subsequent decision naming that same alias.
    statement, _, closing = text.rpartition("特此公告")
    signature = _SIGNATURE.match(closing)
    if signature is None:
        return False
    receipt = _NAMED_RECEIPT.search(statement)
    if receipt is None or receipt["name"] != signature["name"]:
        return False
    return _COMPANY_DECISION.search(statement, receipt.end()) is not None


__all__ = ["HasIssuerInvestigationEvidence", "IsCompanyInvestigationNotice"]
