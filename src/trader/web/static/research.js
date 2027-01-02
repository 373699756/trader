(function () {
  "use strict";

  const reasons = Object.freeze({
    no_original: "今日未出榜",
    market_incomplete: "市场行情覆盖不全",
    coverage_not_authorized: "全市场请求额度或权限不足",
    scan_incomplete: "全市场初筛未完成",
    selection_limits_changed: "初筛和终选的批量或席位上限不一致",
    duplicate_selection: "终选股票重复",
    outside_selection_input: "终选股票不在候选范围",
    unverified_source: "终选依据未通过核验",
    invalid_rank: "终选名次无效",
    invalid_selection_size: "终选席位数不符合限制",
    board_limit: "同一板块入选数量超限",
    wrong_target: "终选策略不匹配",
    late_selection: "终选超过截止时间",
    no_candidates: "终选缺少可核实候选",
    evidence_unavailable: "原榜依据不足",
    journal_unavailable: "原件暂不可读",
    outside_scan_window: "已错过初筛时段",
    outside_final_window: "已错过终选时段",
    coverage_incomplete: "覆盖不全",
    selection_unavailable: "选股结果未通过核验",
  });

  function create({ dom, state, hotspots, readOptions, selection, closeDrawer, openDrawer, closeCalendar, updateSource, updateHistoryWatch }) {
    const panel = document.getElementById("research-current");
    const tab = document.querySelector('[data-source="gpt"]');
    const table = panel.querySelector("tbody");
    const render = window.TraderRender;
    const local = () => state.source !== "gpt";
    let target = "tomorrow";
    let day = "";
    let request = null;
    let latest = null;
    let etag = "";
    let failed = false;
    let detail = null;

    function node(tag, text, className = "") {
      const element = document.createElement(tag);
      element.textContent = text;
      element.className = className;
      return element;
    }

    function clearDetail(restoreFocus) {
      if (restoreFocus && detail) {
        Array.from(table.rows).find(row => row.dataset.code === detail.code)?.focus({ preventScroll: true });
      }
      detail = null;
    }

    function showDetail(item, board) {
      const quote = item.quote;
      dom.drawerTitle.textContent = item.name + " · GPT 独立选股";
      dom.drawerCode.textContent = item.code + " · " + render.formatDateTime(board.published_at);
      const section = node("section", "", "research-detail");
      section.append(
        node("h3", "入选依据"), node("p", item.reason),
        node("h3", "原榜风险提示"), node("p", item.risk),
        node("p", "原榜价格 " + render.number(item.original_price, 2) + " · " + render.formatTime(item.original_time)),
      );
      const link = hotspots?.source("查看原件", item.source_url);
      if (link) section.append(link);
      if (item.unverified_st || quote.unverified_st) section.append(node("p", "曾 ST 状态未核实"));
      const price = quote.status === "missing" ? "尚无可核实的当日报价"
        : (failed || quote.status === "stale" ? "最近报价已过期 " : "最新价 ")
          + render.number(quote.price, 2) + " · " + render.formatTime(quote.source_time);
      section.append(node("h3", "当前行情"), node("p", price));
      dom.drawerContent.replaceChildren(section);
    }

    function inspect(event) {
      if (local() || (event.type === "keydown" && !["Enter", " "].includes(event.key))) return;
      const row = event.target.closest("tr[data-code]");
      const board = latest?.boards[target];
      const item = board?.items.find(entry => entry.code === row?.dataset.code);
      if (!item || row.dataset.publication !== board.publication_id) return;
      event.preventDefault();
      closeDrawer();
      detail = { code: item.code, publication: board.publication_id };
      showDetail(item, board);
      openDrawer();
    }
    table.addEventListener("click", inspect);
    table.addEventListener("keydown", inspect);

    function stockRow(item, board) {
      const row = document.createElement("tr");
      row.tabIndex = 0;
      row.dataset.code = item.code;
      row.dataset.publication = board.publication_id;
      const quote = item.quote;
      const freshness = failed && quote.status !== "missing" ? "stale" : quote.status;
      const badge = node("td", freshness === "missing" ? "缺价" : freshness === "stale" ? "过期" : "入选");
      badge.dataset.status = freshness;
      row.append(node("td", String(item.rank)), badge);
      const market = { ...quote, code: item.code, name: item.name, board: item.board };
      row.insertAdjacentHTML("beforeend", render.marketCells(market, "", quote.source, render.formatTime(quote.source_time)));
      const score = node("td", "独立选股");
      if (item.unverified_st || quote.unverified_st) score.append(node("span", "曾 ST 状态未核实", "stock-code"));
      const reason = node("td", "", "research-reason");
      reason.append(node("span", item.reason), node("span", "风险 · " + item.risk));
      row.append(score, reason);
      return row;
    }

    function showStatus() {
      if (local()) return;
      const board = latest?.boards[target];
      const published = board?.status === "published";
      const items = published ? board.items : [];
      const missing = items.filter(item => item.quote.status === "missing").length;
      const stale = items.filter(item => item.quote.status !== "missing" && (failed || item.quote.status === "stale")).length;
      const quote = items.map(item => item.quote).filter(item => item.status !== "missing" && item.source_time)
        .sort((a, b) => Date.parse(b.source_time) - Date.parse(a.source_time))[0];
      const message = failed ? "当前原榜暂不可读" : !board ? "正在读取当日原榜"
        : board.status === "missing" ? reasons.no_original : reasons[board.reason] || reasons.selection_unavailable;
      const coverage = board?.coverage;
      const label = target === "tomorrow" ? "明天" : "D25";
      dom.strategyDescription.textContent = (target === "tomorrow" ? "面向 T+1" : "面向 T+2 至 T+5") + " · GPT 当日原榜";
      dom.inputQualityStrategy.textContent = label + " · GPT";
      dom.quoteSource.textContent = quote ? render.sourceLabel(quote.source) : "行情待确认";
      dom.quoteTime.dateTime = quote?.source_time || "";
      dom.quoteFreshness.dataset.quoteStatus = failed || quote?.status === "stale" ? "retained" : "";
      window.TraderStatusView.updateQuoteAge(dom);
      dom.inputQualityScoreTime.textContent = published ? render.formatTime(board.published_at) + " 原榜" : message;
      dom.funnelMeta.textContent = published
        ? `全市场 ${coverage.total} · 已覆盖合格股 ${coverage.covered} / ${coverage.eligible} · 入选 ${items.length}`
        : "等待当日选股结果";
      dom.inputQualityStatus.textContent = !published ? "等待原榜" : failed ? "刷新失败" : missing || stale ? "部分行情不可用" : "行情已更新";
      dom.inputQualityMeta.textContent = published ? `当前 ${items.length - missing - stale} · 过期 ${stale} · 缺价 ${missing}` : message;
      dom.sixSeatStatus.textContent = published ? `${items.length} / 6 只` : "待选股";
      dom.sixSeatMeta.textContent = published
        ? "GPT 独立选股 · " + (board.news_status === "current" ? "已参考新闻" : "选股时无可靠新闻") : "GPT · " + label;
      dom.publicationStatus.textContent = published ? failed ? "保留上次原榜" : "当日原榜已发布" : message;
      dom.publicationStatus.title = dom.publicationStatus.textContent;
      dom.publicationMeta.className = "";
      dom.publicationMeta.title = "";
      dom.publicationMeta.textContent = published ? render.formatDateTime(board.published_at) + " · 未冻结" : day;
      return message;
    }

    function paint() {
      if (local()) return;
      const board = latest?.boards[target];
      const definition = render.tableDefinition({ strategy: target });
      panel.querySelector("colgroup").innerHTML = definition.columns;
      panel.querySelector("thead").innerHTML = definition.head;
      panel.querySelectorAll("th")[9].textContent = "评分 / 概率";
      const message = showStatus();
      if (board?.status !== "published") {
        const row = node("tr", "");
        const cell = node("td", message, "table-state");
        cell.colSpan = 11;
        row.append(cell);
        table.replaceChildren(row);
        if (detail) closeDrawer();
        return;
      }
      table.replaceChildren(...board.items.map(item => stockRow(item, board)));
      if (detail) {
        const item = board.items.find(entry => entry.code === detail.code);
        if (item && board.publication_id === detail.publication) showDetail(item, board);
        else closeDrawer();
      }
    }

    function annotate() {
      dom.tableBody.querySelectorAll(".research-hint").forEach(element => element.remove());
      dom.drawerContent.querySelectorAll(".research-hint").forEach(element => element.remove());
      const payload = state.payload;
      if (!local() || !payload || payload.historical || state.date || payload.frozen || failed
          || latest?.trade_date !== payload.trade_date || !payload.snapshot_id || payload.scoring_profile !== state.profile) return;
      for (const hint of latest?.reviews || []) {
        if (hint.status !== "pending_verification" || hint.profile !== state.profile
            || hint.strategy !== payload.strategy || hint.snapshot !== payload.snapshot_id
            || !payload.items?.some(item => item.selected && item.rank === hint.rank && item.code === hint.code)) continue;
        const row = Array.from(dom.tableBody.rows).find(entry => entry.dataset.code === hint.code);
        const badge = node("span", "GPT 待核", "research-hint");
        badge.title = hint.summary;
        row?.querySelector(".reason-stack")?.append(badge);
        if (state.selectedCode === hint.code) {
          const text = node("section", "GPT 待核 · " + render.formatTime(hint.observed_at), "research-hint");
          text.append(node("p", hint.summary));
          const link = hotspots?.source("查看依据", hint.source_url);
          if (link) text.append(link);
          else if (hint.risk_code) text.append(node("p", "本地风险 · " + render.pipelineReasonLabel(hint.risk_code)));
          dom.drawerContent.append(text);
        }
      }
    }

    function clearPreviousDay() {
      const next = selection.shanghaiDate();
      if (next === day) return;
      request?.abort();
      request = null;
      etag = "";
      day = next;
      latest = null;
      failed = false;
      paint();
      annotate();
    }

    function validBoard(board) {
      if (!Array.isArray(board?.items)) return false;
      if (board.status !== "published") return ["unavailable", "missing"].includes(board.status) && !board.items.length;
      return board.published_at?.startsWith(day + "T") && board.publication_id && board.coverage
        && board.items.length <= 6 && new Set(board.items.map(item => item.code)).size === board.items.length
        && board.items.every((item, index) => item.rank === index + 1 && /^\d{6}$/.test(item.code)
          && ["current", "missing", "stale"].includes(item.quote?.status));
    }

    async function refresh(force = false) {
      clearPreviousDay();
      if (state.releaseMismatch || document.visibilityState === "hidden"
          || (local() && (state.date || state.strategy === "long")) || (request && !force)) return;
      request?.abort();
      const controller = new AbortController();
      request = controller;
      try {
        const headers = etag ? { "If-None-Match": etag } : {};
        const response = await fetch("/api/research/current", { ...readOptions(controller), headers });
        const body = response.status === 304 ? null : await response.json();
        clearPreviousDay();
        if (request !== controller) return;
        if (response.status === 304) {
          if (!failed) return;
        } else {
          if (!response.ok || body?.source !== "gpt" || body.trade_date !== day || !Array.isArray(body.reviews)
              || !validBoard(body.boards?.tomorrow) || !validBoard(body.boards?.d25)) throw new Error("invalid research");
          latest = body;
          etag = response.headers.get("ETag") || "";
        }
        failed = false;
      } catch (_error) {
        if (request !== controller) return;
        failed = true;
      } finally {
        if (request === controller) request = null;
      }
      paint();
      annotate();
    }

    function visibility() {
      if (tab) tab.hidden = state.strategy === "long";
      if (!local()) return;
      if (state.date || state.strategy === "long") {
        request?.abort();
        request = null;
      } else refresh();
      annotate();
    }

    function setTabs() {
      for (const button of document.querySelectorAll(".strategy-tab, .profile-tab")) {
        const selected = button.dataset.strategy
          ? button.dataset.strategy === (local() ? state.strategy : target)
          : local() ? button.dataset.profile === state.profile : button === tab;
        button.classList.toggle("is-active", selected);
        button.setAttribute("aria-selected", String(selected));
      }
    }

    function changeSource(source) {
      request?.abort();
      request = null;
      closeCalendar();
      closeDrawer();
      state.source = source;
      updateHistoryWatch();
      document.body.classList.toggle("is-research", !local());
      panel.hidden = local();
      setTabs();
      hotspots?.visibility();
      updateSource();
      annotate();
    }

    function enter() {
      if (!local() || state.releaseMismatch || state.strategy === "long") return;
      target = state.strategy;
      changeSource("gpt");
      paint();
      refresh(true);
    }

    function leave() {
      if (local()) return;
      changeSource("local");
    }

    function switchStrategy(strategy) {
      if (local()) return false;
      if (strategy === "long") {
        leave();
        return false;
      }
      closeDrawer();
      target = strategy;
      setTabs();
      paint();
      refresh();
      return true;
    }

    return { enter, leave, switchStrategy, refresh, clearPreviousDay, clearDetail, annotate, visibility, showStatus };
  }

  window.TraderResearch = Object.freeze({ create });
})();
