(function () {
  "use strict";

  const ACTION_LABELS = {
    executable: "可执行",
    observe: "观察",
    unavailable: "不可执行",
  };

  const SOURCE_LABELS = {
    unavailable: "行情暂不可用",
    long_watchlist: "长期观察名单",
    tencent: "腾讯行情",
    tencent_market: "腾讯行情",
    eastmoney: "东方财富",
    sina: "新浪行情",
    tushare: "专业行情",
    akshare: "公开行情",
    company_evidence: "本地公司证据",
  };

  const ACTION_REASON_LABELS = {
    upper_price_limit: "涨停，暂停推荐", locked_risk: "锁榜后风险变化，暂停推荐", locked_quote_missing: "行情待核，暂停推荐",
    long_watch_only: "长期观察池",
    fixed_long_watchlist: "固定长期观察名单",
    risk_veto: "风险事实触发限制",
    stale_quote: "行情已过期，仅供观察",
    future_quote: "行情时间待校验",
    invalid_price: "行情价格待更新",
    invalid_amount: "成交额待更新",
    invalid_quote_time: "行情时间待校验",
    invalid_quote_structure: "行情结构待校验",
    invalid_pct_change: "涨跌幅待更新",
    invalid_cross_source_deviation: "跨源行情待复核",
    missing_liquidity_history: "流动性历史待下载/更新",
    invalid_liquidity_history: "流动性历史待校验",
    insufficient_core_features: "核心数据不足，仅供观察",
    corporate_risk_window_unavailable: "近一年公司风险覆盖不足",
    corporate_risk_history_unavailable: "公司风险历史暂不可核验",
    board_data_reliability_below_threshold: "板块数据可靠度不足",
    observation_window: "当前处于观察时段",
    observation_phase: "当前时段仅供观察",
    filter_observe_only: "数据或风险限制，仅供观察",
    outside_execution_window: "当前不在执行时段",
    score_threshold_met: "评分达到执行门槛",
    near_score_threshold: "接近执行门槛，继续观察",
    engineering_shadow_only: "工程验证阶段，仅供观察",
    below_score_threshold: "本地评分低于观察线",
    board_concentration_limit: "超过板块集中度上限",
    industry_limit: "超过行业集中度上限",
    top_k_limit: "位于正式候选池名额之外",
    observation_limit: "位于观察候选池名额之外",
    pending_merge: "等待评分合并",
  };

  const SETUP_LABELS = {
    shrink_pullback: "缩量回踩",
    volume_breakout: "放量突破",
    trend_unconfirmed: "趋势成立，入场待确认",
    none: "形态未成立",
  };

  const DOWNSIDE_REASON_LABELS = {
    downside_inputs_missing: "下行保护输入不完整",
    downside_inputs_invalid: "下行保护输入数值非法",
    downside_inputs_stale: "下行保护输入已过期",
    intraday_reversal_atr: "日内回撤超过 1 ATR",
    trend_breakdown: "趋势结构破位",
    low_stability_tail: "波动与历史回撤均处尾部",
    risk_off_weak_close: "弱市且尾盘/收盘偏弱",
  };

  const RISK_LABELS = {
    company_regulatory: "公司监管风险",
    near_limit_crowding: "接近涨跌幅限制",
    price_volume_divergence: "价格与量能背离",
    high_volatility: "波动率偏高",
    short_term_overheat: "短期过热",
    intraday_reversal: "日内冲高回落",
    liquidity_contraction: "流动性收缩",
    trend_breakdown: "趋势破位",
    financial_deterioration: "财务恶化",
    pledge_risk: "质押风险",
    reduction_or_unlock: "减持或解禁风险",
    negative_announcement_level: "负面公告风险",
    major_shareholder_reduction: "大股东减持风险",
    financial_fraud_history: "财务造假历史",
    official_investigation_history: "立案调查历史",
    major_illegal_history: "重大违法历史",
    fund_occupation_history: "资金占用历史",
    illegal_guarantee_history: "违规担保历史",
    forced_delisting_risk: "强制退市风险",
    unlock_risk: "限售股解禁风险",
    corporate_risk_window_unavailable: "近一年公司风险覆盖不足",
    corporate_risk_history_unavailable: "公司风险历史暂不可核验",
  };

  const REVIEW_ERROR_LABELS = {
    api_key_missing: "不可用：未配置 API 密钥",
    disabled: "不可用：DeepSeek 已禁用",
    budget_exhausted: "未复核：调用额度已用尽",
    bucket_limit: "未复核：策略额度已用尽",
    stage_limit: "未复核：阶段额度已用尽",
    daily_hard_limit: "未复核：每日额度已用尽",
    deadline_reached: "未复核：已到复核截止时间",
    completed_after_deadline: "迟到：结果未参与评分",
  };

  const GENERATION_LABELS = new Map([
    ["close_fallback", "收盘补算冻结"],
    ["official_close", "采用正式收盘价"],
    ["local_only", "仅本地评分"],
  ]);

  const DEGRADED_REASON_LABELS = {
    current_freeze_unavailable: "当前榜单尚未就绪",
    current_projection_unavailable: "长期名单尚未就绪",
    formal_freeze_unavailable: "所选日期无正式快照",
    history_pending: "正在读取历史榜单",
    history_unavailable: "历史榜单暂不可读",
    history_not_applicable: "当前策略没有冻结历史",
    long_current_unavailable: "长期名单暂不可读",
    long_api_pending: "正在读取长期名单",
    long_api_unavailable: "长期名单读取失败",
    market_data_degraded: "部分行情未满足实时使用条件",
    long_quote_unavailable: "长期行情采集失败",
    long_quotes_stale: "长期报价已过期",
    long_quotes_partial: "长期名单未全部取得新报价",
    "company_snapshot:sqlite_schema_unsupported": "公司资料结构不兼容，请先备份并在独立目录重下验证",
    "company_snapshot:sqlite_required_row_missing": "公司资料缺少必要记录，请重新下载验证",
    "company_snapshot:sqlite_integrity_failed": "公司资料完整性校验失败，请重新下载验证",
    "company_snapshot:missing": "公司正式资料尚未发布",
    company_exclusions_unavailable: "公司排除事实无法读取，资格核验已降级",
    company_not_loaded: "公司资料尚未完成加载",
    company_publication_observation_failed: "公司资料发布状态检查失败",
    history_publication_observation_failed: "历史行情发布状态检查失败",
    history_prices_unavailable: "冻结后日线暂不可用",
    settlement_unavailable: "结算读取失败",
    settlement_pending: "正在读取结算",
    outcome_summary_unavailable: "结算汇总暂不可用",
    outcome_summary_pending: "正在读取结算汇总",
    reference_publication_observation_failed: "证券参考发布状态检查失败",
    reference_inputs_unavailable: "证券参考资料无法加载",
    market_health_unavailable: "行情健康状态暂时无法读取",
    snapshot_not_ready: "荐股快照尚未就绪",
    board_data_reliability_below_threshold: "板块数据可靠度不足",
    board_population_insufficient: "板块有效样本不足",
    deepseek_skipped_no_eligible_candidates: "没有符合模型复核条件的候选",
    deepseek_incomplete: "模型复核结果不完整",
    deepseek_deferred_until_afternoon: "午后开始增强模型复核",
    close_fallback_observe_floor: "收盘补算已放宽观察展示门槛",
    deepseek_pending: "模型复核进行中",
    tomorrow_tail_data_incomplete: "尾盘量价数据不完整",
    d25_structured_research_incomplete: "2至5日结构化研究数据不完整",
    research_data_degraded: "公司研究资料未满足动作判断所需的覆盖条件",
    corporate_risk_window_unavailable: "近一年公司风险覆盖不足",
    corporate_risk_history_unavailable: "公司风险历史暂不可核验",
    strategy_history_coverage_partial: "候选历史数据覆盖不完整",
    structured_risk_unavailable: "结构化风险数据尚未就绪",
    cross_source_deviation: "跨源价格校验存在偏差",
    intraday_data_degraded: "分时行情未满足实时使用条件",
    history_data_degraded: "历史行情数据可靠度不足",
    model_unavailable: "模型服务暂不可用",
    model_scoring_deadline: "该组合的模型评分超时",
    model_scoring_unavailable: "该组合的模型评分暂不可用",
    scoring_input_preparation_failed: "该组合未能准备评分输入",
    scoring_output_unavailable: "该组合未生成评分结果",
    freeze_unavailable: "该组合未能生成荐股快照",
    quote_fallback: "行情已使用备用数据",
  };

  const BOARD_LABELS = {
    main: "主板",
    chinext: "创业板",
    star: "科创板",
  };

  const FUSION_MODE_LABELS = {
    hybrid: "本地评分 · 已完成风险复核",
    local_degraded: "本地评分模式",
    local_only: "仅本地评分",
  };

  const PIPELINE_REASON_LABELS = {
    input_quality_pending: "输入质量待核实", local_risk_veto: "本地风险触发限制",
    local_only: "仅使用本地评分", hybrid: "本地评分与 DeepSeek 风险复核已合并",
    intraday_reversal_atr: "日内回撤超过近期正常波动幅度",
    static_baseline_loaded: "已加载证券基础资料", static_baseline_reused: "沿用已加载的证券基础资料",
    static_identity_pending: "证券基础资料待补充",
    static_reference_unavailable: "官方证券总体尚未取得", static_reference_degraded: "官方证券总体刷新失败或已过期",
    data_pending: "数据待补充", refresh_pending: "行情待刷新", quality_pending: "评分输入待补充",
    quality_invalid: "评分输入无效", history_projection_loading: "正在加载本地历史数据",
    historical_st: "历史记录存在特别处理风险", historical_audited_loss: "历史规则：曾有正式年度亏损",
    historical_st_unverified: "历史 ST 未核实，已放行",
    latest_disclosed_report_loss: "最新一份正式财报亏损",
    historical_delisting_warning: "历史记录存在退市预警", confirmed_financial_fraud: "已确认财务造假",
    confirmed_major_illegal: "已确认重大违法", confirmed_fund_occupation: "已确认资金占用",
    confirmed_illegal_guarantee: "已确认违规担保", confirmed_forced_delisting: "已确认强制退市风险",
    manual_permanent_blacklist: "人工列入长期排除名单", permanent_excluded: "不符合长期资格要求",
    st_or_delisting: "特别处理或退市风险", blacklisted: "命中排除名单",
    permanent_structured_negative_risk: "已确认长期负面风险", dynamic_structured_negative_risk: "已确认当前负面风险",
    unsupported_code: "不属于支持的沪深股票范围", suspended: "停牌",
    insufficient_liquidity: "成交活跃度不足", one_price_limit: "一字涨跌停",
    upper_price_limit: "涨停，暂停推荐",
    new_listing_session: "新股上市交易日不足", relisted_first_session: "重新上市首个交易日",
    delisting_period_first_session: "退市整理期首个交易日", major_regulatory_risk: "重大监管风险",
    main_board_too_hot: "主板涨幅超过限制", chinext_board_too_hot: "创业板涨幅超过限制",
    star_board_too_hot: "科创板涨幅超过限制", board_classification_conflict: "板块分类存在冲突",
    board_identity_degraded: "板块分类资料不完整", missing_listing_date: "上市日期缺失",
    missing_listing_age_sessions: "上市交易日数缺失", invalid_pct_change_value: "涨跌幅数据无效",
    board_limit: "超过板块候选名额", board_candidate_limit: "超过板块候选名额",
    deepseek_eligible: "席内可复核", deepseek_submitted: "提交复核", deepseek_completed: "复核完成", deepseek_cache_reused: "复用已有证据", deepseek_veto: "证据否决", deepseek_source_failed: "复核来源失败",
    strategy_history_insufficient: "策略所需历史交易日不足", production_model_features_missing: "模型输入字段缺失",
    industry_model_unavailable: "行业模型不可用",
    history_snapshot_unavailable: "已发布历史尚不可用", history_window_insufficient: "对齐后的历史窗口不足",
    history_model_date_mismatch: "模型历史截止日期不匹配", history_invalid_prices: "历史价格或成交额不可用",
    history_price_basis_unavailable: "价格基准待核验，暂缓评分",
    candidate_quotes_pending: "候选行情待补充", security_master_coverage_incomplete: "证券基础资料覆盖不完整",
    downside_guard: "下行保护触发，仅供观察",
    not_scored: "尚未完成评分", deepseek_applied: "DeepSeek 复核已应用",
    deepseek_abstain: "DeepSeek 未给出可用结论，保留本地推荐", deepseek_failed: "DeepSeek 复核失败，保留本地推荐",
    deepseek_rejected: "DeepSeek 复核未通过校验", deepseek_late: "DeepSeek 复核迟到，未影响推荐",
    deepseek_review_unavailable: "DeepSeek 复核暂不可用", deepseek_manifest_mismatch: "复核证据与当前输入不一致",
    deepseek_manifest_validation_failed: "复核证据校验失败", deepseek_review_time_invalid: "复核时间无效",
    completed: "操作已完成", accepted: "已接纳当前结果", enqueued: "已加入待处理队列",
    observer_capacity_rejected: "研究观察队列已满", formal_found: "已找到当日正式记录",
    formal_missing: "尚无当日正式记录", checkpoint_found: "已找到恢复检查点",
    checkpoint_missing: "尚无恢复检查点", checkpoint_ineligible: "检查点不符合恢复条件",
    already_frozen: "已有冻结结果，沿用原记录", already_sealed: "已经封存，沿用原结果",
    sealed: "结果已封存", frozen: "冻结结果已发布", scheduled_freeze_pending: "等待规定冻结时点",
    index_restore_conflict: "恢复结果与当前版本冲突", index_commit_conflict: "冻结结果与当前版本冲突",
    cas_mismatch: "结果版本已变化，本次未接纳", stale_trade_date: "交易日期已过期",
    stale_sequence: "结果已被更新版本替代", sequence_conflict: "同一批次结果版本冲突",
    hybrid_parent_mismatch: "融合结果对应的本地评分版本不一致", quote_anchor_missing: "原始报价缺失",
    parent_mismatch: "当前结果与原评分版本不一致", trade_date_mismatch: "交易日期不一致",
    stale_overlay: "报价更新已过期", quote_scope_mismatch: "报价股票范围不一致",
    overlay_cas_mismatch: "报价所对应的评分版本已变化", overlay_conflict: "报价更新版本冲突",
    quote_identity_mismatch: "报价版本不一致",
    io_oserror: "文件或数据库读写失败", io_timeouterror: "读写操作超时",
    io_runtimeerror: "发布或恢复操作失败", io_valueerror: "操作数据校验失败",
  };

  const PIPELINE_FACET_LABELS = {
    filter_pass: "通过过滤", filter_observe: "仅供观察", filter_reject: "被过滤",
    board_main: "主板候选", board_chinext: "创业板候选", board_star: "科创板候选",
    candidate_features: "候选行情与特征", security_master: "证券基础资料", history: "历史行情",
    review_completed: "已完成复核", local_only: "仅本地评分", hybrid: "已完成风险复核",
    executable_threshold_met: "达到执行线", observation_threshold_met: "达到观察线",
    action_executable: "可执行", action_observe: "仅观察", action_unavailable: "不可入选",
    selected_executable: "正式入选", selected_observe: "观察入选",
  };

  function pipelineReasonLabel(value) {
    const reason = String(value || "").trim();
    for (const labels of [PIPELINE_REASON_LABELS, ACTION_REASON_LABELS, DEGRADED_REASON_LABELS,
      RISK_LABELS, DOWNSIDE_REASON_LABELS, REVIEW_ERROR_LABELS]) {
      if (Object.hasOwn(labels, reason)) return labels[reason];
    }
    if (reason.startsWith("downside_guard:")) return "下行保护触发，仅供观察";
    if (reason.startsWith("io_")) return "读写或发布操作失败";
    if (/[\u3400-\u9fff]/u.test(reason)) return reason;
    return "原因说明暂未提供";
  }

  function pipelineFacetLabel(value) {
    if (value === "model_input_eligible") return "模型输入就绪";
    return PIPELINE_FACET_LABELS[value] || "其他处理结果";
  }

  function escapeHtml(value) {
    return String(value == null ? "" : value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function number(value, digits) {
    if (!hasValue(value)) return "-";
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return "-";
    return parsed.toLocaleString("zh-CN", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
  }

  function compact(value) {
    if (!hasValue(value)) return "-";
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return "-";
    const absolute = Math.abs(parsed);
    if (absolute >= 100000000) return `${number(parsed / 100000000, 2)}亿`;
    if (absolute >= 10000) return `${number(parsed / 10000, 1)}万`;
    return number(parsed, 0);
  }

  function pct(value) {
    if (!hasValue(value)) return { text: "-", className: "" };
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) return { text: "-", className: "" };
    return {
      text: `${parsed > 0 ? "+" : ""}${number(parsed, 2)}%`,
      className: parsed > 0 ? "positive" : parsed < 0 ? "negative" : "",
    };
  }

  function tomorrowProbabilityTiming(snapshot, item) {
    const versions = snapshot.input_versions || {};
    if (String(versions.tomorrow_close_evidence || "").startsWith("official-close:")
        || (snapshot.run_mode === "preview" && snapshot.market_as_of && snapshot.market_trade_date)) return "close";
    const sourceTime = item && item.anchor_source_time || snapshot.observed_at;
    const tradeDate = snapshot.trade_date;
    if (!tradeDate || typeof sourceTime !== "string" || !/(Z|[+-]\d\d:\d\d)$/i.test(sourceTime)) return "unknown";
    const quoteTime = Date.parse(sourceTime);
    const open = Date.parse(`${tradeDate}T09:15:00+08:00`);
    const close = Date.parse(`${tradeDate}T15:00:00+08:00`);
    return quoteTime >= open && quoteTime < close ? "intraday" : "unknown";
  }

  function scorePresentation(snapshot, item) {
    const versions = snapshot && snapshot.input_versions || {};
    const learnedRank = Boolean(snapshot && snapshot.strategy !== "long"
      && ["learned_rank_percentile_0_100", "model_prediction_percentile_0_100"].includes(versions.score_scale));
    const tomorrowProbability = Boolean(snapshot && snapshot.strategy === "tomorrow"
      && versions.score_scale === "tomorrow_close_gain_probability_0_100");
    const localScore = versions.score_scale === "weighted_evidence_quality_0_100";
    const localTomorrow = Boolean(localScore && snapshot.strategy === "tomorrow" && snapshot.prediction_target);
    const d25Probability = Boolean(snapshot && snapshot.strategy === "d25" && snapshot.prediction_target);
    const timing = tomorrowProbability || localTomorrow ? tomorrowProbabilityTiming(snapshot, item) : null;
    const probabilityLabel = timing
      ? ({ intraday: "盘中达标预估", close: "收盘达标概率", unknown: "达标预估（时点待核）" })[timing] : null;
    return {
      learnedRank,
      tomorrowProbability,
      modelOrder: learnedRank || tomorrowProbability,
      localScore,
      timing,
      probabilityLabel,
      d25Probability,
      shadow: Boolean(snapshot && snapshot.strategy !== "long" && versions.execution_mode === "shadow"),
      preview: Boolean(snapshot && snapshot.run_mode === "preview"),
      finalLabel: tomorrowProbability ? probabilityLabel
        : learnedRank ? "模型排序分" : "最终评分",
    };
  }

  function currentTable(snapshot) {
    const presentation = scorePresentation(snapshot);
    const scoreLabel = presentation.tomorrowProbability
      ? `模型排序分 / ${presentation.finalLabel}`
      : presentation.probabilityLabel ? `${presentation.finalLabel} / ${presentation.probabilityLabel}`
      : presentation.d25Probability ? `${presentation.finalLabel} / 达标概率`
      : presentation.learnedRank ? "本地评分 / 模型排名" : "最终评分 / 加减分";
    return {
      columns: [
        '<col style="width:48px">',
        '<col style="width:54px">',
        '<col style="width:120px">',
        '<col style="width:136px">',
        '<col style="width:70px">',
        '<col style="width:74px">',
        '<col style="width:66px">',
        '<col style="width:80px">',
        '<col style="width:96px">',
        '<col style="width:320px">',
        '<col style="width:174px">',
      ].join(""),
      head: `<tr><th>排名</th><th>状态</th><th>股票</th><th>板块行业</th><th>最新价</th><th>今日涨跌</th><th>换手率</th><th>成交额</th><th>总市值</th><th>${escapeHtml(scoreLabel)}</th><th class="reason-heading">原因 / 风险复核</th></tr>`,
    };
  }

  function longTable(review) {
    if (review) {
      return {
        columns: [17, 23, 8, 9, 9, 11, 9, 14].map(width => `<col style="width:${width}%">`).join(""),
        head: "<tr><th>股票</th><th>财务复核 / 跟踪标签</th><th>最新价</th><th>今日涨跌</th><th>自加选后</th><th>成交 / 换手</th><th>总市值</th><th>行情来源 / 时间</th></tr>",
      };
    }
    return {
      columns: [
        '<col style="width:56px">',
        '<col style="width:220px">',
        '<col style="width:110px">',
        '<col style="width:110px">',
        '<col style="width:110px">',
        '<col style="width:170px">',
        '<col style="width:130px">',
        '<col style="width:168px">',
      ].join(""),
      head: "<tr><th>类别</th><th>股票</th><th>最新价</th><th>今日涨跌</th><th>自加选后</th><th>成交 / 换手</th><th>总市值</th><th>行情来源 / 时间</th></tr>",
    };
  }

  function historyTable(strategy) {
    const fields = [
      ["排名", 50], ["动作", 64], ["股票", 152], ["冻结价", 82], ["冻结日涨跌", 88],
      ...(strategy === "d25"
        ? [["T+2", 74], ["T+3", 74], ["T+4", 74], ["T+5", 74], ["四日平均", 82]]
        : [["次日涨幅", 98]]),
      ["结算结果", 116], ["最新价", 110], ["今日涨跌", 84], ["冻结至今", 92],
    ];
    return {
      count: fields.length,
      columns: fields.map(([, width]) => '<col style="width:' + width + 'px">').join(""),
      head: "<tr>" + fields.map(([title]) => "<th>" + title + "</th>").join("") + "</tr>",
    };
  }

  function rows(items, historical, snapshot) {
    if (!Array.isArray(items) || items.length === 0) return "";
    return items.map((item) => row(item, historical, snapshot)).join("");
  }

  function longRows(items, review) {
    if (!Array.isArray(items) || items.length === 0) return "";
    return items.map(item => longRow(item, review)).join("");
  }

  function row(item, historical, snapshot) {
    return historical ? historyRow(item, snapshot) : currentRow(item, snapshot);
  }

  function stock(item, includeContext = true) {
    const industry = String(item.industry || "").trim()
      || (item.classified_industry ? `中上协行业 ${item.classified_industry}` : "");
    const context = [BOARD_LABELS[item.board], industry].filter(Boolean).join(" · ");
    const name = escapeHtml(item.name || "-");
    return `<span class="stock-name" title="${name}">${name}</span><span class="stock-code">${escapeHtml([item.code || "-", includeContext ? context : ""].filter(Boolean).join(" · "))}</span>`;
  }

  function boardIndustry(item) {
    const industry = String(item.industry || "").trim()
      || (item.classified_industry ? `中上协行业 ${item.classified_industry}` : "");
    return `<span class="stock-name">${escapeHtml(BOARD_LABELS[item.board] || "-")}</span><span class="stock-code" title="${escapeHtml(industry)}">${escapeHtml(industry || "-")}</span>`;
  }

  function tierTag(item) {
    const tier = ["recommend", "watch", "avoid"].includes(item.tier) ? item.tier : "avoid";
    const label = ({ recommend: "推荐", watch: "关注", avoid: "回避" })[tier];
    return `<span class="tier-tag" data-tier="${tier}">${label}</span>`;
  }

  function scoreAdjustment(value, sign) {
    const formatted = number(value, 2);
    return formatted === "-" ? formatted : `${sign}${formatted}`;
  }

  function scoreLedger(scores, presentation) {
    const rankTitle = presentation.tomorrowProbability ? ' title="模型排序分为达标预估值换算成0–100分"'
      : presentation.learnedRank ? ' title="模型分是同轮排名百分位"' : "";
    const finalScore = number(scores.final_score, 2);
    const local = number(scores.local_score, 2);
    const sameLocal = presentation.localScore && finalScore !== "-" && scores.final_score === scores.local_score;
    const points = sameLocal ? `<b>最终/本地 ${local}</b>`
      : `<b${rankTitle}>${presentation.modelOrder ? "模型" : "最终"} ${finalScore}</b> <b>本地 ${local}</b>`;
    const ledger = scores.ledger;
    if (!ledger) return `<span class="score-ledger">${points} · 加减分暂无</span>`;
    const base = number(ledger.weighted_base_score, 2);
    const bonus = scoreAdjustment(ledger.applied_bonus, "+");
    const penalty = scoreAdjustment(ledger.applied_risk_penalty, "−");
    const detail = `本地评分 ${local} · 基础分 ${base} · 加分 ${bonus} · 扣分 ${penalty}`;
    return `<span class="score-ledger" title="${escapeHtml(detail)}">${points}（基础 ${base} ${bonus} <em>${penalty}</em>）</span>`;
  }

  const probabilityPaths = {
    downside: "M8 2v12m-5-5 5 5 5-5",
    neutral: "M1.5 10 14 6.5m-5-3 5 3-2.8 5",
    target: "M3 7l5-5 5 5M3 13l5-5 5 5",
  };

  function probabilityIcon(outcome, percent, label, range) {
    const value = valuePercent(percent) || "-";
    const description = escapeHtml(`${label} ${value}${range ? `（${range}）` : ""}`);
    return `<span class="probability" data-outcome="${outcome}" role="img" title="${description}" aria-label="${description}">${value}<svg aria-hidden="true" viewBox="0 0 16 16" width="16" height="16"><path d="${probabilityPaths[outcome]}"/></svg></span>`;
  }

  function scoreProbabilities(scores, snapshot, presentation) {
    const threshold = predictionThreshold(snapshot);
    const distribution = [];
    if (presentation.probabilityLabel || presentation.d25Probability || hasValue(scores.target_probability)) {
      const target = presentation.tomorrowProbability ? scores.final_score
        : hasValue(scores.target_probability) ? scores.target_probability * 100 : null;
      distribution.push(probabilityIcon("target", target, presentation.probabilityLabel || "达标概率",
        threshold === null ? "" : `≥${threshold}%`));
    }
    if (hasValue(scores.downside_probability) && hasValue(scores.neutral_probability)) {
      distribution.push(
        probabilityIcon("neutral", scores.neutral_probability * 100, "平盘或小涨",
          threshold === null ? "" : `≥0% 且＜${threshold}%`),
        probabilityIcon("downside", scores.downside_probability * 100, "下跌", "＜0%"),
      );
    }
    return `<span class="score-probabilities">${distribution.join(" ") || "概率暂无"}</span>`;
  }

  function scoreStack(scores, snapshot, item) {
    const presentation = scorePresentation(snapshot, item);
    return `<div class="score-stack">${scoreLedger(scores, presentation)}${scoreProbabilities(scores, snapshot, presentation)}</div>`;
  }

  function marketCells(item, priceLabel = "", origin = "", originTime = "") {
    const change = pct(item.pct_change);
    const source = origin
      ? `<small class="price-origin">${escapeHtml(origin)}<time>${escapeHtml(originTime)}</time></small>` : "";
    return `<td>${stock(item, false)}</td>
      <td class="board-industry-cell">${boardIndustry(item)}</td>
      <td data-field="price"${priceLabel ? ` title="${escapeHtml(priceLabel)}"` : ""}>${number(item.price, 2)}${source}</td>
      <td class="${change.className}">${change.text}</td>
      <td>${valuePercent(item.turnover_rate) || "-"}</td>
      <td>${compact(item.amount)}</td>
      <td>${compact(item.market_cap)}</td>`;
  }

  function currentRow(item, snapshot) {
    const scores = item.scores || {};
    const action = String(item.action || "unavailable");
    const rowClass = action === "unavailable" ? "is-unavailable" : "";
    const review = reviewStatus(item);
    const reason = escapeHtml(actionReason(item.action_reason));
    return `<tr class="${rowClass}" tabindex="0" data-code="${escapeHtml(item.code)}">
      <td>${number(item.rank, 0)}</td>
      <td>${tierTag(item)}</td>
      ${marketCells(item)}
      <td>${scoreStack(scores, snapshot, item)}</td>
      <td class="reason-cell"><div class="reason-stack"><span class="reason-tag" title="${reason}">${reason}</span><span class="review-status" aria-label="风险复核">风险复核：${review}</span></div></td>
    </tr>`;
  }

  function longReviewBadge(review) {
    return `<b class="long-review-badge" data-status="${review.status}">${review.label}</b>`;
  }

  function longReviewCell(item) {
    const review = window.TraderLongGroups.reviewFor(item);
    const summary = review.tags.length
      ? review.tags.map(tag => `<strong>${escapeHtml(tag)}</strong>`).join(" ")
      : escapeHtml(review.reasons[0] || "暂无跟踪标签");
    const tooltip = [...review.tags, ...review.reasons].join(" · ");
    return `<td class="long-review-cell" title="${escapeHtml(tooltip)}">
      ${longReviewBadge(review)}
      <span>${summary}</span>
    </td>`;
  }

  function longReviewDetail(item, snapshot) {
    const group = snapshot.long_groups?.find(candidate =>
      candidate.category === "low_price_potential" && candidate.codes?.includes(item.code));
    if (!group) return "";
    const review = window.TraderLongGroups.reviewFor(item);
    const reasons = review.reasons.map(reason => `<li>${escapeHtml(reason)}</li>`).join("");
    const result = `<div class="long-review-detail">${longReviewBadge(review)}
      <span>${escapeHtml(review.tags.join(" · ") || "暂无跟踪标签")}</span></div>`;
    const evidence = review.evidence;
    const metrics = evidence ? detailGrid([
      ["复核日期", evidence.reviewed_on || "待核"],
      ["财报期末", evidence.report_date || "待核"],
      ["收盘日期", evidence.close_date || "待核"],
      ["未复权收盘价（元）", valueNumber(evidence.close_price, 2) || "待核"],
      ["市盈率 PE（倍）", valueNumber(evidence.pe, 2) || "—"],
      ["市净率 PB（倍）", valueNumber(evidence.pb, 2) || "—"],
      ["可比行业", evidence.peer_industry],
      ["可比样本数", evidence.peer_count > 0 ? evidence.peer_count : null],
      ["同业 PE 中位数（倍）", valueNumber(evidence.peer_pe, 2)],
      ["同业 PB 中位数（倍）", valueNumber(evidence.peer_pb, 2)],
      ["补充原件核验日", evidence.filing_verified_on],
    ]) : "";
    const valuationNote = evidence?.pe != null ? "PE 按已报告月份简单年化。" : "";
    const peerNote = review.status === "pass" && !evidence.peer_count ? "暂无可比同业样本。" : "";
    return section("低价潜力股 · 财务复核", result + metrics
      + (reasons ? `<ul class="detail-list">${reasons}</ul>` : "")
      + note(valuationNote + peerNote + "复核仅用于筛选，不改变选入日期与原价。", "muted"));
  }

  function longRow(item, review) {
    const change = pct(item.pct_change);
    const selectionChange = pct(item.selection_to_now_pct);
    const rowClass = item.long_section_divider ? "has-long-section-divider" : "";
    return `<tr class="${rowClass}" tabindex="0" data-code="${escapeHtml(item.code)}">
      ${review ? `<td>${stock(item)}</td>${longReviewCell(item)}` : `<td>${number(item.rank, 0)}</td><td>${stock(item)}</td>`}
      <td data-field="price">${number(item.price, 2)}${item.quote_status === "retained" ? '<span class="stock-code">保留行情</span>' : ""}</td>
      <td class="${change.className}">${change.text}</td>
      <td class="${selectionChange.className}">${selectionChange.text}</td>
      <td>${compact(item.amount)}<span class="stock-code">换手 ${number(item.turnover_rate, 2)}%</span></td>
      <td>${compact(item.market_cap)}</td>
      <td>${hasValue(item.source_time) ? formatDateTime(item.source_time) : "-"}<span class="stock-code">${escapeHtml(sourceLabel(item.source))}</span></td>
    </tr>`;
  }

  function sourceLabel(value) {
    if (!hasValue(value)) return "来源未知";
    const raw = String(value).trim();
    if (SOURCE_LABELS[raw]) return SOURCE_LABELS[raw];
    const parts = raw.split("+").map((part) => part.trim()).filter(Boolean);
    if (parts.length > 1 && parts.every((part) => SOURCE_LABELS[part])) {
      return parts.map((part) => SOURCE_LABELS[part]).join(" · ");
    }
    return /[A-Za-z_]/.test(raw) ? "行情来源待确认" : raw;
  }

  function tableDefinition(snapshot, longReview) {
    if (snapshot && snapshot.historical === true) return historyTable(snapshot.strategy);
    if (snapshot && snapshot.strategy === "long") return longTable(longReview);
    return currentTable(snapshot);
  }

  function tableRows(items, snapshot, longReview) {
    if (snapshot && snapshot.historical === true) return rows(items, true, snapshot);
    if (snapshot && snapshot.strategy === "long") return longRows(items, longReview);
    return rows(items, false, snapshot);
  }

  function tableColumnCount(snapshot) {
    if (snapshot && snapshot.historical === true) return historyTable(snapshot.strategy).count;
    if (snapshot && snapshot.strategy === "long") return 8;
    return 11;
  }

  function predictionThreshold(snapshot) {
    const bps = snapshot?.prediction_target?.threshold_bps;
    return Number.isFinite(bps) ? bps / 100 : null;
  }

  function historyGain(value, threshold, missed = false) {
    const change = pct(value);
    if (!Number.isFinite(value)) return change;
    if (value !== 0 && Math.abs(value) < 0.005) {
      change.text = `${value > 0 ? "+" : ""}${Number(value.toPrecision(2))}%`;
    } else if (threshold > 0 && value > threshold - 0.01 && value <= threshold && change.text === pct(threshold).text) {
      // Only the official verdict resolves a miss indistinguishable at display precision.
      const precise = number(value, 4);
      if (precise !== number(threshold, 4)) change.text = `+${precise}%`;
      else if (missed) change.text = `低于${number(threshold, 2)}%`;
      else if (value < threshold) change.text = `≈${change.text}`;
    }
    return change;
  }

  function historyGainText(value, threshold, missed = false) {
    return hasValue(value) ? historyGain(value, threshold, missed).text : null;
  }

  function historyPeriods(item, snapshot) {
    const d25 = snapshot.strategy === "d25";
    const threshold = predictionThreshold(snapshot);
    const settled = ["hit", "miss"].includes(item.tomorrow_outcome || item.d25_outcome);
    const path = item.performance;
    return (d25 ? [2, 3, 4, 5] : [1]).map((day, index) => {
      const point = path?.closes[day];
      const date = point?.date || snapshot.prediction_dates?.[index];
      const prefix = date ? date + " · " : "";
      if (settled) {
        const gain = d25 ? item.d25_returns_pct?.[index] : item.actual_return_pct;
        const change = historyGain(gain, threshold, !d25 && item.tomorrow_outcome === "miss");
        return { ...change, source: d25 ? "结算" : "", title: "正式结算" };
      }
      if (snapshot.read_reasons?.includes("history_prices_unavailable") || path?.status === "unavailable") {
        return { text: "暂不可用", title: prefix + "日线读取失败" };
      }
      if (!path || path.status === "loading") return { text: "加载中", title: prefix + "正在读取日线" };
      if (!path.closes.length) return { text: "待核", title: prefix + "交易日历待核" };
      if (!point) return { text: "未到期", due: date, title: prefix + "等待对应交易日收盘" };
      if (path.status === "anchor_mismatch") return { text: "待核", title: prefix + "冻结价与历史收盘价不符" };
      if (path.status === "missing") return { text: "待核", title: prefix + "缺少冻结日行情" };
      if (Number.isFinite(point.gain_pct)) {
        return { ...historyGain(point.gain_pct, threshold), source: "日线观察", title: prefix + "日线观察，尚未结算" };
      }
      const quote = path.quote_close;
      if (path.status === "incomplete" && day === path.closes.length - 1
        && point.date && quote?.date === point.date && Number.isFinite(quote.gain_pct)) {
        return { ...historyGain(quote.gain_pct, threshold), source: "收盘参考", quote,
          title: prefix + "收盘参考，按已核实的收盘报价计算，未计入正式结算" };
      }
      return { text: "缺日线", missing: true, title: prefix + "缺少可比收盘行情" };
    });
  }

  function settlement(item, snapshot, periods) {
    const label = item.tomorrow_outcome || item.d25_outcome;
    if (label === "hit") return ["命中", "hit"];
    if (label === "miss") return ["未命中", "miss"];
    if (snapshot.read_reasons?.includes("settlement_unavailable")) return ["结算读取失败", "missing"];
    if (snapshot.read_reasons?.includes("settlement_pending")) return ["正在读取结算", "pending"];
    if (!snapshot.prediction_target) return ["历史未结算", "legacy"];
    const path = item.performance;
    if (snapshot.read_reasons?.includes("history_prices_unavailable")) return ["日线暂不可用", "missing"];
    if (!path || path.status === "loading") return ["待结算", "pending"];
    if (path.status === "anchor_mismatch") return ["冻结价待核", "missing"];
    if (path.status === "unavailable") return ["日线暂不可用", "missing"];
    if (!path.closes.length) return ["日历待核", "missing"];
    if (path.status === "missing") return ["缺冻结日行情", "missing"];
    if (periods.some(period => period.missing)) return ["行情数据不足", "missing"];
    if (path.closes.length <= (snapshot.strategy === "d25" ? 5 : 1)) return ["等待交易日", "pending"];
    if (periods.some(period => period.quote)) return ["待补日线", "pending"];
    return ["待结算", "pending"];
  }

  function gainCell(value, title = "", threshold = null, missed = false) {
    const change = historyGain(value, threshold, missed);
    return `<td class="${change.className}" title="${escapeHtml(title)}">${change.text}</td>`;
  }

  function historyRow(item, snapshot) {
    const periods = historyPeriods(item, snapshot);
    const [status, state] = settlement(item, snapshot, periods);
    const retained = item.performance?.retained_through;
    const warning = retained ? `<span class="stock-code" title="日线更新失败，保留至 ${escapeHtml(retained)}">保留日线</span>` : "";
    const complete = state === "hit" || state === "miss";
    const d25 = snapshot.strategy === "d25";
    const cells = periods.map(period => {
      const caption = period.quote ? "收盘参考" : period.due?.slice(5);
      const hint = caption ? `<span class="stock-code">${escapeHtml(caption)}</span>` : "";
      return `<td class="${period.className || ""}" title="${escapeHtml(period.title)}">${period.text}${hint}</td>`;
    }).join("");
    const time = item.source_time ? formatDateTime(item.source_time) : "";
    const day = item.source_time?.slice(0, 10);
    const origin = item.quote_status === "retained" ? "保留行情" :
      day && day !== window.TraderSelection.shanghaiDate() ? "最近交易日" : "";
    const note = time ? (origin || formatTime(item.source_time)) : "行情加载中";
    const stamp = origin && day ? day.slice(5) + " " + formatTime(item.source_time).slice(0, 5) : "";
    return `<tr tabindex="0" data-code="${escapeHtml(item.code)}">
      <td>${number(item.rank, 0)}</td>
      <td>${tierTag(item)}</td>
      <td>${stock(item, false)}</td>
      <td>${number(item.anchor_price, 2)}</td>
      ${gainCell(item.anchor_daily_return_pct)}
      ${cells}${d25 ? gainCell(complete ? item.actual_return_pct : null,
        "T+2 至 T+5 相对冻结日的平均涨幅，仅显示正式结算", predictionThreshold(snapshot), state === "miss") : ""}
      <td class="seat-result" data-result="${state}">${status}${warning}</td>
      <td title="${escapeHtml(origin + time)}">${number(item.price, 2)}<span class="stock-code">${escapeHtml(note)}</span>${stamp ? '<span class="stock-code">' + escapeHtml(stamp) + '</span>' : ""}</td>
      ${gainCell(item.pct_change, time)}
      ${gainCell(item.anchor_to_now_pct, "最新报价相对冻结价的涨跌幅，未复权")}
    </tr>`;
  }

  function closeChart(points, threshold) {
    const gains = points.map(point => point.gain_pct).filter(Number.isFinite);
    if (gains.length < 2) return "";
    const low = Math.min(0, ...gains);
    const high = Math.max(threshold ?? 0, ...gains);
    const x = index => 44 + index * 272 / (points.length - 1);
    const y = gain => 22 + 104 * (high - gain) / (high - low || 1);
    const guide = (gain, color, label) => `<line x1="44" y1="${y(gain)}" x2="318" y2="${y(gain)}" stroke="${color}" stroke-dasharray="4 3"/>
      <text x="40" y="${y(gain) + 4}" text-anchor="end" fill="${color}">${label}</text>`;
    const line = points.map((point, index) => {
      if (!Number.isFinite(point.gain_pct)) return "";
      const command = Number.isFinite(points[index - 1]?.gain_pct) ? "L" : "M";
      return command + x(index) + " " + y(point.gain_pct);
    }).join(" ");
    const dots = points.map((point, i) => Number.isFinite(point.gain_pct)
      ? `<circle cx="${x(i)}" cy="${y(point.gain_pct)}" r="${points.length > 40 ? 1 : 2.6}" fill="#71c2fa"><title>${escapeHtml(point.date)} · ${historyGain(point.gain_pct, threshold).text}</title></circle>` : "").join("");
    return `<svg class="close-chart" viewBox="0 0 334 156" role="img" aria-label="冻结后可比收盘涨跌幅">
      ${guide(0, "#a7b2c1", "冻结")}
      ${threshold == null ? "" : guide(threshold, "#edbd73", threshold + "%")}
      <path d="${line}" fill="none" stroke="#71c2fa" stroke-width="1.8"/>${dots}
      <text x="44" y="148">${escapeHtml(points[0].date)}</text>
      <text x="318" y="148" text-anchor="end">${escapeHtml(points[points.length - 1].date)}</text>
    </svg>`;
  }

  function historyDetails(item, snapshot) {
    const periods = historyPeriods(item, snapshot);
    const [status, state] = settlement(item, snapshot, periods);
    const reference = periods.find(period => period.quote)?.quote;
    const path = item.performance;
    const points = path?.closes || [];
    const threshold = predictionThreshold(snapshot);
    const d25 = snapshot.strategy === "d25";
    const target = threshold == null ? null : (d25 ? "T+2 至 T+5 平均" : "次日") + "涨幅 ≥ " + threshold + "%";
    const result = detailGrid([
      ["结算结果", status], ["冻结目标", target],
      ["冻结日收盘价", valueNumber(points[0]?.price, 2)],
      ["四日平均涨幅", d25 && ["hit", "miss"].includes(state)
        ? historyGainText(item.actual_return_pct, threshold, state === "miss") : null],
      ...periods.map((period, i) => [
        (d25 ? "T+" + (i + 2) : "次日涨幅") + (period.source ? " " + period.source : ""),
        period.due ? period.text + " · " + period.due : period.text,
      ]),
      ["最高收盘涨幅", historyGainText(path?.high_pct, threshold)], ["最大收盘回撤", historyGainText(path?.drawdown_pct)],
    ]);
    const chart = closeChart(points, threshold);
    const reason = {
      loading: "正在加载本地日线", missing: "缺少可核对的冻结日行情", unavailable: "日线暂不可用",
      anchor_mismatch: "冻结价与历史收盘价不符，暂不计算走势", incomplete: "部分交易日缺少行情，统计仅含有价收盘日",
    }[path?.status];
    const rows = points.map((p, i) => {
      const quoted = reference && reference.date === p.date;
      const close = quoted ? reference : p;
      const gain = historyGain(close.gain_pct, threshold);
      const label = quoted ? '<span class="stock-code">收盘参考</span>' : "";
      return `<div><span>${i ? "T+" + i : "冻结"}${label}</span><span>${escapeHtml(p.date)}</span><span>${number(close.price, 2)}</span><span class="${gain.className}">${gain.text}</span></div>`;
    }).join("");
    const daily = points.some(p => hasValue(p.price)) ? chart + note("收盘价为未复权价格，累计涨幅按可比收盘计算。命中以正式结算为准。", "muted")
      + `<div class="close-days"><div><span>时点</span><span>交易日</span><span>收盘价</span><span>累计涨幅</span></div>${rows}</div>` : "";
    const quoteNote = reference ? note("收盘参考取自已核实的收盘报价，未计入走势、统计和正式结算。", "muted") : "";
    const retained = path?.retained_through ? note("日线更新失败，保留至 " + path.retained_through + " 的数据。", "muted") : "";
    return section("冻结后表现", result + retained + (reason ? note(reason, "muted") : "") + quoteNote + daily);
  }

  function drawer(item, snapshot) {
    const scores = item.scores || {};
    const historical = snapshot.historical === true;
    const long = snapshot.strategy === "long";
    const action = String(item.action || "unavailable");
    const downside = item.downside || null;
    const presentation = scorePresentation(snapshot, item);
    const conclusionValues = long
      ? [
        ["观察状态", ACTION_LABELS[action] || "观察"],
        ["观察类别", item.group || null],
      ]
      : [
        ["推荐动作", ACTION_LABELS[action] || "动作状态未知"],
        ["入池状态", item.selected === false ? "未入池" : "已入池"],
        [presentation.finalLabel, presentation.tomorrowProbability
          ? valuePercent(scores.final_score) : valueNumber(scores.final_score, 2)],
        [historical ? "冻结排名" : "当前排名", hasValue(item.rank) ? `第 ${number(item.rank, 0)} 名` : null],
        ...(historical ? [
          ["冻结时间", snapshot.frozen_at ? formatDateTime(snapshot.frozen_at) : snapshot.trade_date],
          ["评分档位", snapshot.scoring_profile?.toUpperCase()],
          ["所属行业", item.industry || item.classified_industry],
        ] : []),
        ["入场形态", SETUP_LABELS[item.setup && item.setup.type] || "形态信息暂不可用"],
        ["下行保护", downside ? (downside.status === "pass" ? "通过" : "触发") : null],
      ];
    const { quality, context } = snapshotReasons(snapshot.degraded_reasons);
    const scope = long ? `长期名单整体提示 · ${reasonLabels(quality).join("、")}` : "观察面板列出全榜质量提示";
    const conclusion = [
      detailGrid(conclusionValues),
      `<div class="detail-reason"><span>${long ? "观察依据" : "推荐原因"}</span><strong>${escapeHtml(actionReason(item.action_reason, snapshot))}</strong></div>`,
      context.length ? note(`快照生成方式 · ${reasonLabels(context).join("、")}`, "muted") : "",
      quality.length ? note(`${scope}，无法据此判断本股是否受影响。`, "muted") : "",
      snapshot.read_reasons?.length ? note(`当前读取状态 · ${reasonLabels(snapshot.read_reasons).join("、")}`, "muted") : "",
    ].join("");

    const marketValues = historical
      ? [
        ["冻结价", valueNumber(item.anchor_price, 2)],
        ["冻结日涨跌", historyGainText(item.anchor_daily_return_pct)],
        ["最新价", valueNumber(item.price, 2)],
        ["今日涨跌", historyGainText(item.pct_change)],
        ["冻结至今（未复权）", historyGainText(item.anchor_to_now_pct)],
      ]
      : long
      ? [
        ["最新价", valueNumber(item.price, 2)],
        ["今日涨跌", valuePct(item.pct_change)],
        ["自加选后", valuePct(item.selection_to_now_pct)],
        ["加入日期", item.selection_date || null],
        ["加入锚点价", valueNumber(item.selection_price, 2)],
      ]
      : [
        ["最新价", valueNumber(item.price, 2)],
        ["今日涨跌", valuePct(item.pct_change)],
        ["换手率", valuePercent(item.turnover_rate)],
        ["成交额", valueCompact(item.amount)],
        ["总市值", valueCompact(item.market_cap)],
      ];
    marketValues.push(
      ["报价来源", hasValue(item.source) ? item.source : null],
      ["行情时间", hasValue(item.source_time) ? formatDateTime(item.source_time) : null],
    );
    const requiredMarket = historical
      ? [item.anchor_price, item.anchor_daily_return_pct, item.price, item.pct_change, item.anchor_to_now_pct]
      : long
      ? [item.price, item.pct_change, item.selection_price, item.selection_to_now_pct]
      : [item.price, item.pct_change, item.turnover_rate, item.amount, item.market_cap];
    const marketNotes = [];
    if (item.quote_status === "retained") marketNotes.push(note("保留行情，显示上次报价及原始时间", "warn"));
    if (requiredMarket.some((value) => !hasValue(value))) marketNotes.push(note("部分核心行情暂缺", "warn"));
    if (long) {
      return [
        longReviewDetail(item, snapshot),
        section("观察结论", conclusion),
        section("核心行情", detailGrid(marketValues) + marketNotes.join("")),
      ].join("");
    }

    const inputVersions = snapshot.input_versions || {};
    const scoreVersion = inputVersions.score_model || snapshot.strategy_version;
    const scoreValues = [
      ["评分版本", hasValue(scoreVersion) ? scoreVersion : null],
      ["本地评分", valueNumber(scores.local_score, 2)],
      ["模型相对信号分", valueNumber(scores.model_signal_score, 2)],
      [presentation.probabilityLabel || "达标概率", !presentation.tomorrowProbability && hasValue(scores.target_probability)
        ? valuePercent(scores.target_probability * 100) : null],
      ["平盘或小涨概率", hasValue(scores.neutral_probability) ? valuePercent(scores.neutral_probability * 100) : null],
      ["下跌概率", hasValue(scores.downside_probability) ? valuePercent(scores.downside_probability * 100) : null],
      ["预测超额收益", valuePct(scores.predicted_excess_return_pct)],
      ["估算交易成本", valuePct(scores.estimated_cost_pct)],
      ["预测成本后净超额", valuePct(scores.predicted_net_excess_pct)],
      ["模型分歧", valuePct(scores.model_disagreement_pct)],
      ["旧版DeepSeek评分", valueNumber(scores.deepseek_score, 2)],
      ["旧版DeepSeek风险扣分", Number(scores.deepseek_risk_penalty) > 0 ? number(scores.deepseek_risk_penalty, 2) : null],
    ];
    const scoreParts = [detailGrid(scoreValues)];
    if (presentation.localScore && presentation.probabilityLabel) {
      scoreParts.push(note("席位按本地评分排序，达标概率仅供参考。", "muted"));
    }
    if (presentation.timing === "intraday") {
      scoreParts.push(note("盘中预估使用报价时点的量价。模型按完整日线训练，当前缺少同时段历史校准证据。", "muted"));
    } else if (presentation.timing === "unknown") {
      scoreParts.push(note("本次评分的输入时点待核实。", "muted"));
    }
    const ledger = scores.ledger;
    if (ledger) {
      scoreParts.push(detailGrid([
        ["原策略基础分（已扣缺失）", valueNumber(ledger.weighted_base_score, 2)],
        ["规则奖励合计", valueNumber(ledger.requested_bonus, 2)],
        ["策略上限后奖励", valueNumber(ledger.capped_bonus, 2)],
        ["实际加分", valueNumber(ledger.applied_bonus, 2)],
        ["加分后基础分", valueNumber(ledger.base_score, 2)],
        ["风险规则合计", valueNumber(ledger.raw_risk_penalty, 2)],
        ["上限后风险扣分", valueNumber(ledger.local_risk_penalty, 2)],
        ["实际扣分", valueNumber(ledger.applied_risk_penalty, 2)],
        ["基础分已含财务贡献", valueNumber(ledger.financial_contribution, 2)],
        ["其中成长贡献（不重复加分）", valueNumber(ledger.growth_contribution, 2)],
        ["公司公告风险等级", ledger.company_risk_level == null ? "覆盖不足，待核实" : `${ledger.company_risk_level} 级`],
        ["公告覆盖截止", ledger.company_coverage_end || "待核实"],
        ["显示舍入差额", valueNumber(ledger.rounding_adjustment, 2)],
      ]));
      scoreParts.push(note("本地分 = 基础分 + 实际加分 − 实际扣分；风险最多扣25分，最终限制在0至100分。", "muted"));
      if (!ledger.enabled) scoreParts.push(note("公司额外加减分尚未启用；已确认硬风险仍参与资格过滤。", "warn"));
      const adjustmentReasons = {
        eligible: "符合条件", bonus_cap: "受奖励或100分上限限制", same_group_lower: "同组仅取最高",
        company_policy_pending: "公司奖励和监管扣分未启用", company_risk_active: "存在公司风险，不加分",
        company_coverage_incomplete: "风险覆盖不足，不加分", financial_inputs_incomplete: "财务输入不完整",
        below_financial_threshold: "财务分未达到奖励线", event_cancelled: "已取消", not_implemented: "尚未实施",
        below_event_threshold: "未达到事件阈值", event_expired_or_calendar_missing: "已到期或交易日历不足",
        revision_pending: "修订待核实", risk_group_contribution: "风险组规则值（合计受25分及0分下限约束）",
      };
      for (const entry of ledger.items || []) {
        if (entry.kind === "review") {
          scoreParts.push(note(`待核实：${entry.label}`, "warn"));
        } else {
          scoreParts.push(note(`${entry.label} · 等级 ${entry.level} · 规则${entry.kind === "risk" ? "扣" : "加"} ${number(entry.rule_points, 2)}${entry.kind === "risk" ? "" : ` · 实际加 ${number(entry.applied_points, 2)}`} · ${adjustmentReasons[entry.reason] || "证据条件尚未满足"}${entry.expires_at ? ` · 有效至 ${formatDateTime(entry.expires_at)}` : ""}`, "muted"));
        }
        if (Array.isArray(entry.evidence_ids) && entry.evidence_ids.length) {
          scoreParts.push(`<button type="button" data-company-documents="${escapeHtml(JSON.stringify(entry.evidence_ids.slice(-32)))}">查看公告证据</button><div class="company-documents" aria-live="polite"></div>`);
        }
      }
    } else {
      scoreParts.push(note("该历史记录未保存加减分账本，无法还原明细。", "muted"));
    }
    if (presentation.learnedRank) {
      scoreParts.push(note("模型排序分为同轮合格总体内的排名百分位，不是上涨概率；动作资格依据本地评分和风险条件。", "muted"));
    }
    if (presentation.shadow) {
      scoreParts.push(note("Shadow 仅供观察，尚未取得生产授权，不计入正式推荐业绩。", "warn"));
    }
    if (presentation.preview) {
      scoreParts.push(note(`测试预览 · 数据 ${snapshot.market_trade_date} 收盘 · 计算 ${formatDateTime(snapshot.generated_at)} · 不冻结、不计入正式推荐业绩。`, "warn"));
    }
    scoreParts.push(note(reviewResult(item, snapshot), "muted"));
    if (Array.isArray(item.risks) && item.risks.length > 0) {
      scoreParts.push('<h4 class="detail-subtitle">实际风险</h4>', riskList(item.risks));
    }
    const research = item.research_coverage;
    const researchParts = hasResearchCoverage(research) ? detailGrid([
      ["总体状态", researchStatus(research)],
      ["研究证据", `${number(research.evidence_count, 0)} 条`],
      ["结构化风险事实", `${number(research.structured_risk_fact_count, 0)} 条`],
      ["财务数据", researchComponentStatus(research, "financial")],
      ["公司公告 / 减持", researchComponentStatus(research, "announcements")],
      ["股权质押", researchComponentStatus(research, "pledge")],
      ["限售解禁", researchComponentStatus(research, "unlock")],
    ]) : "";
    if (downside) {
      scoreParts.push(
        '<h4 class="detail-subtitle">下行保护</h4>',
        detailGrid([
          ["ATR20", valuePercent(downside.atr20_pct)],
          ["日内回撤 / ATR", hasValue(downside.intraday_reversal_atr) ? `${number(downside.intraday_reversal_atr, 2)} 倍` : null],
          ["历史最大回撤", valuePercent(downside.historical_drawdown_pct)],
        ]),
      );
      if (Array.isArray(downside.reasons) && downside.reasons.length > 0) {
        scoreParts.push(note(downside.reasons.map(downsideReasonLabel).join("、"), "warn"));
      }
    }

    return [
      section("推荐结论", conclusion),
      section("核心行情", detailGrid(marketValues) + marketNotes.join("")),
      historical ? historyDetails(item, snapshot) : "",
      section("公司风险研究", researchParts),
      section("评分与风险", scoreParts.join("")),
    ].join("");
  }

  function section(title, body) {
    if (!body) return "";
    return `<section class="detail-section"><h3>${escapeHtml(title)}</h3>${body}</section>`;
  }

  function detailGrid(values) {
    const present = values.filter((entry) => hasValue(entry[1]));
    if (present.length === 0) return "";
    return `<div class="detail-grid">${present.map(([label, value]) => `<div class="detail-value"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong></div>`).join("")}</div>`;
  }

  function note(message, level) {
    return `<div class="detail-note" data-level="${escapeHtml(level)}">${escapeHtml(message)}</div>`;
  }

  function riskList(risks) {
    return `<ul class="detail-list detail-risk-list">${risks.map((risk) => {
      const label = RISK_LABELS[risk.risk_code] || "其他风险提示";
      const origin = risk.origin === "local" ? "本地" : risk.origin === "deepseek" ? "DeepSeek" : "来源未保存";
      const veto = risk.veto_applied === true ? " · 已生效否决" : "";
      return `<li><b>${escapeHtml(label)}</b><span>${escapeHtml(` · ${origin}${veto}`)}</span></li>`;
    }).join("")}</ul>`;
  }

  function downsideReasonLabel(reason) {
    return Object.hasOwn(DOWNSIDE_REASON_LABELS, reason) ? DOWNSIDE_REASON_LABELS[reason] : "下行保护条件触发";
  }

  function actionReason(value, snapshot) {
    const reason = String(value || "");
    if (reason === "below_score_threshold" && snapshot?.historical && !snapshot.prediction_target) {
      return "评分未达到执行门槛";
    }
    if (Object.hasOwn(ACTION_REASON_LABELS, reason)) return ACTION_REASON_LABELS[reason];
    if (reason.startsWith("market_data_observe_only:")) return "行情或交易规则受限，仅供观察";
    if (reason.startsWith("downside_guard:")) {
      const reasons = reason.slice("downside_guard:".length).split(",").map(downsideReasonLabel);
      return `下行保护：${reasons.join("、")}，仅供观察`;
    }
    return reason ? "推荐条件暂未满足" : "暂无补充说明";
  }

  function reviewStatus(item) {
    const outcome = item.review_outcome;
    if (outcome === "astra") return "Astra 已复核";
    if (outcome) return ({ applied: "已复核", abstain: "已弃权", late: "已迟到", rejected: "未通过" })[outcome] || "结果未知";
    if (item.research_coverage && item.research_coverage.review_eligible === false) return "未入复核";
    return item.research_coverage && item.research_coverage.review_eligible === true ? "无结果" : "无记录";
  }

  function reviewResult(item, snapshot) {
    const { learnedRank, tomorrowProbability } = scorePresentation(snapshot);
    const preserved = tomorrowProbability ? "席位按模型达标预估排序"
      : learnedRank ? "模型排序分保持不变" : "最终评分仍为本地分";
    const unreviewed = tomorrowProbability || learnedRank ? preserved : "最终评分为本地分";
    const outcome = item.review_outcome;
    if (outcome) return ({
      astra: "Astra 已复核全部候选并确定六席及排名，保留各项本地评分",
      applied: `结构化风险复核已完成；${preserved}`,
      abstain: `风险复核弃权；${preserved}`,
      late: "风险复核结果迟到，未参与本次决策",
      rejected: tomorrowProbability ? `风险复核未生效，${preserved}`
        : learnedRank ? "风险复核未生效，保留模型排序结果" : "风险复核未生效，保留本地决策",
    })[outcome] || `复核结果未知；${unreviewed}`;
    if (item.research_coverage && item.research_coverage.review_eligible === false) {
      return `未进入本次 DeepSeek 复核候选；${unreviewed}`;
    }
    return item.research_coverage && item.research_coverage.review_eligible === true
      ? `本次 DeepSeek 复核无结果；${unreviewed}`
      : `未保存 DeepSeek 复核结果；${unreviewed}`;
  }

  function hasResearchCoverage(research) {
    if (!research || !research.components) return false;
    return ["financial", "announcements", "pledge", "unlock"]
      .some((key) => ["known_clear", "known_risk", "stale", "unknown"].includes(research.components[key]));
  }

  function researchStatus(research) {
    const values = ["financial", "announcements", "pledge", "unlock"].map((key) => research.components[key]);
    if (values.every((value) => value === "known_clear" || value === "known_risk")) return "四项资料已获取";
    if (values.every((value) => value === "unknown")) return "四项资料待获取";
    return "部分资料可用或已过期";
  }

  function researchComponentStatus(research, key) {
    const status = research && research.components && research.components[key];
    return ({ known_clear: "资料已获取", known_risk: "已确认风险", stale: "资料已过期", unknown: "未获取" })[status]
      || "历史状态未知";
  }

  function snapshotReasons(values) {
    const quality = new Set(), context = new Set();
    for (const value of Array.isArray(values) ? values : []) {
      if (typeof value !== "string" || !value.trim()) continue;
      const reason = value.trim();
      const code = reason.replace(/^(tomorrow|d25|long):/, "");
      if (GENERATION_LABELS.has(code)) context.add(code);
      else quality.add(reason);
    }
    return { quality: [...quality], context: [...context] };
  }

  function reasonLabel(value) {
    const reason = String(value || "").trim();
    if (!reason) return "部分数据暂不可用";
    if (GENERATION_LABELS.has(reason)) return GENERATION_LABELS.get(reason);
    if (reason === "history_quotes:history_publication_unavailable") return "历史日线更新失败，保留上次可用数据";
    if (reason.startsWith("history_quotes:")) return "历史榜单的最新报价暂不可用";
    if (Object.hasOwn(DEGRADED_REASON_LABELS, reason)) return DEGRADED_REASON_LABELS[reason];
    const separator = reason.indexOf(":");
    if (separator > 0) {
      const prefix = reason.slice(0, separator);
      const suffix = reason.slice(separator + 1);
      if (BOARD_LABELS[prefix] && DEGRADED_REASON_LABELS[suffix]) {
        return `${BOARD_LABELS[prefix]}：${DEGRADED_REASON_LABELS[suffix]}`;
      }
      if (["eastmoney", "sina", "tencent", "tencent_market", "tushare", "akshare", "company_evidence"].includes(prefix)) {
        return "行情数据源暂不可用";
      }
    }
    if (/[\u3400-\u9fff]/u.test(reason)) return reason;
    return "部分数据暂不可用";
  }

  function reasonLabels(values) {
    if (!Array.isArray(values)) return [];
    return [...new Set(values.map(reasonLabel))];
  }

  function statusErrorLabel(value) {
    const error = String(value || "").trim();
    if (!error) return "无";
    if (error.includes("TopK live overlay degraded")) return "TopK 行情刷新暂时降级";
    if (error.includes("batch deadline") || error.includes("deadline expired")) return "数据处理超过本批截止时间";
    if (error.includes("after-close") || error.includes("close rebuild")) return "收盘荐股恢复暂时降级";
    if (error.includes("board scoring degraded")) return "分板评分暂时降级，已保留最近有效结果";
    if (error.includes("DeepSeek review degraded")) return "模型复核暂时降级，继续使用本地评分";
    if (error.includes("market data degraded")) return "行情数据暂时降级";
    if (DEGRADED_REASON_LABELS[error] || error.includes(":board_")) return reasonLabel(error);
    if (/^[\u3400-\u9fff，。：；、\s]+$/u.test(error)) return error;
    return "运行链路暂时降级";
  }

  function fusionModeLabel(value) {
    return FUSION_MODE_LABELS[String(value || "")] || "评分模式";
  }

  function rememberDiagnostic(values, value) {
    const raw = String(value || "").trim();
    if (!raw || values.includes(raw)) return;
    values.push(raw.slice(0, 300));
    if (values.length > 20) values.shift();
  }

  function hasValue(value) {
    return value !== null && value !== undefined && value !== "";
  }

  function valueNumber(value, digits) {
    return hasValue(value) ? number(value, digits) : null;
  }

  function valuePct(value) {
    return hasValue(value) ? pct(value).text : null;
  }

  function valuePercent(value) {
    return hasValue(value) ? `${number(value, 2)}%` : null;
  }

  function valueCompact(value) {
    return hasValue(value) ? compact(value) : null;
  }

  function formatDateTime(value) {
    const parsed = new Date(value);
    if (!Number.isFinite(parsed.getTime())) return "-";
    return parsed.toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" });
  }

  function formatTime(value) {
    const parsed = new Date(value);
    if (!Number.isFinite(parsed.getTime())) return "-";
    return parsed.toLocaleTimeString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" });
  }

  window.TraderRender = {
    actionReason,
    marketCells,
    drawer,
    escapeHtml,
    formatDateTime,
    formatTime,
    historyTable,
    longTable,
    fusionModeLabel,
    rememberDiagnostic,
    number,
    pct,
    pipelineReasonLabel,
    pipelineFacetLabel,
    reasonLabel,
    reasonLabels,
    snapshotReasons,
    row,
    rows,
    tableColumnCount,
    tableDefinition,
    tableRows,
    statusErrorLabel,
    sourceLabel,
    scorePresentation,
  };
})();
