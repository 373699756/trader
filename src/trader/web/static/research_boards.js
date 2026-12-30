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
  const rankingColumns = ["名次", "代码", "行业", "价格", "融合分", "本地分位", "V1 分位", "V2 分位", "V3 分位", "执行限制"];
  const portfolioColumns = ["模型排名", "代码", "行业", "收盘价", "模型分", "目标权重", "变动原因"];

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

  function table(title, columns, rows, emptyMessage) {
    const grid = element("table");
    grid.setAttribute("aria-label", title);
    const heading = element("thead");
    const header = element("tr");
    for (const label of columns) header.append(element("th", label));
    heading.append(header);
    const body = element("tbody");
    if (!rows.length) {
      const line = element("tr");
      const cell = element("td", emptyMessage, "table-state");
      cell.colSpan = columns.length;
      line.append(cell);
      body.append(line);
    }
    for (const row of rows) {
      const line = element("tr");
      for (const value of row) line.append(element("td", String(value)));
      if (["受限保留", "仅观察", "执行受限"].includes(row.at(-1))) line.className = "research-restricted";
      body.append(line);
    }
    grid.append(heading, body);
    return grid;
  }

  function ranked(section, title, board) {
    notes.append(element("p", "观察时间 " + stamp(board.observed_at) + " · 共同候选 "
      + board.common_count + " / " + board.population_count + " 只"));
    section.append(table(title, rankingColumns,
      board.seats.map(row => [
        row.rank, row.code, row.industry || "—", number(row.price), number(row.score),
        number(row.local_percentile), number(row.v1_percentile), number(row.v2_percentile), number(row.v3_percentile),
        row.disposition === "observe_only" ? "仅观察" : row.execution_gate ? "执行受限" : "—",
      ]), "本轮没有符合条件的席位。",
    ));
  }

  function portfolio(section, title, board) {
    notes.append(element("p", "数据时间 " + stamp(board.observed_at) + " · 生成时间 " + stamp(board.generated_at)
      + " · " + board.universe_size + " 只股票" + (board.previous_date ? " · 上期 " + board.previous_date : "")));
    section.append(table(title, portfolioColumns,
      board.positions.map(row => [
        row.rank || "—", row.code, row.industry, number(row.price), number(row.score),
        Number.isFinite(row.weight) ? number(row.weight * 100) + "%" : "—", reasons.get(row.reason) || "待核实",
      ]), "本期组合为空。",
    ));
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
    else section.append(table(title, active.board === "v6" ? rankingColumns : portfolioColumns,
      [], notices.get(board.status) || "当前不可用 · " + board.status));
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
      results.textContent = "暂时无法读取研究榜单，稍后自动重试。";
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
      results.textContent = "正在读取研究榜单…";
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
