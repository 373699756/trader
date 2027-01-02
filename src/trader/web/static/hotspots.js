(function () {
  "use strict";

  function create(panel, state, readOptions, today) {
    const domains = panel.dataset.domains.split(" ");
    const stamp = panel.querySelector("time");
    const content = panel.querySelector('[role="status"]');
    let day = "";
    let current = null;
    let etag = "";
    let pending = null;

    function source(label, value) {
      if (typeof value !== "string" || !/^https:\/\/[a-z0-9.-]+(?::443)?(?:\/[^\s\\]*)?$/i.test(value)) return null;
      if (!URL.canParse(value)) return null;
      const url = new URL(value);
      if (!domains.some(domain => url.hostname === domain || url.hostname.endsWith("." + domain))) return null;
      const anchor = document.createElement("a");
      anchor.textContent = label;
      anchor.href = url.href;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      return anchor;
    }

    function render(stale = false) {
      stamp.textContent = "";
      stamp.removeAttribute("datetime");
      panel.dataset.status = "unavailable";
      content.textContent = current?.reason === "news_context_unavailable"
        ? "热点分析未启用，尚未接入可核验的新闻来源"
        : "今日暂无可靠热点";
      if (!current || current.status === "unavailable") return;
      const rows = document.createElement("dl");
      function row(title, text) {
        const term = document.createElement("dt");
        term.textContent = title;
        const detail = document.createElement("dd");
        detail.textContent = text;
        rows.append(term, detail);
        return detail;
      }
      const themes = row("今日热点", "");
      themes.className = "hotspot-themes";
      const seen = new Set();
      for (const theme of current.themes) {
        const heading = source(theme.name, theme.source_url);
        if (!heading) continue;
        const group = document.createElement("span");
        group.append(heading);
        for (const stock of theme.stocks) {
          if (seen.size >= 2) break;
          if (!/^\d{6}$/.test(stock.code) || seen.has(stock.code)) continue;
          const related = source(stock.name + "（" + stock.code + "）", stock.source_url);
          if (related) {
            group.append(related);
            seen.add(stock.code);
          }
        }
        themes.append(group);
      }
      if (!themes.childElementCount) return;
      row("市场判断", current.judgment);
      row("风险提醒", current.risk);
      content.replaceChildren(rows);
      panel.dataset.status = stale ? "stale" : current.status;
      stamp.dateTime = current.updated_at;
      stamp.textContent = current.updated_at.slice(11, 16) + (panel.dataset.status === "stale" ? " 更新 · 已过期" : " 更新");
    }

    function clearPreviousDay() {
      const now = today();
      if (day === now) return;
      pending?.abort();
      pending = null;
      day = now;
      current = null;
      etag = "";
      render();
    }

    async function refresh(newPublication = false) {
      if (panel.hidden || document.visibilityState === "hidden") return;
      clearPreviousDay();
      if (pending && !newPublication) return;
      pending?.abort();
      const controller = new AbortController();
      pending = controller;
      try {
        const headers = etag ? { "If-None-Match": etag } : {};
        const response = await fetch("/api/research/hotspots", { ...readOptions(controller), headers });
        const payload = response.status === 304 ? null : await response.json();
        clearPreviousDay();
        if (pending !== controller) return;
        if (response.status === 304) {
          if (current && panel.dataset.status !== current.status) render();
          return;
        }
        if (!response.ok) throw new Error("hotspots unavailable");
        if (payload?.status === "unavailable") {
          current = { status: "unavailable", reason: payload.reason };
        } else {
          if (!["current", "stale"].includes(payload?.status)
            || !Array.isArray(payload.themes) || payload.themes.length > 6 || !payload.themes.length
            || !payload.themes.every(theme => typeof theme?.name === "string" && Array.isArray(theme.stocks)
              && theme.stocks.length <= 2 && theme.stocks.every(stock => typeof stock?.name === "string" && typeof stock.code === "string"))
            || typeof payload.judgment !== "string" || typeof payload.risk !== "string"
            || typeof payload.updated_at !== "string" || !payload.updated_at.startsWith(day + "T")
            || !payload.updated_at.endsWith("+08:00") || !Number.isFinite(Date.parse(payload.updated_at))) {
            throw new Error("invalid hotspot snapshot");
          }
          current = payload;
        }
        etag = response.headers.get("ETag") || "";
        render();
      } catch (_error) {
        if (pending === controller) {
          clearPreviousDay();
          render(true);
        }
      } finally {
        if (pending === controller) pending = null;
      }
    }

    function visibility() {
      const hidden = state.releaseMismatch || (state.source !== "gpt" && (Boolean(state.date) || state.strategy === "long"));
      if (hidden === panel.hidden) return;
      panel.hidden = hidden;
      if (hidden) {
        pending?.abort();
        pending = null;
      } else {
        refresh();
      }
    }

    return { visibility, refresh, clearPreviousDay, source };
  }

  window.TraderHotspots = Object.freeze({ create });
})();
