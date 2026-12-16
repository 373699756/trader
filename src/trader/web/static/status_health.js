(function () {
  "use strict";

  const STRATEGIES = new Set(["tomorrow", "d25", "long"]);
  const SNAPSHOT_CONTEXT = new Map([
    ["close_fallback", "收盘补算冻结"],
    ["official_close", "采用正式收盘价"],
    ["local_only", "仅本地评分"],
  ]);
  const SNAPSHOT_CHECKS = new Map([
    ["board_data_reliability_below_threshold", "查看板块有效样本和数据可靠度，低于门槛的候选仅供观察。"],
    ["corporate_risk_window_unavailable", "检查近一年公司风险记录是否连续覆盖，缺失期间的风险仍为未知。"],
    ["intraday_data_degraded", "核对分时行情的覆盖数量、来源时间和最近一次采集错误。"],
    ["research_data_degraded", "检查公司资料的财务、公告和风险覆盖。读取成功的证券也可能缺少必要资料。"],
    ["structured_risk_unavailable", "检查质押、解禁等结构化资料的覆盖日期和来源状态。"],
    ["strategy_history_coverage_partial", "对比动态过滤通过数和策略历史合格数，核对历史窗口、交易日和复权基准。"],
  ]);
  const STAGE_LABELS = {
    refresh: "数据刷新",
    freeze: "策略构建",
    review: "模型复核",
    publish: "结果发布",
    seal: "快照冻结",
    settlement: "收盘结算",
    snapshot: "快照质量",
    runtime: "运行状态",
  };
  const TASK_LABELS = new Map([
    ["full_market", "全市场行情"],
    ["candidate_quotes", "候选报价"],
    ["topk_quotes", "入选股报价"],
    ["intraday_tail", "分时行情"],
    ["long_quotes", "长期股报价"],
    ["industry_heat", "行业热度"],
    ["close_quotes", "收盘报价"],
    ["score", "评分"],
    ["freeze", "冻结"],
  ]);
  const ERROR_LABELS = {
    "refresh:source_unavailable": "行情刷新暂时不可用",
    "refresh:refresh_unavailable": "行情刷新暂时不可用",
    "refresh:market_feature_calculation_cancelled": "本轮行情特征计算已取消",
    "refresh:round_collection_timeout": "本轮采集超时，等待下一次整批发布",
    "refresh:static_reference_degraded": "官方证券参考已过期或不可用，请更新参考资料后重启服务",
    "freeze:freeze_unavailable": "策略结果暂时无法构建",
    "review:review_unavailable": "模型复核暂时不可用",
    "review:review_identity_mismatch": "模型复核身份不一致",
    "seal:freeze_unavailable": "正式快照冻结失败",
    "seal:close_fallback_unavailable": "收盘补算冻结失败",
    "seal:freeze_capacity_rejected": "冻结任务队列已满",
    "settlement:settlement_unavailable": "收盘结算暂时不可用",
    "settlement:settlement_capacity_rejected": "结算任务队列已满",
    "settlement:settlement_evidence_conflict": "收盘结算证据冲突，请核对原记录",
    "settlement:d25_settlement:OutcomeScanConflictError": "D25 结算证据冲突，已跳过相关日期",
    "settlement:tomorrow_settlement:OutcomeScanConflictError": "Tomorrow 结算证据冲突，已跳过相关日期",
    "settlement:settlement_unexpected:FreezeRecordUnavailableError": "收盘结算无法读取所需冻结记录",
    "settlement:d25_settlement:FreezeRecordUnavailableError": "D25 结算无法读取所需冻结记录",
    "settlement:tomorrow_settlement:FreezeRecordUnavailableError": "Tomorrow 结算无法读取所需冻结记录",
    runtime_status_unavailable: "运行状态暂时不可用",
  };

  function healthView(statusPayload, snapshotReasons, strategy) {
    const payload = statusPayload && typeof statusPayload === "object" ? statusPayload : {};
    const runtimeIssues = Array.isArray(payload.recent_errors)
      ? payload.recent_errors.map(normalizeRuntimeIssue).filter(Boolean)
      : [];
    const snapshotIssues = [];
    const snapshotContext = new Set();
    for (const raw of Array.isArray(snapshotReasons) ? snapshotReasons : []) {
      const issue = normalizeSnapshotIssue(raw, strategy);
      if (!issue) continue;
      if (SNAPSHOT_CONTEXT.has(issue.code)) snapshotContext.add(issue.code);
      else snapshotIssues.push(issue);
    }
    const degradedIssues = Array.isArray(payload.degraded_reasons)
      ? payload.degraded_reasons.map((code) => normalizeRuntimeIssue(splitStrategyPrefix(cleanString(code), null)))
        .filter(Boolean)
      : [];
    const issues = mergeIssues(runtimeIssues, [...snapshotIssues, ...degradedIssues]).sort(compareIssues);
    const unresolvedIssues = issues.filter((issue) => issue.recoveryStatus === "active");
    const declaredCount = finiteNonNegativeInteger(payload.health && payload.health.issue_count);
    const issueCount = Math.max(unresolvedIssues.length, declaredCount == null ? 0 : declaredCount);
    const declaredLevel = payload.health && payload.health.level;
    const level = declaredLevel === "error" || unresolvedIssues.some((issue) => issue.severity === "error")
      ? "error"
      : declaredLevel === "degraded" || issueCount > 0
        ? "degraded"
        : "normal";
    return {
      level,
      issueCount,
      badge: level === "normal"
        ? issues.length ? "正常 · 最近已恢复" : "正常 · 无最近错误"
        : `${level === "error" ? "错误" : "降级"} · ${issueCount}项`,
      primary: unresolvedIssues.length ? presentIssue(unresolvedIssues[0]) : null,
      issues,
      snapshotContext: [...snapshotContext],
    };
  }

  function normalizeRuntimeIssue(raw) {
    if (!raw || typeof raw !== "object") return null;
    const code = cleanString(raw.code);
    if (!code) return null;
    return {
      code,
      severity: raw.severity === "error" ? "error" : "degraded",
      strategy: cleanString(raw.strategy),
      stage: cleanString(raw.stage) || stageFromCode(code),
      task: cleanString(raw.task),
      occurredAt: cleanString(raw.occurred_at),
      lastOccurredAt: cleanString(raw.last_occurred_at) || cleanString(raw.occurred_at),
      resolvedAt: cleanString(raw.resolved_at),
      count: finitePositiveInteger(raw.count) || 1,
      recoveryStatus: raw.recovery_status === "recovered" ? "recovered" : "active",
    };
  }

  function normalizeSnapshotIssue(rawCode, strategy) {
    const code = cleanString(rawCode);
    if (!code) return null;
    const split = splitStrategyPrefix(code, strategy);
    return {
      code: split.code,
      severity: "degraded",
      strategy: split.strategy,
      stage: "snapshot",
      fromSnapshot: true,
      occurredAt: null,
      lastOccurredAt: null,
      resolvedAt: null,
      count: 1,
      recoveryStatus: "active",
    };
  }

  function mergeIssues(runtimeIssues, reasons) {
    // The scheduler already groups repeats per task. Different tasks can share a code.
    const key = (issue) => `${issue.fromSnapshot ? "snapshot" : "runtime"}:${issue.strategy || "system"}:${issue.code}`;
    const seen = new Set(runtimeIssues.filter((issue) => issue.recoveryStatus === "active").map(key));
    const result = [...runtimeIssues];
    for (const issue of reasons) {
      const identity = key(issue);
      if (seen.has(identity)) continue;
      seen.add(identity);
      result.push(issue);
    }
    return result;
  }

  function compareIssues(left, right) {
    const severity = severityRank(left.severity) - severityRank(right.severity);
    if (severity) return severity;
    const recovery = recoveryRank(left.recoveryStatus) - recoveryRank(right.recoveryStatus);
    if (recovery) return recovery;
    return timestamp(right.lastOccurredAt) - timestamp(left.lastOccurredAt);
  }

  function presentIssue(issue) {
    const strategy = STRATEGIES.has(issue.strategy)
      ? window.TraderSelection?.strategyLabel(issue.strategy) || issue.strategy
      : issue.strategy ? "其他策略" : "系统";
    const stage = STAGE_LABELS[issue.stage] || "运行链路";
    const task = TASK_LABELS.get(issue.task);
    const time = issue.lastOccurredAt ? formatTime(issue.lastOccurredAt) : "时间待确认";
    const recovery = issue.recoveryStatus === "recovered" ? "已恢复" : "处理中";
    const check = issue.fromSnapshot && SNAPSHOT_CHECKS.get(issue.code);
    return {
      ...issue,
      message: issueLabel(issue.code, issue.stage),
      meta: issue.fromSnapshot
        ? `${strategy} · ${check || "该快照记录的质量提示"}`
        : [strategy, stage, task, time, recovery].filter(Boolean).join(" · "),
    };
  }

  function runtimeErrorRows(issues) {
    if (!Array.isArray(issues) || issues.length === 0) {
      return '<div class="error-detail-empty">暂无错误记录</div>';
    }
    return issues.map((issue) => {
      const presented = presentIssue(issue);
      const status = issue.fromSnapshot ? "快照" : issue.recoveryStatus === "recovered" ? "已恢复" : "活动中";
      const statusLevel = issue.recoveryStatus === "recovered" ? "recovered" : issue.severity;
      const count = issue.count > 1 ? ` · 累计 ${issue.count} 次` : "";
      const resolved = issue.resolvedAt ? ` · 恢复于 ${formatDateTime(issue.resolvedAt)}` : "";
      return `<article class="error-detail-item" data-level="${escapeHtml(statusLevel)}">
        <header><div><span class="error-state-tag">${escapeHtml(status)}</span><strong>${escapeHtml(presented.message)}</strong></div>${issue.fromSnapshot ? "" : `<time>${escapeHtml(formatDateTime(issue.lastOccurredAt))}</time>`}</header>
        <p>${escapeHtml(presented.meta)}${escapeHtml(count)}${escapeHtml(resolved)}</p>
        <div class="error-code-row"><code>${escapeHtml(issue.code)}</code><button type="button" data-copy-code="${escapeHtml(issue.code)}">复制代码</button></div>
      </article>`;
    }).join("");
  }

  function issueSummaryTitle(issues) {
    const values = Array.isArray(issues) ? issues : [];
    const unresolvedCount = values.filter((issue) => issue && issue.recoveryStatus !== "recovered").length;
    const recovered = values.length - unresolvedCount;
    if (unresolvedCount && recovered) return `最近错误 · 活动${unresolvedCount}项 / 已恢复${recovered}项`;
    if (unresolvedCount) return `最近错误 · 活动${unresolvedCount}项`;
    if (recovered) return `最近错误 · 已恢复${recovered}项`;
    return "最近错误";
  }

  function issueLabel(code, stage) {
    if (ERROR_LABELS[code]) return ERROR_LABELS[code];
    if (window.TraderRender && typeof window.TraderRender.reasonLabel === "function") {
      const label = window.TraderRender.reasonLabel(code);
      if (label !== "部分数据暂不可用") return label;
    }
    return ({
      refresh: "行情刷新暂时不可用",
      freeze: "策略结果暂时无法构建",
      review: "模型复核暂时不可用",
      publish: "结果发布发生错误",
      seal: "正式快照冻结发生错误",
      settlement: "收盘结算发生错误",
      snapshot: "快照数据质量降级",
    })[stage] || "运行链路暂时降级";
  }

  function splitStrategyPrefix(code, fallbackStrategy) {
    if (!code) return { code: null, strategy: fallbackStrategy };
    const separator = code.indexOf(":");
    if (separator > 0) {
      const prefix = code.slice(0, separator);
      if (STRATEGIES.has(prefix)) return { strategy: prefix, code: code.slice(separator + 1) };
    }
    return { strategy: cleanString(fallbackStrategy), code };
  }

  function stageFromCode(code) {
    const prefix = code.split(":", 1)[0];
    return STAGE_LABELS[prefix] ? prefix : "runtime";
  }

  function formatDateTime(value) {
    const parsed = new Date(value || "");
    return Number.isFinite(parsed.getTime())
      ? parsed.toLocaleString("zh-CN", { hour12: false })
      : "时间待确认";
  }

  function formatTime(value) {
    const parsed = new Date(value || "");
    return Number.isFinite(parsed.getTime())
      ? parsed.toLocaleTimeString("zh-CN", { hour12: false })
      : "时间待确认";
  }

  function cleanString(value) {
    if (typeof value !== "string") return null;
    const cleaned = value.trim();
    return cleaned ? cleaned.slice(0, 128) : null;
  }

  function finitePositiveInteger(value) {
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }

  function finiteNonNegativeInteger(value) {
    if (value == null || value === "" || typeof value === "boolean") return null;
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  function severityRank(value) {
    return value === "error" ? 0 : 1;
  }

  function recoveryRank(value) {
    return value === "active" ? 0 : 1;
  }

  function timestamp(value) {
    const parsed = new Date(value || "").getTime();
    return Number.isFinite(parsed) ? parsed : 0;
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  const STAGE_ALIASES = Object.freeze({
    local_data: ["local_data"],
    static_filter: ["static_filter"],
    dynamic_market: ["dynamic_market", "refresh"],
    dynamic_filter: ["dynamic_filter"],
    market_features: ["market_features"],
    model_filter: ["model_filter"],
    local_score: ["local_score"],
    local_risk: ["local_risk"],
    fixed_selection: ["fixed_selection"],
    risk_review: ["risk_review", "review"],
    action_publish: ["action_publish", "seal", "publish", "settlement"],
  });

  function issueBelongsToStage(issue, key) {
    return (STAGE_ALIASES[key] || [key]).includes(issue && issue.stage);
  }

  function observationSummary(issues, context, companySource) {
    const runtime = issues.filter((issue) => !issue.fromSnapshot);
    const snapshot = issues.filter((issue) => issue.fromSnapshot);
    const sections = [];
    if (runtime.length) sections.push(`<h3>当前运行异常 · ${runtime.length}</h3>${runtimeErrorRows(runtime)}`);
    if (snapshot.length) sections.push(`<h3>所看快照的质量提示 · ${snapshot.length}</h3>${runtimeErrorRows(snapshot)}`);
    if (!issues.length) sections.push(runtimeErrorRows([]));
    if (companySource) {
      const count = (value) => Number.isSafeInteger(value) && value >= 0 ? String(value) : "未知";
      sections.push(`<p>当前公司资料 · 已读取证券数 ${count(companySource.success_count)}，其中带来源问题的证券数 ${count(companySource.error_count)}</p>`);
    }
    if (context.length) {
      const labels = context.map((code) => `<span title="${escapeHtml(code)}">${escapeHtml(SNAPSHOT_CONTEXT.get(code))}</span>`);
      sections.push(`<p>快照生成方式 · ${labels.join(" · ")}</p>`);
    }
    return sections.join("");
  }

  window.TraderStatusHealth = Object.freeze({
    healthView,
    issueBelongsToStage,
    issueSummaryTitle,
    presentIssue,
    runtimeErrorRows,
    observationSummary,
  });
})();
