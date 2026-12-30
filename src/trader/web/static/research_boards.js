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
  const reasons = new Map([
    ["restricted_hold", "受限保留"], ["retained_top50", "前 50 名保留"], ["new_entry", "新入选"],
    ["outside_top50", "跌出前 50 名"], ["ineligible", "资格未通过"],
    ["outside_universe", "移出千股池"], ["industry_limit", "行业席位已满"],
  ]);
  const notices = new Map([
    ["starting", "等待后台首次计算"], ["preopen", "等待开盘"],
    ["calendar_unavailable", "交易日历不可用"],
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
    const v6 = board === "v6";
    const market = row.market || {};
    const live = Number.isFinite(market.price);
    const item = {
      code: row.code, name: market.name, industry: row.industry, board: row.board || market.board,
      price: live ? market.price : row.price, pct_change: market.pct_change, turnover_rate: market.turnover_rate,
      market_cap: market.market_cap, amount: live ? market.amount : row.amount,
    };
    const label = v6 ? (row.disposition === "observe_only" ? "仅观察" : "研究席位") : "模拟持仓";
    const scoreDetail = v6 ? "本地分 " + number(row.local_score) : "目标权重 " + number(row.weight * 100) + "%";
    const votes = v6 && Number.isInteger(row.downside_votes) ? " · 看跌 " + row.downside_votes + "/3" : "";
    const reason = v6 ? (row.execution_gate || "按融合分排名") : (reasons.get(row.reason) || "待核实");
    return `<tr><td>${render.escapeHtml(row.rank || "—")}</td>
      <td><span class="tier-tag">${label}</span></td>
      ${v6 ? render.marketCells(item) : portfolioMarketCells(item, row, intraday)}
      <td><div class="score-stack"><span>${number(row.score)}</span><span>${scoreDetail}${votes}</span></div></td>
      <td class="reason-cell"><div class="reason-stack"><span class="reason-tag">${render.escapeHtml(reason)}</span>
      <span class="review-status">风险复核：—</span></div></td></tr>`;
  }

  function table(title, rows, emptyMessage, intraday = false) {
    const render = window.TraderRender;
    const board = active.board;
    const scoreLabel = board === "v6" ? "融合分 / 本地评分" : "模型分 / 目标权重";
    const definition = render.currentTable(null, scoreLabel);
    const body = rows.length ? rows.map(row => researchRow(row, board, intraday)).join("")
      : `<tr><td class="table-state" colspan="11">${render.escapeHtml(emptyMessage)}</td></tr>`;
    const grid = element("table");
    grid.setAttribute("aria-label", title);
    grid.innerHTML = `<colgroup>${definition.columns}</colgroup><thead>${definition.head}</thead><tbody>${body}</tbody>`;
    return grid;
  }

  function ranked(section, title, board) {
    notes.append(element("p", "观察时间 " + stamp(board.observed_at) + " · 共同候选 "
      + board.common_count + " / " + board.population_count + " 只"));
    if (Number.isInteger(board.veto_count)) {
      notes.append(element("p", "V1、V2、V3 中至少两档的下跌概率超过 50% 时排除，本次排除 "
        + board.veto_count + " 只。各档概率依次为下跌、平盘或小涨、达标。"));
    }
    for (const row of board.seats) {
      const priceNote = Number.isFinite(row.market?.price) ? "" : " · 采用入榜时行情 " + stamp(row.quote_source_time);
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
      const exits = board.exits.map(row => row.code + "（" + (reasons.get(row.reason) || "待核实") + "）");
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
    timing.textContent = available
      ? [active.board.toUpperCase(), source, rows.length + " 席", "生成 " + stamp(board.generated_at || board.observed_at), quoteTime].filter(Boolean).join(" · ")
      : title;
    if (stale) section.append(element("p", "保留本日最近有效结果 · " + (gaps || notices.get(board.failure) || board.failure)));
    if (board.failure === "board_quotes_unavailable") {
      notes.append(element("p", "部分入榜行情未能核验，保留冻结名单，缺失的行情字段显示为短横线。"));
    }
    if (board.frozen) notes.append(element("p", "冻结时间 " + stamp(board.frozen_at)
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
      const current = JSON.stringify(boards[board]);
      if (current !== signature) {
        resetNotes();
        results.replaceChildren(boardSection(title, boards[board], board === "v6" ? ranked : portfolio));
        retained = ["live", "closed", "stale"].includes(boards[board].status) ? boards[board] : null;
        signature = current;
      }
    } catch {
      if (controller !== request || !visible()) return;
      if (active.session !== session()) return restart();
      signature = "";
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
        if (visible()) timer = window.setTimeout(refresh, retained?.status === "closed" && signature ? 30000 : 5000);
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
      ? "融合榜按共同候选内的加权分位排名，分位以 100 为最高。"
      : "明天和 D25 共用 V8 模拟组合。盘中和收盘都使用前 67 日量价、本地财报和当日行情。买卖压力由价量估算，不能代表真实资金流。收盘按实际收盘价冻结，替代因子的收益尚未验证。";
  }

  function sync({ strategy, researchBoard: board }, readOptions) {
    if (board ? active?.strategy === strategy && active.board === board && active.session === session() : !active) return;
    const label = strategy === "tomorrow" ? "明天" : "D25";
    const title = board === "v6" ? "V6 · " + label + "融合排名" : "V8 · M²-Alpha M-2-M 组合";
    active = board ? { strategy, board, readOptions, title, session: session() } : null;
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
    else if (active.session !== session() || !retained) restart();
    else refresh();
  });
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", event => { if (event.persisted) restart(); });
  function manualRefresh() {
    window.clearTimeout(timer);
    refresh();
  }

  window.TraderResearchBoards = Object.freeze({ sync, refresh: manualRefresh });
})();
