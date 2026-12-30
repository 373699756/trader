(function () {
  "use strict";

  const panel = document.getElementById("research-boards");
  const results = document.getElementById("research-results");
  const scope = document.getElementById("research-scope");
  const notes = document.getElementById("research-notes");
  const summary = document.getElementById("research-summary");
  const summaryTitle = document.getElementById("research-title");
  const summaryDate = document.getElementById("research-date");
  const summaryStatus = document.getElementById("research-status");
  const timing = document.getElementById("research-timing");
  // Intl rounds decimal ties away from zero, including negative model scores.
  const decimal = new Intl.NumberFormat("zh-CN", {
    minimumFractionDigits: 2, maximumFractionDigits: 2, useGrouping: false, roundingMode: "halfExpand",
  });
  const shanghai = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23",
  });
  const exitReasons = new Map([
    ["outside_top50", "跌出前 50 名"], ["ineligible", "资格未通过"],
    ["outside_universe", "移出千股池"], ["industry_limit", "行业席位已满"],
  ]);
  const notices = new Map([
    ["starting", "等待后台首次计算"], ["preopen", "等待开盘"],
    ["calendar_unavailable", "交易日历不可用"],
    ["v8_disabled", "V8 未启动"],
    ["v9_model_missing", "未找到本策略的 V9 模型"],
    ["v9_model_invalid", "V9 模型校验未通过"], ["v9_input_unavailable", "V9 量价输入暂不可用"],
    ["v9_model_not_visible", "V9 模型在本轮观察时点尚不可用"], ["v9_waiting_v1", "等待 V1 本轮资格审核"],
    ["v9_close_capture_missing", "等待 V1 收盘行情存档"], ["v9_close_capture_mismatch", "收盘行情与 V1 冻结证据不一致"],
    ["v9_history_unavailable", "V9 所需历史行情不可用"], ["v9_history_not_visible", "历史行情在本轮观察时点尚不可用"],
    ["v9_history_window_invalid", "V9 历史行情窗口不完整"], ["v9_history_calendar_mismatch", "历史行情与交易日历不一致"],
    ["v9_history_row_invalid", "历史量价数据校验未通过"], ["v9_quote_population_invalid", "候选行情校验未通过"],
    ["v9_calendar_missing", "缺少 V9 所需交易日历"], ["v9_record_not_visible", "V9 冻结记录尚未可见"],
    ["v9_universe_limit", "股票数量超出 V9 输入上限"],
    ["v9_invalid_predictions", "V9 模型预测值无效"], ["v9_clock_regressed", "V9 生成时间早于观察时间"],
    ["v9_unavailable", "量价研究榜暂不可用"], ["v9_round_expired", "V9 盘中结果已过期"],
    ["v8_waiting_v1", "等待 V1 明天档本轮资格审核"], ["v8_round_expired", "盘中预估已过期"],
    ["v8_close_capture_missing", "等待 V1 收盘行情存档"], ["v8_close_capture_mismatch", "收盘行情与 V1 冻结证据不一致"],
    ["v8_close_coverage_short", "收盘行情与量价、财报交集不足，等待补冻"],
    ["v8_intraday_coverage_short", "67 日量价、可见财报和本轮有效行情交集不足 1,000 只"],
    ["v8_financial_coverage_short", "可用的本地财报不足 1,000 只"],
    ["v8_intraday_window_closed", "盘中预估结束，等待收盘组合"],
    ["v6_waiting_sources", "等待三档同批结果"], ["v6_freeze_missing", "缺少正式冻结记录"],
    ["v6_trace_missing", "缺少同批候选明细"], ["v6_empty_common_population", "暂无共同候选"],
    ["v6_missing_return_probabilities", "缺少三分类概率，无法进行看跌投票"],
    ["v6_invalid_return_probabilities", "三分类概率不完整或无效，无法进行看跌投票"],
    ["v6_target_mismatch", "三档预测目标不一致"], ["v6_round_expired", "已超过评分轮次时限"],
    ["v6_record_not_visible", "V6 冻结记录尚未可见"], ["v6_intraday_window_closed", "盘中选席结束，等待收盘榜单"],
    ["v6_model_not_visible", "模型在本轮观察时点尚不可用"], ["v6_clock_regressed", "V6 生成时间早于观察时间"],
    ["v6_market_batch_mismatch", "三档行情批次尚未对齐"], ["v6_decision_missing_or_late", "缺少当时可见的决策明细"],
    ["v8_previous_session_missing", "缺少上一个交易日组合，请按日期补齐"],
    ["v8_weights_missing", "未找到 M-2-M 权重"], ["v8_panel_missing", "尚未下载日频因子库"],
    ["v8_daily_missing", "日线补充字段尚未入库"], ["v8_daily_basic_missing", "缺少每日估值和交易指标"],
    ["v8_moneyflow_missing", "缺少个股资金流"], ["v8_factor_not_visible", "因子入库时间晚于本轮读取时间"],
    ["v8_history_calendar_mismatch", "正式日线尚未覆盖交易窗口"],
    ["v8_volume_unit_invalid", "日线量额与成交价格不符"], ["v8_history_close_mismatch", "两来源收盘价不一致"],
    ["v8_eligible_coverage_short", "完整覆盖所需交易日的合格股票不足 1,000 只"],
    ["v8_weight_digest_mismatch", "M-2-M 权重摘要不匹配"],
    ["v8_torch_unavailable", "PyTorch 不可用"], ["v8_universe_incomplete", "合格股票不足 1,000 只"],
    ["v8_window_incomplete", "缺少完整的 68 个交易日"], ["v8_incomplete_factors", "面板因子不完整"],
  ]);
  let active = null;
  let request = null;
  let timer;
  let signature = "";
  let retained = null;

  function element(tag, text = "", className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function number(value) {
    return Number.isFinite(value) ? decimal.format(value) : "—";
  }

  function ratioPercent(value) {
    return Number.isFinite(value) ? number(value * 100) + "%" : "—";
  }

  function session() {
    const parts = shanghai.formatToParts(Date.now());
    const part = name => parts.find(entry => entry.type === name).value;
    return [part("year"), part("month"), part("day"), Number(part("hour")) >= 15].join("-");
  }

  function stamp(value) {
    return value ? value.slice(0, 19).replace("T", " ") : "—";
  }

  function portfolioMarketCells(item, row, intraday) {
    const live = Number.isFinite(row.market?.price);
    const origin = live ? "" : intraday ? "榜单价" : "收盘价";
    const priceTime = live ? "行情 " + stamp(row.market.source_time) : origin + " " + stamp(row.quote_source_time);
    const originTime = row.quote_source_time ? stamp(row.quote_source_time).slice(11) : "";
    return window.TraderRender.marketCells(item, priceTime, origin, originTime);
  }

  function researchRow(row, board, intraday) {
    const render = window.TraderRender;
    const isPortfolio = board === "v8";
    const market = row.market || {};
    const live = Number.isFinite(market.price);
    const item = {
      code: row.code, name: market.name, industry: row.industry, board: row.board || market.board,
      price: live ? market.price : row.price, pct_change: market.pct_change, turnover_rate: market.turnover_rate,
      market_cap: market.market_cap, amount: live ? market.amount : row.amount,
    };
    const label = isPortfolio ? "模拟持仓" : board === "v9" || row.disposition === "observe_only" ? "仅观察" : "研究席位";
    const votes = Number.isInteger(row.downside_votes) ? " · 看跌 " + row.downside_votes + "/3" : "";
    const scoreDetail = isPortfolio ? "目标权重 " + ratioPercent(row.weight)
      : board === "v9" ? "预测相对收益 " + ratioPercent(row.predicted_return)
      : "本地分 " + number(row.local_score) + votes;
    const reason = isPortfolio ? row.reason : row.execution_gate || (board === "v9" ? "v9_price_volume" : "v6_fusion");
    const risk = board === "v9" ? "严重亏损概率 " + ratioPercent(row.risk_probability) : "风险复核：—";
    return `<tr><td>${render.escapeHtml(row.rank || "—")}</td>
      <td><span class="tier-tag">${label}</span></td>
      ${isPortfolio ? portfolioMarketCells(item, row, intraday) : render.marketCells(item)}
      <td><div class="score-stack"><span>${number(row.score)}</span><span>${scoreDetail}</span></div></td>
      <td class="reason-cell"><div class="reason-stack"><span class="reason-tag">${render.escapeHtml(render.researchReason(reason))}</span>
      <span class="review-status">${risk}</span></div></td></tr>`;
  }

  function table(title, rows, emptyMessage, intraday = false) {
    const render = window.TraderRender;
    const board = active.board;
    const scoreLabel = board === "v6" ? "融合分 / 本地评分"
      : board === "v9" ? "量价分 / 预测相对收益" : "模型分 / 目标权重";
    const definition = render.currentTable(null, scoreLabel, board === "v9" ? "原因 / 严重亏损概率" : undefined);
    const body = rows.length ? rows.map(row => researchRow(row, board, intraday)).join("")
      : `<tr><td class="table-state" colspan="11">${render.escapeHtml(emptyMessage)}</td></tr>`;
    const grid = element("table");
    grid.setAttribute("aria-label", title);
    grid.innerHTML = `<colgroup>${definition.columns}</colgroup><thead>${definition.head}</thead><tbody>${body}</tbody>`;
    return grid;
  }

  function ranked(section, title, board) {
    const v9 = active.board === "v9";
    notes.append(element("p", "观察时间 " + stamp(board.observed_at) + (v9 ? " · 可评分 " : " · 共同候选 ")
      + board.common_count + " / " + board.population_count + " 只"));
    if (v9) {
      notes.append(element("p", "训练数据截至 " + (board.source_cutoff || "—") + " · 模型训练时间 " + stamp(board.trained_at)));
      const threshold = active.strategy === "tomorrow" ? "次日最低价较信号日收盘价下跌至少 1.5 倍" : "随后五个交易日最低价较信号日收盘价下跌至少 2.5 倍";
      notes.append(element("p", "严重亏损指" + threshold + "的 20 日平均真实波幅（ATR）。"));
      if (board.status !== "closed") notes.append(element("p", "盘中使用当前量价预估，收盘后重新计算。"));
    } else if (Number.isInteger(board.percentile_count)) {
      notes.append(element("p", "先按全部共同候选计算分位，再剔除至少两票看跌的股票。分位和权重保持不变。本次参与分位计算 "
        + board.percentile_count + " 只。"));
    } else {
      notes.append(element("p", "此记录未保存分位计算的样本数，按原榜显示。"));
    }
    if (Number.isInteger(board.veto_count)) {
      notes.append(element("p", "V1、V2、V3 中至少两档的下跌概率超过 50% 时排除，本次排除 "
        + board.veto_count + " 只。各档概率依次为下跌、平盘或小涨、达标。"));
    }
    for (const row of board.seats) {
      const priceNote = Number.isFinite(row.market?.price) ? "" : " · 采用入榜时行情 " + stamp(row.quote_source_time);
      if (v9) {
        notes.append(element("p", row.code + " · 分位（相对收益 / 排序 / 低风险） "
          + [row.return_percentile, row.rank_percentile, row.safety_percentile].map(number).join(" / ") + priceNote));
        continue;
      }
      notes.append(element("p", row.code + " · 分位（本地 / V1 / V2 / V3） "
        + [row.local_percentile, row.v1_percentile, row.v2_percentile, row.v3_percentile].map(number).join(" / ") + priceNote));
      if (Array.isArray(row.voters)) {
        notes.append(element("p", row.voters.map(voter => voter.profile.toUpperCase() + " "
          + [voter.downside_probability, voter.neutral_probability, voter.target_probability]
            .map(value => number(value * 100) + "%").join(" / ")).join(" · ")));
      }
    }
    section.append(table(title, board.seats, "本轮没有符合条件的席位。"));
  }

  function portfolio(section, title, board) {
    notes.append(element("p", "数据时间 " + stamp(board.observed_at) + " · 生成时间 " + stamp(board.generated_at)
      + " · " + board.universe_size + " 只股票" + (board.previous_date ? " · 上期 " + board.previous_date : "")));
    section.append(table(title, board.positions, "本期组合为空。", board.status !== "closed"));
    if (board.exits.length) {
      const exits = board.exits.map(row => row.code + "（" + (exitReasons.get(row.reason) || "待核实") + "）");
      notes.append(element("p", "本期移出 " + exits.join("、"), "research-exits"));
    }
  }

  function boardSection(title, board, render) {
    const section = element("section");
    const stale = board.status === "stale";
    const available = stale || board.status === "live" || board.status === "closed";
    const liveLabel = active.board === "v8" ? "盘中预估" : "盘中";
    const phase = stale ? liveLabel + "已过期" : board.frozen ? "已冻结"
      : available ? (board.status === "live" ? liveLabel : "收盘") : "";
    const missing = board.missing_days;
    const gaps = missing ? [["daily", "日线补充"], ["daily_basic", "每日指标"], ["moneyflow", "真实个股资金流"]]
      .filter(([key]) => missing[key] > 0).map(([key, name]) => name + "缺 " + missing[key] + " 天").join(" · ") : "";
    summaryDate.textContent = board.trade_date || "—";
    summaryStatus.textContent = phase || (gaps ? "历史因子不完整" : notices.get(board.status) || board.status);
    const rows = board.seats || board.positions || [];
    const times = rows.map(row => row.market?.source_time).filter(Boolean).sort();
    const quoteTime = times.length ? "最新行情 " + stamp(times.at(-1)).slice(11) : "暂无更新行情";
    const source = board.factor_source === "local_estimate" ? "本地替代因子" : "";
    const generated = board.generated_at ? "生成 " + stamp(board.generated_at) : "生成时间未知";
    timing.textContent = available
      ? [active.board.toUpperCase(), source, rows.length + " 席", generated, quoteTime].filter(Boolean).join(" · ")
      : title;
    if (stale) section.append(element("p", "保留本日最近有效结果 · " + (gaps || notices.get(board.failure) || board.failure)));
    if (board.failure === "board_quotes_unavailable") {
      notes.append(element("p", "部分入榜行情未能核验，保留冻结名单，缺失的行情字段显示为短横线。"));
    }
    if (board.status === "v9_model_missing") {
      notes.append(element("p", "可在本地单独训练本策略的模型，命令为 ./run.sh train v9 " + active.strategy));
    }
    if (board.frozen) notes.append(element("p", "冻结时间 " + (board.frozen_at ? stamp(board.frozen_at) : "未知")
      + (board.signal_at ? " · 盘中选席 " + stamp(board.signal_at) : "")));
    if (available) render(section, title, board);
    else section.append(table(title, [], gaps || notices.get(board.status) || "当前不可用 · " + board.status));
    return section;
  }

  function visible() {
    return active && document.visibilityState !== "hidden";
  }

  async function refresh() {
    if (!visible() || request) return;
    if (active.session !== session()) return restart();
    const { strategy, readOptions, title, board } = active;
    const controller = new AbortController();
    request = controller;
    try {
      const response = await fetch("/api/research/boards/" + strategy, readOptions(controller));
      const boards = await response.json();
      if (controller !== request || !visible()) return;
      if (active.session !== session()) return restart();
      if (!response.ok || boards.strategy !== strategy) throw new Error("invalid board response");
      if (!boards[board] || typeof boards[board].status !== "string") throw new Error("missing board");
      active.disabled = board === "v8" && boards[board].status === "v8_disabled";
      const current = JSON.stringify(boards[board]);
      if (current !== signature) {
        resetNotes();
        if (active.disabled) notes.textContent = "本次启动不计算 V8 盘中和收盘组合。可从日期选择器查看已有冻结记录。";
        results.replaceChildren(boardSection(title, boards[board], board === "v8" ? portfolio : ranked));
        retained = ["live", "closed", "stale"].includes(boards[board].status) ? boards[board] : null;
        signature = current;
      }
    } catch {
      if (controller !== request || !visible()) return;
      signature = "";
      if (active.disabled) {
        summaryStatus.textContent = "上次状态为 V8 未启动，刷新失败";
        return;
      }
      if (active.session !== session()) return restart();
      if (retained) {
        const phase = board === "v8" && retained.status !== "closed" ? "盘中预估已过期" : "刷新失败";
        summaryStatus.textContent = phase + " · 保留上次结果，自动重试";
        return;
      }
      resetNotes();
      summaryDate.textContent = "—";
      summaryStatus.textContent = "暂时无法读取";
      results.replaceChildren(table(title, [], "暂时无法读取研究榜单，稍后自动重试。"));
    } finally {
      if (request === controller) {
        request = null;
        if (visible() && !active.disabled) {
          timer = window.setTimeout(refresh, retained?.status === "closed" && signature ? 30000 : 5000);
        }
      }
    }
  }

  function pause() {
    window.clearTimeout(timer);
    request?.abort();
    request = null;
  }

  function stop() {
    pause();
    signature = "";
    retained = null;
    results.textContent = "";
  }

  function restart() {
    stop();
    resetNotes();
    if (visible()) {
      active.session = session();
      timing.textContent = active.title;
      summaryDate.textContent = "—";
      summaryStatus.textContent = "读取中";
      results.replaceChildren(table(active.title, [], "正在读取研究榜单…"));
      refresh();
    }
  }

  function resetNotes() {
    notes.textContent = !active ? "" : active.board === "v6"
      ? "明天和 D25 各自按融合分排名，最多六席。"
      : active.board === "v9"
      ? "明天和 D25 各自排名，最多六席。量价分按相对收益、排序、低风险三项分位加权，权重依次为 40%、35%、25%。分位越高越好。相对收益以各训练日有效样本的等权平均收益为基准。模型预测仅供研究，未验证实际交易收益。"
      : "明天和 D25 共用 V8 模拟组合。盘中和收盘都使用前 67 日量价、本地财报和当日行情。买卖压力由价量估算，不能代表真实资金流。收盘按实际收盘价冻结，替代因子的收益尚未验证。";
  }

  function sync({ strategy, researchBoard: board }, readOptions) {
    if (board ? active?.strategy === strategy && active.board === board && (active.disabled || active.session === session()) : !active) return;
    const label = strategy === "tomorrow" ? "明天" : "D25";
    const title = board === "v6" ? "V6 · " + label + "融合排名"
      : board === "v9" ? "V9 · " + label + "量价研究榜" : "V8 · M²-Alpha M-2-M 组合";
    active = board ? { strategy, board, readOptions, title, session: session(), disabled: false } : null;
    panel.hidden = !active;
    summary.hidden = !active;
    timing.hidden = !active;
    summaryTitle.textContent = active ? title : "";
    results.hidden = !active;
    scope.textContent = active ? title + "说明" : "";
    restart();
  }

  document.addEventListener("visibilitychange", () => {
    if (!visible()) pause();
    else if (active.disabled) return;
    else if (active.session !== session() || !retained) restart();
    else refresh();
  });
  window.addEventListener("pagehide", () => active?.disabled ? pause() : stop());
  window.addEventListener("pageshow", event => { if (event.persisted && !active?.disabled) restart(); });
  function manualRefresh() {
    window.clearTimeout(timer);
    refresh();
  }

  window.TraderResearchBoards = Object.freeze({ sync, refresh: manualRefresh });
})();
