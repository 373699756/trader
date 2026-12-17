(function () {
  "use strict";

  const STRATEGIES = new Set(["tomorrow", "d25", "long"]);
  const COMPANY_CHECKS = new Set(["corporate_risk_window_unavailable", "research_data_degraded", "structured_risk_unavailable"]);
  const SNAPSHOT_CHECKS = new Map([
    ["board_data_reliability_below_threshold", "有效评分因子权重不足或板块有效样本不足、参数过期时，候选最多进入观察。"],
    ["corporate_risk_window_unavailable", "检查近一年公司风险记录是否连续覆盖，缺失期间的风险仍为未知。"],
    ["intraday_data_degraded", "核对分时行情的覆盖数量、来源时间和最近一次采集错误。"],
    ["research_data_degraded", "检查公司资料的财务、公告和风险覆盖。读取成功的证券也可能缺少必要资料。"],
    ["structured_risk_unavailable", "检查质押、解禁等结构化资料的覆盖日期和来源状态。"],
    ["strategy_history_coverage_partial", "候选发现和定向核验按股票去重。请核对历史窗口、交易日和复权基准。"],
    ["market_data_degraded", "部分报价使用了降级缓存或保留价。核对报价状态和来源时间。"],
  ]);
  const INTRADAY_ERRORS = new Map([
    ["intraday_client_unavailable", "分时来源不可用"],
    ["intraday_request_superseded", "请求已由新一轮替代"],
    ["intraday_batch_deadline", "达到分时采集时限"],
    ["intraday_batch_deferred", "部分请求留待后续采集"],
    ["intraday_source_failed", "分时来源请求失败"],
    ["intraday_empty", "未取得分时数据"],
    ["intraday_series_incomplete", "分时序列不完整"],
    ["intraday_stale", "分时数据已超龄"],
    ["intraday_out_of_order", "分时数据乱序"],
  ]);
  const BOARDS = [["main", "主板"], ["chinext", "创业板"], ["star", "科创板"]];
  const FACTORS = [
    ["tail_return_30m", "尾盘30分钟涨幅"], ["tail_volume_ratio", "尾盘量比"], ["close_location", "收盘位置"],
    ["turnover_shock_score", "换手变化"], ["amount_shock_score", "成交额变化"], ["flow_confirmation_score", "资金确认"],
    ["ma20_60_position", "均线位置"], ["ma20_60_structure", "均线结构"], ["ma_slope", "均线斜率"],
    ["breakout_20d", "20日突破"], ["low_volatility_score", "低波动"], ["low_drawdown_score", "低回撤"],
    ["entry_quality", "入场质量"], ["quality_score", "财务质量"], ["value_score", "估值"],
    ["growth_score", "成长"], ["amount_percentile_20d", "20日成交额分位"],
  ];
  const HISTORY_GAPS = [
    "strategy_history_insufficient", "history_snapshot_unavailable", "history_window_insufficient",
    "history_model_date_mismatch", "history_invalid_prices", "history_price_basis_unavailable",
  ];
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
    const { quality, context } = window.TraderRender.snapshotReasons(snapshotReasons);
    const snapshotIssues = quality.map((code) => normalizeSnapshotIssue(code, strategy)).filter(Boolean);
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
      snapshotContext: context,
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

  function runtimeErrorRows(issues, payload) {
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
        ${issue.fromSnapshot ? snapshotCount(issue.code, payload) : ""}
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

  function count(value) {
    return Number.isSafeInteger(value) && value >= 0 ? String(value) : "未知";
  }

  function sourceTime(value) {
    return value && Number.isFinite(Date.parse(value)) ? window.TraderRender.formatDateTime(value) : "未知";
  }

  function snapshotCount(code, payload) {
    const counts = payload?.quality_counts;
    const overall = payload?.filter_reason_counts?.[code];
    const details = [];
    if (code === "strategy_history_coverage_partial" && counts?.strategy_history_total != null) {
      details.push(`策略历史合格 ${count(counts.strategy_history_eligible)} / 实际核验历史 ${count(counts.strategy_history_total)} 只`);
    } else if (SNAPSHOT_CHECKS.has(code) && counts?.[code] != null) {
      details.push(`定向候选中 ${count(counts[code])} / ${count(counts.candidate_feature_count)} 只`);
    }
    if (overall != null) details.push(`全量评估中 ${count(overall)} 只`);
    return details.length ? `<p class="snapshot-count">${details.join(" · ")}</p>` : "";
  }

  function snapshotBreakdown(counts) {
    if (!counts) return "";
    const lines = [];
    const gaps = (keys) => keys.filter((key) => counts[key] > 0)
      .map((key) => `${window.TraderRender.pipelineReasonLabel(key)} ${count(counts[key])}`).join(" · ");
    const history = gaps(HISTORY_GAPS);
    const model = gaps(["industry_model_unavailable", "production_model_features_missing"]);
    if (history) lines.push(`历史资格 · ${history}`);
    if (model) lines.push(`模型输入 · ${model}`);
    const boardLines = [];
    for (const [board, name] of BOARDS) {
      const below = counts[`${board}_below_threshold`];
      const tail = counts[`${board}_tail_missing`];
      if (below == null && tail == null) continue;
      const limited = counts[`${board}_sample_limited`];
      const missing = FACTORS.map(([key, label]) => [label, counts[`${board}_missing_${key}`]])
        .filter(([, value]) => value > 0).sort((a, b) => b[1] - a[1]).slice(0, 3);
      const factors = missing.map(([label, value]) => `${label} ${count(value)}`).join("、");
      const parts = [name, `可靠度不足 ${count(below)}（样本或时效限制 ${count(limited)}）`];
      if (factors) parts.push(`其中主要缺项为${factors}`);
      if (tail != null) parts.push(`定向候选缺尾盘指标 ${count(tail)} / 已核 ${count(counts[`${board}_tail_assessed`])}`);
      boardLines.push(parts.join(" · "));
    }
    if (!lines.length && !boardLines.length) return "";
    return `<section class="source-summary"><h4>本榜缺项明细（只）</h4>
      ${[...lines, ...boardLines].map((text) => `<p>${escapeHtml(text)}</p>`).join("")}
      ${boardLines.length ? "<p>各板最多列出三项缺失因子。同一只股票可能缺少多个因子。</p>" : ""}</section>`;
  }

  function companySummary(market) {
    const company = market.sources?.company_evidence;
    if (!company) return "";
    const coverage = market.research_component_coverage;
    const error = company.last_error_code ? `<p>最近一次资料问题 · <code>${escapeHtml(company.last_error_code)}</code></p>` : "";
    return `<section class="source-summary"><h4>当前公司资料 · ${sourceTime(market.measured_at)}</h4>
      <p>计划 ${count(company.planned_count)} 只 · 已读取证券数 ${count(company.success_count)}，其中带来源问题的证券数 ${count(company.error_count)}</p>
      <p>资料状态已知（只） · 财务 ${count(coverage?.financial)} · 公告 ${count(coverage?.announcements)} · 质押 ${count(coverage?.pledge)} · 解禁 ${count(coverage?.unlock)}</p>
      <p>年度风险完整覆盖 ${count(market.corporate_risk_evidence_covered_count)} 只 · D25 财报评分观测 ${count(company.financial_scoring_observation_count)} 只</p>${error}</section>`;
  }

  function quoteSummary(market) {
    const rows = ["tencent_market", "sina"].filter((key) => market.sources?.[key]).map((key) => {
      const { data_age_seconds: age, last_error_code: code } = market.sources[key];
      const elapsed = Number.isFinite(age) && age >= 0 ? `${Math.floor(age)} 秒` : "未知";
      const error = code ? ` · 最近一次错误 <code>${escapeHtml(code)}</code>` : "";
      return `<p>${window.TraderRender.sourceLabel(key)} · 来源数据年龄 ${elapsed}${error}</p>`;
    });
    return rows.length ? `<section class="source-summary"><h4>当前报价来源 · ${sourceTime(market.measured_at)}</h4>${rows.join("")}</section>` : "";
  }

  function intradaySummary(round) {
    if (!round) return '<p class="source-summary">暂无已完成的共享分时采集记录</p>';
    const rows = [["all", "全部"], ...BOARDS, ["unknown", "未知"]];
    const boards = rows.filter(([key]) => key !== "unknown" || round.boards?.unknown?.planned > 0);
    const metrics = [
      ["planned", "计划"], ["sent", "已发出"], ["reused", "复用"], ["undispatched", "未派发"],
      ["covered", "序列完整"], ["incomplete", "不完整"], ["no_data", "无数据"],
      ["stale", "超龄"], ["failed", "请求失败"],
    ];
    const failure = round.last_error_code === null ? "无" : INTRADAY_ERRORS.get(round.last_error_code) || "未知";
    const code = INTRADAY_ERRORS.has(round.last_error_code) ? `（${round.last_error_code}）` : "";
    return `<section class="source-summary"><h4>最近完成的共享分时采集 · ${sourceTime(round.completed_at)}</h4>
      <p>核对时点 ${sourceTime(round.checked_at)} · 最新来源 ${sourceTime(round.latest_source_time)}</p>
      <p>最近一次采集错误 · ${failure}${code}</p>
      <table aria-label="共享分时采集分板统计"><thead><tr><th scope="col">单位（只）</th>${boards.map(([, label]) =>
        `<th scope="col">${label}</th>`).join("")}</tr></thead>
      <tbody>${metrics.map(([metric, label]) =>
        `<tr><th scope="row">${label}</th>${boards.map(([key]) => `<td>${count(round.boards?.[key]?.[metric])}</td>`).join("")}</tr>`).join("")}</tbody></table>
      <p>超龄数据可能仍有完整序列。请求失败也可能保留旧数据。两项与覆盖统计可能重叠。</p></section>`;
  }

  function observationSummary(issues, context, evidence = {}) {
    const runtime = issues.filter((issue) => !issue.fromSnapshot);
    const snapshot = issues.filter((issue) => issue.fromSnapshot);
    const { market, readReasons = [], snapshot: payload } = evidence;
    const sections = [];
    if (runtime.length) sections.push(`<h3>当前运行异常 · ${runtime.length}</h3>${runtimeErrorRows(runtime)}`);
    if (readReasons.length) {
      sections.push(`<h3>当前读取状态</h3>${[...new Set(readReasons)].map((code) =>
        `<p>${escapeHtml(window.TraderRender.reasonLabel(code))} · <code>${escapeHtml(code)}</code></p>`).join("")}`);
    }
    if (snapshot.length) {
      const companyChecks = snapshot.filter((issue) => COMPANY_CHECKS.has(issue.code)).length;
      sections.push(`<h3>所看快照的质量提示 · ${snapshot.length}</h3>
        <p>快照时间 ${sourceTime(payload?.observed_at)} · 以下为全榜统计，同一股票可有多项提示。</p>
        ${companyChecks > 1 ? `<p>其中 ${companyChecks} 项检查公司资料，覆盖的股票可能重叠，股数不能相加。</p>` : ""}
        ${payload?.quality_counts?.candidate_feature_count == null ? "<p>该快照未记录定向候选的分项统计，具体影响范围未知。</p>" : ""}
        ${runtimeErrorRows(snapshot, payload)}`);
    }
    sections.push(snapshotBreakdown(payload?.quality_counts));
    if (!issues.length && !readReasons.length) sections.push(runtimeErrorRows([]));
    if (context.length) {
      const labels = context.map((code) => `<span title="${escapeHtml(code)}">${escapeHtml(window.TraderRender.reasonLabel(code))}</span>`);
      sections.push(`<p>快照生成方式 · ${labels.join(" · ")}</p>`);
    }
    if (payload?.strategy === "tomorrow" && (context.includes("close_fallback") || payload.freeze_kind === "close_fallback")) {
      sections.push("<p>收盘补算不使用尾盘分时因子。</p>");
    }
    if (market) {
      sections.push("<h3>当前来源状态</h3><p>按各自的采集和核对时间统计，可能与所看快照不同。</p>",
        companySummary(market), quoteSummary(market));
      if (payload?.strategy === "tomorrow") sections.push(intradaySummary(market.intraday_tail_round));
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
