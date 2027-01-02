"""Render confirmed company outcomes and failure evidence without performing I/O."""

from __future__ import annotations

from trader.download.application.company_round_progress import CompanyRequestProgress
from trader.download.application.progress_message import (
    ProgressField,
    ProgressLevel,
    ProgressMessage,
    ProgressState,
    ProgressTask,
)
from trader.download.application.sync_data import SyncResult
from trader.download.domain.company_sync import (
    CompanySyncFamily,
    CompanySyncFamilyResult,
    CompanySyncPauseReason,
    CompanySyncRoundRebuildBlocked,
    CompanySyncRoundResult,
    CompanySyncStepResult,
)
from trader.download.entrypoints.sync_projection import FormatSyncExport

_LABELS = {
    "prepare": "准备资料", "resume": "恢复库存", "financial": "财务", "pledge": "质押", "unlock": "解禁",
    "announcements": "目录", "risk_documents": "正文", "annual_income": "年度营收",
    "publish": "股票发布", "finish": "收尾",
}
_SUMMARY_FAMILIES = {"announcements": "公告", "fields": "字段核验"}
_PAUSE_EXPLANATIONS: dict[CompanySyncPauseReason, str] = {
    "deadline": "达到公司轮次时限",
    "step_limit": "达到本次调度总步数上限",
    "request_limit": "固定轮次的来源请求额度已用完",
    "source_window": "来源派发窗口已结束，剩余时间留给确认和本地处理",
}
_SUMMARY_FAILURES = {
    "preparation_ReferenceDatabaseIncompatibleError": "ST资格及交易日历参考库结构不兼容",
    "preparation_AkshareCalendarTimeoutError": "交易日历准备超时",
    "CompanyDatabaseIncompatibleError": "公司资料库或请求账本结构不兼容，具体范围见上方诊断",
    CompanySyncRoundRebuildBlocked.category: "原请求轮次仍需核对，空库重下载暂缓",
    "ProcessLockError": "另一个任务持有公司同步锁",
}
_REASONS = {
    "timeout": "请求超时", "HttpTimeout": "请求超时", "HttpConnectionError": "连接失败",
    "access_denied": "来源拒绝访问", "rate_limited": "来源限流", "source_stopped": "来源暂缓",
    "disclosure_document_ocr_timeout": "OCR超时", "disclosure_document_ocr_timeout_exhausted": "OCR自动重试已用尽",
    "disclosure_document_unreadable": "PDF无法解析", "disclosure_document_no_text": "PDF未提取到文字",
    "disclosure_document_ocr_low_quality": "OCR文字或置信度不足",
    "disclosure_document_ocr_unavailable": "本机OCR工具不可用",
    "OperationalError": "数据库操作失败", "DatabaseError": "数据库操作失败",
    "OSError": "系统I/O失败", "RuntimeError": "运行步骤失败", "ValueError": "值校验未通过",
    "JSONDecodeError": "接口响应不是有效JSON",
}
_ROUND_REASON_EXPLANATIONS = {
    "financial_first_disclosure_revision_unverified": "财报首次披露时间与后续修订链待核",
    "latest_financial_revision_conflict": "最新财报同一报告期有多个来源版本，冲突数据未用于 D25 评分",
    "financial_rows_skipped": "异常财务行已跳过，明细见 company_sources.sqlite3 的 company_source_task 表（financial_row_failure）",
    "latest_financial_population_unverified": "各股最新财报的全量覆盖待核",
    "pledge_population_coverage_unverified": "质押快照是否覆盖全部合格股票待核",
    "pledge_total_share_denominator_unverified": "质押比例的总股本分母待核",
    "pledge_query_unverified": "质押快照日、分页或合格范围未核齐",
    "pledge_observation_missing": "部分股票缺少同日质押来源记录，不能推定为零",
    "pledge_summary_missing": "已有质押来源记录的股票中仍缺收盘后全体股东质押汇总原文",
    "unlock_population_coverage_unverified": "未来解禁窗口是否覆盖全部合格股票待核",
    "unlock_total_share_denominator_unverified": "解禁比例的总股本分母待核",
    "unlock_query_unverified": "解禁全窗、分页或合格范围未核齐",
    "unlock_observations_unsupported": "多笔或零比例解禁观测仍待逐项核实",
    "unlock_listing_missing": "有单笔正值解禁观测的股票中仍缺上市流通原文",
    "unlock_schedule_missing": "无解禁观测的股票中仍缺覆盖全窗的发行人安排声明原文",
    "source_attempt_unconfirmed": "旧请求已占用额度，响应或落库凭据待核",
    "ratio_page_retry_exhausted": "质押或解禁同页补取已用完一次机会，原请求和缺页仍待核",
    "document_verification_failed": "旧正文的独立下载校验未通过，仍保留原件和请求记录",
    "document_verification_retry_pending": "独立校验遇临时来源错误，冷却期满后再运行可沿原请求轮次重试",
    "disclosure_document_verification_mismatch": "新响应的版本、长度或内容摘要与原件不符",
    "previous_directory_attempt_unconfirmed": "该目录请求已在旧轮次占用额度，等待原响应凭据",
    "accepted_input_count_unconfirmed": "旧步骤接纳数量待核",
    "company_prepared_rules_changed": "本地核验规则已变化，本步未写入，独立采集可继续。请用稳定代码续传复核",
    "issuer_revision_relationship_unverified": "同一发行人公告的新旧修订关系待核",
    "persistent_risk_initial_state_unverified": "公告窗口开始时仍生效的历史风险待核",
    "field_proof_incomplete": "仍有适用字段缺值或字段凭据待核",
    "request_counts_unconfirmed": "步骤中断，终态请求数待核",
    "source_budget_exhausted": "本轮来源请求额度已用完",
    "company_raw_capacity_unavailable": "公告原件空间不足，请核对原件容量、分析预留和磁盘余量，恢复空间后重跑原命令续传",
    "inventory_not_checked": "尚未核对剩余库存",
    "incomplete": "本轮范围尚未处理完",
    "pending": "仍有待处理任务",
    "step_interrupted": "本次步骤中断，沿原回执续传",
    "company_round_page_number_mismatch": "财务返回的页码与请求不符",
    "company_round_total_changed": "财务分页总数变化",
    "company_ratio_source_page_mismatch": "质押或解禁返回页与固定查询不符，整页未接纳",
    "company_ratio_source_key_order_invalid": "质押或解禁返回行乱序或重复，整页未接纳",
    "company_financial_source_time_invalid": "财报期间、披露或更新时间与本轮截止时间不符，整页未接纳",
    "company_round_observation_time_mismatch": "财务观察时点与固定轮次不符",
    "company_financial_group_count_mismatch": "财务查询组的原始行数、页数或回执不一致",
    "company_financial_group_order_changed": "财务相邻页的排序边界发生变化",
    "company_financial_group_order_missing": "已保存的财务页缺少排序边界",
    "company_financial_prefix_receipt_missing": "逐股最新财报查询缺少市场页回执",
    "company_financial_prefix_receipt_mismatch": "逐股最新财报查询与市场页回执不符",
    "company_financial_prefix_targets_invalid": "财务补查股票与已保存的缺口不符",
    "company_financial_exact_scope_missing": "财务定向补查缺少原市场范围",
    "company_financial_exact_scope_changed": "定向财务响应含请求范围外的股票",
    "company_financial_exact_version_changed": "定向财务查询与全市场已取得的报告版本冲突",
    "company_financial_exact_witness_missing": "定向财务响应未复现用于核对的已知报告",
    "company_financial_exact_ineligible": "定向财务组包含当前不符合资格的股票，未接纳本页",
    "company_financial_exact_no_eligible_witness": "已确认的市场页中没有合格见证股，定向财务补查等待新轮次",
    "company_financial_exact_partial_ineligible": "财务定向组已有分页确认，股票资格变化，保留断点并等待新轮次",
    "company_round_notice_outside_window": "财务披露日期超出本轮窗口",
    "cninfo_partition_changed": "巨潮目录返回总数变化",
    "cninfo_page_truncated": "巨潮目录返回页截断",
    "cninfo_page_count_inconsistent": "巨潮目录分页计数不一致",
    "cninfo_duplicate_page_links": "巨潮目录出现重复公告链接，本页无法确认覆盖完整",
    "cninfo_partition_split_page_limit": "巨潮目录查询范围超过单个分区的100页上限",
    "cninfo_query_coverage_mismatch": "巨潮分组去重结果与总目录不一致，尚未确认覆盖",
    "http_555": "来源返回 HTTP 555，未取得可用资料",
    "cninfo_document_cooldown": "巨潮正文连续返回 HTTP 555，已暂缓后续下载。若收尾提示待续，到期后重跑原命令",
    "supplier_input_rejected": "来源返回内容未通过校验，具体原因见错误码",
    "source_retry_pending": "来源请求暂时失败，冷却到期后继续复核",
    "announcement_retry_pending": "公告资料正在冷却或等待续传，其余可处理资料已调度",
    "latest_requested_cutoff_pending": "正从上次断点续传，尚未更新到本次截止时刻",
    "latest_announcement_window_pending": "本次增量公告仍待核对",
    "latest_announcement_original_unverified": "本次增量公告有未能读取的原件，相关字段保留待核",
    "financial_original_unverified": "财报原件或更正资料待核",
    "research_material_deferred": "研究资料可通过 sync company fill 补充",
    "announcement_required_material_not_fully_verified": "公告必要材料的业务证据仍待核",
    "annual_income_disclosure_unverified": "尚无合同披露前有效的年度营收依据",
    "annual_income_reference_year_unverified": "合同引用的营收年度待核",
    "annual_income_outside_window": "合同引用年报超出本轮查询窗口",
    "annual_income_value_or_version_unverified": "年度营收值或对应披露版本待核",
    "latest_financial_publication_pending": "部分最新来源报告仍待正式采用",
    "latest_current_inputs_pending": "最新来源批次或正式字段仍待核对",
    "company_publication_pending": "本轮未取得正式发布凭据",
    "company_round_incomplete": "本轮仍需核对资料范围和正式发布凭据",
    "announcement_directory_retry": "仍有公告目录页暂缓，其他可用目录和公告正文可继续处理",
    "population_members_became_ineligible": "原轮次中部分股票已不符合当前资格",
    "new_population_members_wait_for_refresh": "新增合格股票等待下一轮次",
}


def ExplainCompanyRoundReason(code: str) -> str | None:
    """Return a fixed explanation for a recognized round reason code."""
    return _ROUND_REASON_EXPLANATIONS.get(code)


def ExplainCompanySyncPause(reason: CompanySyncPauseReason | None) -> str:
    """Describe the exact guard that prevented further work, when recorded."""
    return _PAUSE_EXPLANATIONS[reason] if reason is not None else "本轮暂停原因未核对"


def BuildCompanyRoundFinishMessage(
    result: CompanySyncRoundResult,
    task: ProgressTask,
    *,
    elapsed_seconds: float | None,
    time_limit_seconds: float | None,
    confirmed_steps: int,
    step_limit: int | None,
    ledger: CompanyRequestProgress | None,
    request_current: bool,
) -> ProgressMessage:
    """Render the observed stop reason and the distinct invocation and round limits."""
    state: ProgressState
    if result.paused:
        reason = "收到取消请求" if result.cancelled else ExplainCompanySyncPause(result.pause_reason)
        checkpoint = "已有断点保留" if result.round_id else "本轮断点未核对"
        summary = ProgressField(f"{reason}，{checkpoint}", ProgressLevel.WARNING)
        state = "取消" if result.cancelled else "暂停"
    elif result.partial_evidence:
        summary, state = ProgressField("本轮完成，资料部分待核"), "完成"
    elif not result.needs_retry:
        summary, state = ProgressField("本轮处理完成"), "完成"
    elif result.processing_complete:
        summary, state = ProgressField("本次调度结束，正式资料仍待补证"), "待补证"
    else:
        summary, state = ProgressField("本次调度结束，仍有工作待继续"), "待继续"
    usage: list[ProgressField] = []
    if elapsed_seconds is not None:
        duration = "无单次时限" if time_limit_seconds is None else f"单次时限{time_limit_seconds:g}秒"
        usage.append(ProgressField(f"本次公司作业用时{elapsed_seconds:.2f}秒，{duration}"))
        steps = f"{confirmed_steps}步（不限步数）" if step_limit is None else f"{confirmed_steps}/{step_limit}步"
        usage.append(ProgressField(f"本次确认调度{steps}"))
        occupancy = "已占用" if request_current else "最近确认占用"
        if ledger is None:
            request_usage = "固定轮次请求额度未核对"
        elif ledger.limit is None:
            request_usage = f"固定轮次请求{occupancy}{ledger.used}次（不限次数）"
        else:
            request_usage = f"固定轮次请求额度{occupancy}{ledger.used}/{ledger.limit}次"
        usage.append(ProgressField(request_usage))
    return ProgressMessage((summary, *usage), task=task, state=state, finished=True)


def ProjectCompanyRoundFamilyStatus(family: CompanySyncFamilyResult, result: CompanySyncRoundResult) -> ProgressState:
    """Project a family outcome without promoting progress to business completeness."""
    step = family.result
    if step.failure == "source_attempt_unconfirmed" or family.unknown_attempts:
        return "阻塞"
    if step.failure:
        return "失败"
    if step.business_complete:
        return "完成"
    if result.cancelled and step.can_continue:
        return "取消"
    if "source_budget_exhausted" in step.gaps or (result.budget_exhausted and step.can_continue):
        return "暂停"
    return "待继续" if step.can_continue or (step.pending_count is None and not step.gaps) else "待补证"


def _code_sample(codes: tuple[str, ...]) -> str:
    return "、".join(codes[:10]) + ("等" if len(codes) > 10 else "")


def FormatCompanySyncSummary(result: SyncResult, state: ProgressState) -> str:
    """Summarize an explicit company command without projecting internal JSON."""
    status: str = state
    task = next((item for item in result.tasks if item.task == "company"), None)
    company = task.company if task is not None else None
    export = FormatSyncExport(result)
    if company is None:
        messages = [f"公司同步：{status}"]
        reason = task.reason if task is not None else None
        if export is None:
            reason = result.failure or reason
        if reason is not None:
            messages.append(f"原因：{_summary_failure(reason)}。")
        if export is not None:
            messages.append(export)
        return "\n".join(messages)

    partial = company.partial_evidence
    if state == "完成" and partial:
        status = "本轮完成，资料部分待核"
    if state == "暂停" or company.pause_reason is not None:
        status = f"{status}（{ExplainCompanySyncPause(company.pause_reason)}）"
    heading = f"公司同步：{status}，范围 {len(company.scope.codes):,} 股"
    if state == "暂停" and company.round_id:
        heading += "，断点已保留"
    latest = company.latest
    if latest is None:
        lines = [heading, _source_summary(company), _formal_summary(company)]
    else:
        population = len(company.scope.codes)
        lines = [heading, f"最新字段检查截止 {company.scope.cutoff.isoformat(timespec='seconds')}。",
                 f"取得最新来源报告 {latest.financial_observed_stocks:,}/{population:,} 股，"
                 f"D25正式可读 {latest.financial_published_stocks:,} 股，来源空值 {latest.financial_missing_values:,} 项。"]
        if latest.financial_conflict_stocks:
            lines.append(
                f"同报告期来源版本冲突 {latest.financial_conflict_stocks:,} 股"
                f"（{_code_sample(latest.financial_conflict_codes)}），回执已核对，保留待核。"
            )
        if latest.financial_skipped_rows:
            lines.append(f"跳过异常财务行 {latest.financial_skipped_rows:,} 条，已逐条记录股票、报告期、字段和原因。")
        for label, batch in (("质押", latest.pledge), ("解禁", latest.unlock)):
            if batch is not None:
                lines.append(f"{label}来源已接纳 {batch.accepted_pages}/{batch.expected_pages} 页，"
                             f"{batch.accepted_rows:,} 条，正式字段按各自凭据核验。")
        announcement = "完成" if latest.announcement_complete else "结束，原件待核" if partial else "待续"
        lines.append(f"新增公告检查{announcement}，年度补采断点保留。")
        documents = latest.document_gaps
        if documents is not None:
            lines.append(
                f"公告原件下载失败待补 {documents.download_pending:,} 篇，"
                f"正文提取失败待补 {documents.extraction_pending:,} 篇。"
            )
            if codes := documents.financial_unverified_codes:
                lines.append(f"财报原件或更正资料待核 {len(codes):,} 股（{_code_sample(codes)}）。")
            if unmatched := documents.financial_unmatched_codes:
                lines.append(f"其中定向查询未匹配财报全文 {len(unmatched):,} 股（{_code_sample(unmatched)}）。")
    failures: list[str] = []
    pending: list[str] = []
    evidence: list[str] = []
    for family in company.families:
        step = family.result
        label = _SUMMARY_FAMILIES.get(family.family.value, _LABELS.get(family.family.value, family.family.value))
        if step.failure is not None:
            failures.append(f"{label}：{_summary_failure(step.failure)}")
        if step.retry_after_seconds is not None and not result.cancelled:
            lines.append(f"{label}已保存断点，约 {step.retry_after_seconds:.0f} 秒后可重跑原命令续传。")
        if step.pending_count:
            items = evidence if step.failure is None and family.work_gap is None else pending
            items.append(f"{label} {step.pending_count:,} 项")
        elif step.failure is None and family.work_gap is not None and latest is None:
            pending.append(label)
    if failures:
        lines.append("异常：" + "。".join(failures) + "。")
    elif task is not None and task.status == "pending" and task.reason and not company.paused:
        reason = task.reason.rsplit(":", 1)[-1]
        lines.append("待续原因：" + _summary_failure(reason) + "。")
        if reason == "company_raw_capacity_unavailable":
            lines.append(f"断点见 company/company_sync.sqlite3 的 company_sync_step.gaps，轮次 {company.round_id}。")
    if pending and not result.cancelled:
        lines.append("待处理：" + "、".join(pending) + "。")
    if evidence and not result.cancelled:
        lines.append("仍待补证：" + "、".join(evidence) + "。")
    if partial:
        gaps = tuple(dict.fromkeys(gap for family in company.families for gap in family.result.gaps))
        if latest is not None and latest.document_gaps is not None and latest.document_gaps.financial_unverified_codes:
            gaps = tuple(gap for gap in gaps if gap != "financial_original_unverified")
        if gaps:
            lines.append("待核原因：" + "。".join(_summary_failure(gap) for gap in gaps) + "。")
    lines.append(_request_totals(company))
    if export is not None:
        lines.append(export)
    return "\n".join(lines)


def _source_summary(company: CompanySyncRoundResult) -> str:
    steps = {
        family.family: family.result for family in company.families
        if family.family is not CompanySyncFamily.FIELDS
    }
    if not steps:
        return "来源库：本轮采集状态未核对。"
    sources = (
        f"{_SUMMARY_FAMILIES.get(family.value, _LABELS[family.value])}{_source_status(steps.get(family))}"
        for family in company.scope.families if family is not CompanySyncFamily.FIELDS
    )
    return "来源库：" + "、".join(sources) + "。"


def _source_status(step: CompanySyncStepResult | None) -> str:
    if step is None:
        return "未核对"
    if step.failure in {"source_attempt_unconfirmed", "previous_directory_attempt_unconfirmed"}:
        return "原请求待核"
    if step.failure is not None:
        return "有异常"
    if "source_budget_exhausted" in step.gaps:
        return "请求额度用尽"
    if step.processed_scope_complete:
        if "population_members_became_ineligible" in step.gaps:
            return "部分股票资格已变化"
        if "announcement_required_material_not_fully_verified" in step.gaps:
            return "必要材料待核"
        return "采集处理结束"
    return "待续传" if step.can_continue else "采集待核"


def _formal_summary(company: CompanySyncRoundResult) -> str:
    if not company.publication_hash:
        return "正式库：本轮发布状态未核对。"
    if not company.inputs_settled:
        return "正式库：已有发布摘要，本轮发布仍待核对。"
    if company.business_complete:
        return "正式库：本轮资料已核实。"
    return "正式库：已确认发布，业务资料仍有缺口。"


def _summary_failure(code: str) -> str:
    translated = ExplainCompanyRoundReason(code) or _REASONS.get(code) or _SUMMARY_FAILURES.get(code)
    return translated or f"具体原因见上方诊断（{code}）"


def _request_totals(company: CompanySyncRoundResult) -> str:
    if tuple(family.family for family in company.families) != company.scope.families:
        return "请求账本：本轮总数未核对。"
    used = tuple(family.source_calls for family in company.families)
    unconfirmed = tuple(family.unknown_attempts for family in company.families)
    used_text = "占用数未核对" if None in used else f"已占用 {sum(value for value in used if value is not None):,} 次"
    unknown_text = "未确认数未核对" if None in unconfirmed else f"未确认 {sum(value for value in unconfirmed if value is not None):,} 次"
    replaced = sum(family.replaced_attempts for family in company.families)
    detail = f"，无回执但已独立补采 {replaced:,} 次" if replaced else ""
    return f"请求账本：{used_text}，{unknown_text}{detail}。"


__all__ = [
    "BuildCompanyRoundFinishMessage",
    "ExplainCompanyRoundReason",
    "ExplainCompanySyncPause",
    "FormatCompanySyncSummary",
    "ProjectCompanyRoundFamilyStatus",
]
