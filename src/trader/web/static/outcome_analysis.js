(function () {
  "use strict";

  const panel = document.getElementById("outcome-analysis");
  const scope = document.getElementById("outcome-scope");
  const results = document.getElementById("outcome-results");
  const refreshMs = 30000;
  let active = null;
  let request = null;
  let timer;
  let signature = "";

  function element(tag, value, className) {
    const node = document.createElement(tag);
    node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function metric(list, label, value, note = "", style = "") {
    const cell = document.createElement("div");
    const amount = element("dd", value, style);
    if (note) amount.append(element("small", " " + note));
    cell.append(element("dt", label), amount);
    list.append(cell);
    return cell;
  }

  function percent(value) {
    return value === null ? "—" : value.toFixed(2) + "%";
  }

  function change(list, label, value) {
    metric(list, label, percent(value), "", value < 0 ? "outcome-negative" : value > 0 ? "outcome-positive" : "");
  }

  function rate(list, label, value, count, total) {
    metric(list, label, percent(value), total ? `${count}/${total}` : "");
  }

  function bestAlgorithm(list, row, scope, analysis) {
    const label = "收益最佳算法";
    if (row?.priced_count && analysis.comparison_status !== "ready") {
      const pending = analysis.comparison_status === "pending";
      metric(list, label, pending ? "汇总中" : "—").title = pending ? "正在汇总其他档位" : "四档数据暂不可用";
      return;
    }
    const leader = row?.priced_count && analysis.return_leaders.find(item =>
      item.prediction_target === row.prediction_target && item.scope === scope);
    if (!leader) {
      metric(list, label, "—").title = "四档暂无共同的已结有价样本";
      return;
    }
    const profiles = leader.profiles.map(profile => profile.toUpperCase()).join("、");
    const value = leader.mean_return_pct;
    const gain = (value > 0 ? "+" : "") + percent(value);
    const style = value < 0 ? "outcome-negative" : value > 0 ? "outcome-positive" : "";
    const cell = metric(list, label, `${profiles} ${gain}`, "", style);
    cell.title = `四档共同有价的 ${leader.freeze_dates.length} 个荐股日 · ${leader.freeze_dates.join("、")}`;
  }

  function tierMetrics(row, scope, analysis, coverage) {
    const list = document.createElement("dl");
    const name = { previous: "昨日分析", selected: "全部入选", recommend: "其中可执行" }[scope];
    const tier = metric(list, name, coverage ?? `${row.sample_count} 席 · ${row.settled_dates.length} 日有结算`);
    tier.className = "outcome-tier";
    tier.title = coverage ?? row.settled_dates.join("、");
    metric(list, "已结算 / 未结算", row ? `${row.complete_count} / ${row.pending_count}` : "—");
    rate(list, "命中率", row?.hit_rate_pct ?? null, row?.hit_count, row?.complete_count);
    metric(list, "已结有价 / 缺价", row ? `${row.priced_count} / ${row.unpriced_count}` : "—");
    change(list, "平均涨跌幅", row?.mean_return_pct ?? null);
    change(list, "最差涨跌幅", row?.worst_return_pct ?? null);
    rate(list, "上涨比例", row?.rise_rate_pct ?? null, row?.rise_count, row?.priced_count);
    bestAlgorithm(list, row, scope, analysis);
    rate(list, "大跌比例", row?.drop_5_rate_pct ?? null, row?.drop_5_count, row?.priced_count);
    return list;
  }

  function renderRows(analysis) {
    const { outcome_summaries: rows, strategy, previous_trade_date: previousDate, previous_selected: previous } = analysis;
    const groups = new Map();
    for (const row of rows) {
      const identity = row.prediction_target;
      if (!identity || row.target?.identity !== identity || row.target.strategy !== strategy
        || !Number.isInteger(row.target.threshold_bps) || !row.freeze_dates?.length
        || !["selected", "recommend"].includes(row.tier)) throw new Error("invalid outcome identity");
      if (!groups.has(identity)) groups.set(identity, new Map());
      const group = groups.get(identity);
      if (group.has(row.tier)) throw new Error("duplicate outcome tier");
      group.set(row.tier, row);
    }
    if (previous !== null && (!previousDate || previous.tier !== "selected"
      || previous.freeze_dates.length !== 1 || previous.freeze_dates[0] !== previousDate
      || previous.target.strategy !== strategy || previous.target.identity !== previous.prediction_target
      || !groups.get(previous.prediction_target)?.get("selected")?.freeze_dates.includes(previousDate))) {
      throw new Error("invalid previous outcome");
    }
    const sections = [];
    for (const [identity, group] of groups) {
      const selected = group.get("selected");
      const recommended = group.get("recommend");
      const days = selected.freeze_dates;
      const range = days.length === 1 ? days[0] : `${days.at(-1)} 至 ${days[0]}`;
      const period = strategy === "tomorrow" ? "次日可比收盘涨幅" : "T+2 至 T+5 可比收盘平均涨幅";
      const heading = element("h3", `${period} ≥ ${selected.target.threshold_bps / 100}%`);
      heading.title = identity;
      const dates = element("small", `${range} · ${days.length} 个冻结日`);
      dates.title = days.join("、");
      heading.append(dates);
      const section = document.createElement("section");
      section.append(heading);
      if (previous?.prediction_target === identity || (!previous && !sections.length)) {
        const coverage = previous ? `${previousDate} · ${previous.sample_count} 席`
          : previousDate ? `${previousDate} · 无正式荐股` : "交易日历暂不可用";
        section.append(tierMetrics(previous, "previous", analysis, coverage));
      }
      section.append(tierMetrics(selected, "selected", analysis), tierMetrics(recommended, "recommend", analysis));
      sections.push(section);
    }
    results.replaceChildren(...sections);
    if (!sections.length) results.textContent = "近期没有带达标目标的正式冻结记录。";
  }

  function visible() {
    return active && panel.open && document.visibilityState !== "hidden";
  }

  async function refresh(retryMs = 1000) {
    if (!visible() || request) return;
    const { strategy, profile, readOptions } = active;
    const controller = new AbortController();
    request = controller;
    let pending = false;
    try {
      const url = `/api/freezes/${strategy}/outcomes?profile=${encodeURIComponent(profile)}`;
      const response = await fetch(url, readOptions(controller));
      const body = await response.json();
      if (request !== controller || !visible()) return;
      pending = response.status === 503 && body.error?.code === "outcome_summary_pending";
      if (!response.ok || body.scoring_profile !== profile || body.strategy !== strategy
        || !Array.isArray(body.outcome_summaries) || !Array.isArray(body.return_leaders)
        || !["ready", "pending", "unavailable"].includes(body.comparison_status)) throw new Error("outcomes unavailable");
      const current = JSON.stringify(body);
      if (current !== signature) renderRows(body);
      signature = current;
      pending = body.comparison_status === "pending";
    } catch {
      if (request !== controller || !visible()) return;
      signature = "";
      results.textContent = pending ? "正在汇总正式结算，稍后自动更新。" : "暂时无法核实结算统计，稍后自动重试。";
    } finally {
      if (request === controller) {
        request = null;
        if (visible()) {
          const next = pending ? Math.min(retryMs * 2, refreshMs) : 1000;
          timer = window.setTimeout(() => refresh(next), pending ? retryMs : refreshMs);
        }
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
    if (visible()) {
      results.textContent = "正在读取正式结算…";
      refresh();
    }
  }

  function sync({ strategy, profile, source, releaseMismatch }, readOptions) {
    const enabled = source !== "gpt" && !releaseMismatch && profile && (strategy === "tomorrow" || strategy === "d25");
    if (enabled && active?.strategy === strategy && active.profile === profile) return;
    if (!enabled && !active) return;
    active = enabled ? { strategy, profile, readOptions } : null;
    panel.hidden = !active;
    const label = strategy === "tomorrow" ? "明天" : "D25";
    scope.textContent = active ? `${label} · ${profile.toUpperCase()} · 最近 31 个正式冻结日` : "";
    restart();
  }

  panel.addEventListener("toggle", restart);
  document.addEventListener("visibilitychange", restart);
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", (event) => { if (event.persisted) restart(); });
  window.TraderOutcomeAnalysis = Object.freeze({ sync });
})();
