"""Evidence required to distinguish an actual risk closure from a pending request."""

import re

from trader.download.domain.company_events import CompanyRiskType

COMPANY_CLOSURES_REQUIRING_PROOF = frozenset((
    CompanyRiskType.OFFICIAL_INVESTIGATION,
    CompanyRiskType.ILLEGAL_GUARANTEE,
    CompanyRiskType.FORCED_DELISTING,
    CompanyRiskType.FUND_OCCUPATION,
))
_CLOSURE = r"(?:(?:立案)?调查终结|终止调查|撤销立案|不予处罚决定)"
_CONTRADICTED = re.compile(
    rf"(?<!未)(?<!不)(?<!没有)(?:撤销|撤回|废止|取消)(?:原|此前|前述|上述|关于|《){{0,3}}{_CLOSURE}"
    rf"|(?:{_CLOSURE}(?:的?(?:决定书?|通知书?|结论|表述|公告))?|(?:该|上述|前述|原)(?:决定书?|通知书?|结论))"
    r"(?:现已|已经|现|已)?(?:被|予以)?(?:撤销|撤回|作废|废止|取消|失效|无效|未生效|有误|不实)"
    rf"|(?:尚未|未曾|未|并非|没有|不予)(?:收到|作出|认定|确认|决定|有关|关于|《){{0,3}}{_CLOSURE}"
    rf"|(?:未曾?|没有)(?:收到|接到|获悉|确认)[^。；;，,]{{0,48}}{_CLOSURE}"
    r"|调查(?:尚未|并未|未|没有)终结|仍(?:在|处于)调查中|继续(?:对本公司)?调查"
)
_PENDING = re.compile(
    r"(?:申请|请求|提请|建议|拟|计划|预计|可能|能否|是否|如|若|将|尚待|有待|待批准|未|没有|不予|拒绝|驳回)"
    rf"[^。；;，,]{{0,64}}{_CLOSURE}|{_CLOSURE}(?:的)?(?:申请|请求|建议|尚待|待批|尚需|有待|未获)"
)
_AUTHORITY = re.compile(r"中国证券监督管理|证监会|证监局|证券交易所|人民法院|监管局|公安机关")
_DECISION = re.compile(
    rf"(?:^|已|现|决定|裁定|确认|批准|正式|予以|通知|号|[：:]){_CLOSURE}(?=$|并|且|[》】])"
    rf"|(?:收到|接到|作出|出具|送达|下发)[^，,]{{0,96}}{_CLOSURE}(?:通知书?|决定书?|书)(?=$|[《》【（(〔]|并|且)"
)
_GUARANTEE = r"(?:违规|违法)?担保(?:责任|义务)?"
_GUARANTEE_RELEASE = re.compile(
    rf"(?:已(?:经)?(?:全部|完全)?解除(?:了)?(?:上述|该笔|该项|全部)?{_GUARANTEE}"
    rf"|{_GUARANTEE}(?:已(?:经)?(?:全部|完全)?|全部已)(?:解除|终止))(?=$|[，,。；;！？!?])"
)
_GUARANTEE_DISPUTE = re.compile(
    r"申请|请求|拟|计划|预计|可能|能否|是否|如(?:果|已)|若|待批|尚待|尚需|未生效|不生效|驳回|部分解除"
    r"|解除部分|未获|未能|仍需|仍在|没有|并非|否认|不实|撤销|撤回|作废|失效|有误|无效"
    r"|(?:未|无法|不能|难以)(?:证明|证实|确定|确认|核实|免除|消除)|假设|以为|不代表|不等于|须待|待生效"
    r"|(?:尚有|仍有|剩余|尚存|仍然承担|继续承担)[^。；;，,]{0,32}担保"
)
_DELISTING_ACTION = r"(?:撤回终止上市(?:决定)?|终止强制退市(?:程序)?|撤销(?:强制)?退市决定)"
_DELISTING_DECISION = re.compile(
    rf"(?:已(?:经)?(?:正式)?|(?:决定|裁定)[，,：:]?|予以|正式){_DELISTING_ACTION}(?=$|[，,》]|并|且)"
)
_OCCUPATION = r"(?:资金占用(?:事项|问题|款项|涉及的资金)?|占用(?:的)?资金)"
_SETTLEMENT = re.compile(
    rf"(?:{_OCCUPATION}(?:已(?:经)?(?:全部|全额)|(?:全部|全额)已)(?:归还|清偿|解除)"
    rf"|已(?:经)?(?:全部|全额)(?:归还|清偿|解除)(?:了)?(?:上述|该笔|该项)?{_OCCUPATION}"
    rf"|资金占用(?:事项|问题)?已(?:经)?解除|已(?:经)?解除(?:上述|该项)?资金占用)(?=$|[，,]|并|且)"
)
_DISPUTED_CLOSURE = re.compile(
    r"申请|请求|拟|预计|计划|预期|承诺|可能|有望|是否|能否|假设|如(?:果|已|资金|本公司|证券)|若|尚需|须经|尚待|待批|待核"
    r"|驳回|否决|不予|不同意|否认|没有|并非|不实|误传|谣言|传闻|失实|未能|未获|无效|作废|失效|有误|不成立|暂缓|部分归还"
    r"|部分清偿|部分解除|仍有|尚有|尚存|未归还|未清偿|未撤销|未撤回|继续执行|仍然有效|仍在执行"
    r"|未(?:曾)?(?:收到|接到|作出|决定)|不代表|不等于|不意味着|待确认|仍需"
    rf"|(?:未|不|无法|拒绝|反对)[^。；;，,]{{0,32}}{_DELISTING_ACTION}"
    r"|(?:未|难以|无法|不能|不代表|不等于)(?:证明|证实|确定|确认|核实|表明|已)"
    r"|(?:该|上述|前述|本次)(?:决定|结论|通知)(?:书)?(?:现已|已)?(?:被)?(?:撤销|撤回|废止)"
)


def _confirmed_delisting_or_settlement(title: str, body: str, kind: CompanyRiskType) -> bool:
    """Require an effective decision or completed settlement by the named party."""
    if (_DISPUTED_CLOSURE.search(title) or _DISPUTED_CLOSURE.search(body)
        or "生效" in re.sub(r"已(?:经)?(?:正式)?生效", "", title + "。" + body)):
        return False
    for sentence in re.split(r"[。；;！？!?]", body):
        if (re.search(r"子公司|参股公司|其他公司|第三方|董事(?!会)|监事|高管|将于|将会", sentence)
            or not re.search(r"本公司|上市公司|^公司|控股股东|实际控制人|大股东|持股5%以上|5%以上股东", sentence)):
            continue
        if kind is CompanyRiskType.FORCED_DELISTING:
            if re.search(r"证券交易所|上交所|深交所|人民法院", sentence) and _DELISTING_DECISION.search(sentence):
                return True
        elif _SETTLEMENT.search(sentence):
            return True
    return False


def _confirmed_guarantee_release(title: str, body: str) -> bool:
    """Only an affirmative release for the named obligor may end a guarantee."""
    if (_GUARANTEE_DISPUTE.search(title) or _GUARANTEE_DISPUTE.search(body)
        or "生效" in re.sub(r"已(?:经)?(?:正式)?生效", "", title + "。" + body)):
        return False
    for sentence in re.split(r"[。；;！？!?]", body):
        if (not re.search(r"子公司|参股公司|董事|监事|高管|第三方", sentence)
            and re.search(r"本公司|上市公司|^公司|控股股东|实际控制人|大股东|持股5%以上|5%以上股东", sentence)
            and _GUARANTEE_RELEASE.search(sentence)):
            return True
    return False


def IsCompanyInvestigationClosure(title: str) -> bool:
    """Select investigation decisions whose original may disprove the reported closure."""
    return re.search(_CLOSURE, "".join(title.split())) is not None


def IsCompanyInvestigationRevision(title: str, text: str) -> bool:
    return IsCompanyInvestigationClosure(title) and (
        _CONTRADICTED.search(title) is not None or _CONTRADICTED.search(text) is not None
    )


def _confirmed_investigation_closure(title: str, body: str) -> bool:
    if IsCompanyInvestigationRevision(title, body):
        return False
    # The original may repeat the headline before the first issuer statement.
    # A request in that headline is neither a decision nor proof of refusal.
    text = body.replace(title, "", 1) if title.endswith("公告") else body
    for sentence in re.split(r"[。；;！？!?]", text):
        if not _AUTHORITY.search(sentence):
            continue
        for clause in re.split(r"[，,]", sentence):
            if _DECISION.search(clause) and not _PENDING.search(clause):
                return True
    return False


def ConfirmedCompanyRiskClosures(title: str, body: str) -> tuple[CompanyRiskType, ...]:
    if any(marker in body for marker in ("尚未", "未解除", "未终止", "未结案", "未完成")):
        return ()
    conclusions = CompanyRiskClosureTypes(body)
    return tuple(
        kind for kind in CompanyRiskClosureTypes(title) if kind in conclusions
        and (kind is not CompanyRiskType.OFFICIAL_INVESTIGATION or _confirmed_investigation_closure(title, body))
        and (kind is not CompanyRiskType.ILLEGAL_GUARANTEE or _confirmed_guarantee_release(title, body))
        and (kind not in (CompanyRiskType.FORCED_DELISTING, CompanyRiskType.FUND_OCCUPATION)
             or _confirmed_delisting_or_settlement(title, body, kind))
    )


def CompanyRiskClosureTypes(text: str) -> tuple[CompanyRiskType, ...]:
    result: list[CompanyRiskType] = []
    if (any(x in text for x in ("减持结果", "终止减持"))
        or re.search(r"减持(?:股份)?(?:计划)?(?:已)?(?:实施)?(?:完成|完毕|期限(?:已)?届满)", text)
        or "减持" in text and "期限已届满" in text):
        result.append(CompanyRiskType.MAJOR_SHAREHOLDER_REDUCTION)
    if IsCompanyInvestigationClosure(text):
        result.append(CompanyRiskType.OFFICIAL_INVESTIGATION)
    if re.search(_DELISTING_ACTION, text):
        result.append(CompanyRiskType.FORCED_DELISTING)
    if re.search(_OCCUPATION, text) and re.search(r"(?:全部|全额)(?:归还|清偿)|解除", text):
        result.append(CompanyRiskType.FUND_OCCUPATION)
    if "担保" in text and any(x in text for x in ("解除", "全部终止")):
        result.append(CompanyRiskType.ILLEGAL_GUARANTEE)
    text = re.sub(_CLOSURE, "", text)
    if "撤销" in text and "处罚" in text:
        result.extend(
            (CompanyRiskType.ADMINISTRATIVE_PENALTY, CompanyRiskType.FINANCIAL_FRAUD, CompanyRiskType.MAJOR_ILLEGAL)
        )
    if "撤销" in text and "警示函" in text:
        result.append(CompanyRiskType.REGULATORY_WARNING)
    if "撤销" in text and "处分" in text:
        result.append(CompanyRiskType.DISCIPLINARY_ACTION)
    return tuple(result)


def IsCompanyPositiveCancellation(title: str) -> bool:
    text = re.sub(_CLOSURE, "", title)
    return any(marker in text for marker in ("终止", "撤销", "取消"))


__all__ = [
    "COMPANY_CLOSURES_REQUIRING_PROOF",
    "CompanyRiskClosureTypes",
    "ConfirmedCompanyRiskClosures",
    "IsCompanyInvestigationClosure",
    "IsCompanyInvestigationRevision",
    "IsCompanyPositiveCancellation",
]
