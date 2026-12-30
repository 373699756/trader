(function () {
  "use strict";

  const staticData = window.TraderLongWatchlistData || { items: [], groups: [] };
  const categories = ["chokepoint", "future_growth", "low_price_potential"];
  const scopeLabels = Object.freeze({
    chokepoint: "卡脖子行业",
    future_growth: "高成长赛道",
    low_price_potential: "低价潜力股",
  });
  const reviewLabels = Object.freeze({ all: "全部", pass: "符合", pending: "待核", fail: "不符合" });
  const reviewTags = ["增长延续", "经营现金流改善", "负债率下降", "估值低于同业"];

  // Read the published verdict. A bundled watchlist has no verified financial evidence.
  function reviewFor(item) {
    const review = item.long_review;
    const known = review && typeof review.status === "string" &&
      review.status !== "all" && Object.hasOwn(reviewLabels, review.status);
    const status = known ? review.status : "pending";
    const tags = status === "pass" && Array.isArray(review.tags) ? reviewTags.filter(tag => review.tags.includes(tag)) : [];
    const reasons = known && Array.isArray(review.reasons)
      ? review.reasons.filter(reason => typeof reason === "string" && reason.trim()) : [];
    if (!reasons.length && status === "pending") reasons.push("尚无可用的财务复核结果");
    return { status, label: reviewLabels[status], tags, reasons, evidence: known ? review : null };
  }

  function bindReviewFilters(panel, state, redraw) {
    const statuses = Object.entries(reviewLabels).map(([key, label]) =>
      `<button type="button" data-status="${key}">${label} <b></b></button>`);
    const tags = reviewTags.map(tag => `<button type="button" data-tag="${tag}">${tag}</button>`);
    panel.innerHTML = `<div role="group" aria-label="复核结果">${statuses.join("")}</div>
      <div role="group" aria-label="同时满足所选跟踪标签"><small>同时满足</small>${tags.join("")}</div>
      <button type="button" data-clear>清空筛选</button>`;
    panel.addEventListener("click", event => {
      const button = event.target.closest("button");
      if (!button || state.longScope !== "low_price_potential") return;
      const { status, tag } = button.dataset;
      if (status) state.longReview.status = status;
      else if (tag) {
        const selected = state.longReview.tags;
        state.longReview.tags = selected.includes(tag) ? selected.filter(value => value !== tag) : [...selected, tag];
      } else state.longReview = { status: "all", tags: [] };
      redraw();
    });
  }

  function matchesTags(review, filter) {
    return filter.tags.every(tag => review.tags.includes(tag));
  }

  function renderReviewFilters(panel, items, filter) {
    const counts = { all: 0, pass: 0, pending: 0, fail: 0 };
    for (const item of items) {
      const review = reviewFor(item);
      if (!matchesTags(review, filter)) continue;
      counts.all++;
      counts[review.status]++;
    }
    panel.querySelectorAll("button[data-status]").forEach(button => {
      const status = button.dataset.status;
      button.setAttribute("aria-pressed", filter.status === status ? "true" : "false");
      button.querySelector("b").textContent = String(counts[status]);
    });
    panel.querySelectorAll("button[data-tag]").forEach(button => {
      button.setAttribute("aria-pressed", filter.tags.includes(button.dataset.tag) ? "true" : "false");
    });
    panel.querySelector("button[data-clear]").disabled = filter.status === "all" && !filter.tags.length;
    return counts[filter.status];
  }

  function scopeLabel(scope) {
    return scopeLabels[scope] || scopeLabels.chokepoint;
  }

  function staticFallbackPayload(reason) {
    return {
      status: staticData.items.length ? "ready" : "not_ready",
      strategy: "long",
      trade_date: null,
      current_trade_date: null,
      historical: false,
      view: "current",
      score_status: "not_applicable",
      freeze_version: null,
      published_at: null,
      phase: "current",
      frozen: false,
      degraded_reasons: [],
      read_reasons: [reason || "long_current_unavailable"],
      snapshot_id: `long-watchlist:${staticData.watchlist_version || "static"}`,
      strategy_version: staticData.watchlist_version,
      stale: true,
      long_groups: staticData.groups,
      items: staticData.items.map((item, index) => ({
        rank: index + 1,
        code: item.code,
        name: item.name,
        industry: item.industry,
        price: null,
        pct_change: null,
        turnover_rate: null,
        amount: null,
        market_cap: null,
        source: "long_watchlist",
        source_time: null,
        quote_status: "missing",
        selection_date: item.selected_on || null,
        selection_price: item.selection_price,
        selection_to_now_pct: null,
        action: "observe",
        action_reason: "fixed_long_watchlist",
        setup_type: "none",
        downside: null,
        scores: { local_score: 0, deepseek_score: null, deepseek_risk_penalty: 0, final_score: 0 },
        risks: [],
        review: null,
      })),
    };
  }

  function normalized(payload, category) {
    if (!payload || payload.strategy !== "long" || !Array.isArray(payload.long_groups)) return [];
    return payload.long_groups
      .filter((group) => group && group.category === category && typeof group.name === "string")
      .map((group) => {
        const sourceSection = sourceSectionKey(group.source_section);
        return {
          key: `${sourceSection}:${group.name}`,
          name: group.name,
          category: group.category,
          source_section: sourceSection,
          sections: normalizedSections(group, sourceSection),
          codes: Array.isArray(group.codes) ? group.codes.filter((code) => typeof code === "string" && code) : [],
          count: Number.isInteger(group.count) ? group.count : 0,
        };
      })
      .filter((group) => group.codes.length > 0);
  }

  function renderBar(dom, state, payload) {
    if (!dom.longSidebar) return;
    const isLong = payload && payload.strategy === "long";
    if (dom.longReviewFilters) dom.longReviewFilters.hidden = !isLong || state.longScope !== "low_price_potential";
    dom.longSidebar.hidden = !isLong;
    if (dom.longStockHeader) dom.longStockHeader.hidden = !isLong;
    if (!isLong) return;
    const scope = categories.includes(state.longScope) ? state.longScope : "chokepoint";
    state.longScope = scope;
    if (dom.longTitle) dom.longTitle.textContent = scopeLabel(scope);
    dom.longScopeTabs.querySelectorAll("button[data-scope]").forEach((button) => {
      const isSelected = button.dataset.scope === scope;
      button.classList.toggle("is-active", isSelected);
      button.setAttribute("aria-selected", isSelected ? "true" : "false");
    });
    const scopedGroups = groupOptions(payload, scope);
    if (!scopedGroups.some((group) => group.key === state.longGroup || group.name === state.longGroup)) {
      state.longGroup = scopedGroups[0] ? scopedGroups[0].key : "";
    } else if (scopedGroups.some((group) => group.name === state.longGroup)) {
      const namedGroup = scopedGroups.find((group) => group.name === state.longGroup);
      state.longGroup = namedGroup ? namedGroup.key : state.longGroup;
    }
    dom.longIndustryTabs.innerHTML = scopedGroups
      .map((group) => industryButton(group, state.longGroup, payload.items))
      .join("");
    const count = scopedGroups.filter(group => group.key !== "all").length;
    if (dom.longMeta) dom.longMeta.textContent = `${count} 个分组`;
    const selectedGroup = scopedGroups.find((group) => group.key === state.longGroup);
    let context = selectedGroup ? selectedGroup.name : scopeLabel(scope);
    if (dom.longReviewFilters && !dom.longReviewFilters.hidden) {
      const items = visibleRecommendations(payload, payload.items, scope, state.longGroup);
      const shown = renderReviewFilters(dom.longReviewFilters, items, state.longReview);
      context += ` · 显示 ${shown} / ${items.length} 只`;
    }
    if (dom.longStockContext) dom.longStockContext.textContent = context;
  }

  function groupOptions(payload, category) {
    const groups = normalized(payload, category);
    if (category !== "low_price_potential" || !groups.length) return groups;
    const codes = groups.flatMap(group => group.codes);
    return [{ key: "all", name: "全部低价股", codes, sections: [] }, ...groups];
  }

  function groupAveragePct(group, items) {
    const codes = Array.isArray(group && group.codes) ? group.codes : [];
    const byCode = new Map(
      (Array.isArray(items) ? items : [])
        .filter((item) => item && typeof item.code === "string")
        .map((item) => [item.code, item]),
    );
    let sum = 0;
    let validCount = 0;
    codes.forEach((code) => {
      const item = byCode.get(code);
      const value = item && item.pct_change;
      if (value === null || value === undefined || (typeof value === "string" && value.trim() === "")) return;
      const parsed = Number(value);
      if (!Number.isFinite(parsed)) return;
      sum += parsed;
      validCount += 1;
    });
    return {
      average: validCount > 0 ? sum / validCount : null,
      validCount,
      totalCount: codes.length,
    };
  }

  function industryButton(group, selectedGroup, items) {
    const isSelected = group.key === selectedGroup;
    const name = window.TraderRender.escapeHtml(group.name);
    const key = window.TraderRender.escapeHtml(group.key);
    const average = groupAveragePct(group, items);
    const change = average.average === null
      ? { text: "--", className: "is-unavailable" }
      : window.TraderRender.pct(average.average);
    const changeText = window.TraderRender.escapeHtml(change.text);
    const averageClass = `long-industry-average${change.className ? ` ${change.className}` : ""}`;
    const description = window.TraderRender.escapeHtml(
      `${group.name}，平均涨跌幅 ${change.text}，有效行情 ${average.validCount}/${average.totalCount} 只`,
    );
    const className = `long-industry-tab${isSelected ? " is-active" : ""}`;
    return `<button class="${className}" type="button" role="tab" aria-label="${description}" title="${description}" aria-selected="${isSelected ? "true" : "false"}" data-group="${key}"><span class="long-industry-label"><span class="long-industry-name">${name}</span><em class="${averageClass}">${changeText}</em></span><b>${group.codes.length} 只</b></button>`;
  }

  function visibleRecommendations(payload, recommendations, scope, groupName, reviewFilter) {
    if (!payload || payload.strategy !== "long") return recommendations;
    const category = categories.includes(scope) ? scope : "chokepoint";
    const groups = groupOptions(payload, category);
    const group =
      groups.find((candidate) => candidate.key === groupName) ||
      groups.find((candidate) => candidate.name === groupName) ||
      groups[0];
    if (!group) return [];
    const byCode = new Map(recommendations.map((item) => [item.code, item]));
    const sectionByCode = groupSectionByCode(group);
    const sectioned = group.sections.length > 1;
    let previousSection = "";
    return group.codes
      .map((code) => {
        const item = byCode.get(code);
        if (!item) return null;
        if (category === "low_price_potential" && reviewFilter) {
          const review = reviewFor(item);
          if (reviewFilter.status !== "all" && reviewFilter.status !== review.status) return null;
          if (!matchesTags(review, reviewFilter)) return null;
        }
        if (!sectioned) return item;
        const section = sectionByCode.get(code) || group.source_section;
        const divider = Boolean(previousSection && section !== previousSection);
        previousSection = section;
        return { ...item, long_section: section, long_section_divider: divider };
      })
      .filter(Boolean)
      .map((item, index) => ({ ...item, rank: index + 1 }));
  }

  function normalizedSections(group, fallbackSection) {
    const sections = Array.isArray(group.sections) ? group.sections : [];
    const normalized = sections
      .map((section) => ({
        source_section: sourceSectionKey(section && section.source_section),
        codes: Array.isArray(section && section.codes)
          ? section.codes.filter((code) => typeof code === "string" && code)
          : [],
      }))
      .filter((section) => section.codes.length > 0);
    return normalized.length ? normalized : [{ source_section: fallbackSection, codes: [] }];
  }

  function groupSectionByCode(group) {
    const byCode = new Map();
    group.sections.forEach((section) => {
      section.codes.forEach((code) => byCode.set(code, section.source_section));
    });
    return byCode;
  }

  function sourceSectionKey(value) {
    return value === "document_scan" ? "document_scan" : "current_leaders";
  }

  function emptyMessage(payload, scope, filter) {
    if (payload && payload.strategy === "long" && scope === "low_price_potential") {
      if (filter && (filter.status !== "all" || filter.tags.length)) return "没有符合当前筛选的股票，可清空筛选或切换行业";
      return "低价潜力股暂无可展示股票";
    }
    if (payload && payload.strategy === "long" && scope === "future_growth") {
      return "高成长赛道暂无可展示股票";
    }
    return "当前长期分组暂无可展示股票";
  }

  window.TraderLongGroups = Object.freeze({
    bindReviewFilters,
    emptyMessage,
    groupAveragePct,
    normalized,
    renderBar,
    reviewFor,
    scopeLabel,
    staticFallbackPayload,
    visibleRecommendations,
  });
})();
