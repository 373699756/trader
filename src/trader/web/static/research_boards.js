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
    ["calendar_unavailable", "交易日历不可用"], ["waiting_close", "等待收盘数据"],
    ["v6_waiting_sources", "等待三档同批结果"], ["v6_freeze_missing", "缺少正式冻结记录"],
    ["v6_trace_missing", "缺少同批候选明细"], ["v6_empty_common_population", "暂无共同候选"],
    ["v6_target_mismatch", "三档预测目标不一致"], ["v6_round_expired", "已超过评分轮次时限"],
    ["v6_market_batch_mismatch", "三档行情批次尚未对齐"], ["v6_decision_missing_or_late", "缺少当时可见的决策明细"],
    ["v8_previous_session_missing", "缺少上一个交易日组合，请按日期补齐"],
    ["v8_weights_missing", "未找到 M-2-M 权重"], ["v8_panel_missing", "尚未下载日频因子库"],
    ["v8_daily_missing", "日线补充字段尚未入库"], ["v8_daily_basic_missing", "缺少每日估值和交易指标"],
    ["v8_moneyflow_missing", "缺少个股资金流"], ["v8_factor_not_visible", "因子入库时间晚于本轮读取时间"],
    ["v8_history_calendar_mismatch", "正式日线尚未覆盖交易窗口"],
    ["v8_volume_unit_invalid", "日线量额与成交价格不符"], ["v8_history_close_mismatch", "两来源收盘价不一致"],
    ["v8_eligible_coverage_short", "完整覆盖 68 日的合格股票不足 1,000 只"],
    ["v8_weight_digest_mismatch", "M-2-M 权重摘要不匹配"],
    ["v8_torch_unavailable", "PyTorch 不可用"], ["v8_universe_incomplete", "合格股票不足 1,000 只"],
    ["v8_window_incomplete", "缺少完整的 68 个交易日"], ["v8_incomplete_factors", "面板因子不完整"],
  ]);
  let active = null;
  let request = null;
  let timer;
  let signature = "";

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

  function researchRow(row, board) {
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
    const reason = v6 ? (row.execution_gate || "按融合分排名") : (reasons.get(row.reason) || "待核实");
    const priceTime = live ? "行情 " + stamp(market.source_time)
      : v6 ? "榜单行情 " + stamp(row.quote_source_time) : "组合收盘价";
    return `<tr><td>${render.escapeHtml(row.rank || "—")}</td>
      <td><span class="tier-tag">${label}</span></td>${render.marketCells(item, priceTime)}
      <td><div class="score-stack"><span>${number(row.score)}</span><span>${scoreDetail}</span></div></td>
      <td class="reason-cell"><div class="reason-stack"><span class="reason-tag">${render.escapeHtml(reason)}</span>
      <span class="review-status">风险复核：—</span></div></td></tr>`;
  }

  function table(title, rows, emptyMessage) {
    const render = window.TraderRender;
    const board = active.board;
    const scoreLabel = board === "v6" ? "融合分 / 本地评分" : "模型分 / 目标权重";
    const definition = render.currentTable(null, scoreLabel);
    const body = rows.length ? rows.map(row => researchRow(row, board)).join("")
      : `<tr><td class="table-state" colspan="11">${render.escapeHtml(emptyMessage)}</td></tr>`;
    const grid = element("table");
    grid.setAttribute("aria-label", title);
    grid.innerHTML = `<colgroup>${definition.columns}</colgroup><thead>${definition.head}</thead><tbody>${body}</tbody>`;
    return grid;
  }

  function ranked(section, title, board) {
    notes.append(element("p", "观察时间 " + stamp(board.observed_at) + " · 共同候选 "
      + board.common_count + " / " + board.population_count + " 只"));
    for (const row of board.seats) {
      notes.append(element("p", row.code + " · 分位（本地 / V1 / V2 / V3） "
        + [row.local_percentile, row.v1_percentile, row.v2_percentile, row.v3_percentile].map(number).join(" / ")));
    }
    section.append(table(title, board.seats, "本轮没有符合条件的席位。"));
  }

  function portfolio(section, title, board) {
    notes.append(element("p", "数据时间 " + stamp(board.observed_at) + " · 生成时间 " + stamp(board.generated_at)
      + " · " + board.universe_size + " 只股票" + (board.previous_date ? " · 上期 " + board.previous_date : "")));
    section.append(table(title, board.positions, "本期组合为空。"));
    if (board.exits.length) {
      const exits = board.exits.map(row => row.code + "（" + (reasons.get(row.reason) || "待核实") + "）");
      notes.append(element("p", "本期移出 " + exits.join("、"), "research-exits"));
    }
  }

  function boardSection(title, board, render) {
    const section = element("section");
    const stale = board.status === "stale";
    const available = stale || board.status === "live" || board.status === "closed";
    const phase = stale ? "已过期" : available ? (board.status === "live" ? "盘中" : "收盘") : "";
    summaryDate.textContent = board.trade_date || "—";
    summaryStatus.textContent = phase || notices.get(board.status) || board.status;
    if (stale) section.append(element("p", "保留本日最近有效结果 · " + (notices.get(board.failure) || board.failure)));
    if (available) render(section, title, board);
    else section.append(table(title, [], notices.get(board.status) || "当前不可用 · " + board.status));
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
      const current = JSON.stringify(boards[board]);
      if (current !== signature) {
        resetNotes();
        results.replaceChildren(boardSection(title, boards[board], board === "v6" ? ranked : portfolio));
        signature = current;
      }
    } catch {
      if (controller !== request || !visible()) return;
      signature = "";
      resetNotes();
      summaryDate.textContent = "—";
      summaryStatus.textContent = "暂时无法读取";
      results.replaceChildren(table(title, [], "暂时无法读取研究榜单，稍后自动重试。"));
    } finally {
      if (request === controller) {
        request = null;
        if (visible()) timer = window.setTimeout(refresh, 30000);
      }
    }
  }

  function stop() {
    window.clearTimeout(timer);
    request?.abort();
    request = null;
    signature = "";
    results.textContent = "";
  }

  function restart() {
    stop();
    resetNotes();
    if (visible()) {
      active.session = session();
      summaryDate.textContent = "—";
      summaryStatus.textContent = "读取中";
      results.replaceChildren(table(active.title, [], "正在读取研究榜单…"));
      refresh();
    }
  }

  function resetNotes() {
    notes.textContent = !active ? "" : active.board === "v6"
      ? "融合榜按共同候选内的加权分位排名，分位以 100 为最高。"
      : "两种策略共用当天的日频模拟组合，目标权重按入选席位等权分配。";
  }

  function sync({ strategy, researchBoard: board }, readOptions) {
    if (board ? active?.strategy === strategy && active.board === board && active.session === session() : !active) return;
    const label = strategy === "tomorrow" ? "明天" : "D25";
    const title = board === "v6" ? "V6 · " + label + "融合排名" : "V8 · M²-Alpha M-2-M 日频组合";
    active = board ? { strategy, board, readOptions, title, session: session() } : null;
    panel.hidden = !active;
    summary.hidden = !active;
    summaryTitle.textContent = active ? title : "";
    results.hidden = !active;
    scope.textContent = active ? title + "说明" : "";
    restart();
  }

  document.addEventListener("visibilitychange", restart);
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", event => { if (event.persisted) restart(); });
  window.TraderResearchBoards = Object.freeze({ sync, refresh: restart });
})();
