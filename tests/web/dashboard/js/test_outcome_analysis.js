"use strict";

const assert = require("node:assert/strict");

class Element {
  constructor() {
    this.listeners = {};
    this.children = [];
    this.text = "";
  }
  set textContent(value) { this.children = []; this.text = value; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(" "); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ""; this.children = nodes; }
  addEventListener(event, callback) { this.listeners[event] = callback; }
}

const panel = new Element();
const scope = new Element();
const results = new Element();
const nodes = { "outcome-analysis": panel, "outcome-scope": scope, "outcome-results": results };
const requests = [];
let timer = null;
global.window = Object.assign(new Element(), {
  setTimeout(callback, ms) { timer = { callback, ms }; return timer; },
  clearTimeout() { timer = null; },
});
global.document = Object.assign(new Element(), {
  visibilityState: "visible",
  getElementById: id => nodes[id],
  createElement: () => new Element(),
});
global.fetch = (url, options) => new Promise(resolve => requests.push({
  url, signal: options.signal,
  finish: (body, status = 200) => resolve({ ok: status === 200, status, json: async () => body }),
}));
require("../../../../src/trader/web/static/outcome_analysis.js");

function payload(strategy, profile, threshold = 500) {
  const identity = "frozen_" + threshold;
  const row = {
    target: { strategy, threshold_bps: threshold, identity }, prediction_target: identity,
    freeze_dates: ["2027-01-04", "2026-12-31"], settled_dates: ["2026-12-31"],
    sample_count: 4, complete_count: 3, pending_count: 1, hit_count: 1, hit_rate_pct: 100 / 3,
    priced_count: 2, unpriced_count: 1, mean_return_pct: 0, worst_return_pct: -5,
    rise_count: 1, rise_rate_pct: 50,
    decline_count: 1, decline_rate_pct: 50, drop_5_count: 1, drop_5_rate_pct: 50,
  };
  const empty = {
    ...row, tier: "recommend", settled_dates: [], sample_count: 1, complete_count: 0, hit_count: 0, hit_rate_pct: null,
    priced_count: 0, unpriced_count: 0, mean_return_pct: null, worst_return_pct: null,
    rise_count: 0, rise_rate_pct: null,
    decline_count: 0, decline_rate_pct: null, drop_5_count: 0, drop_5_rate_pct: null,
  };
  return {
    strategy, scoring_profile: profile, outcome_summaries: [empty, { ...row, tier: "selected" }],
    comparison_status: "ready",
    return_leaders: [{ scope: "selected", prediction_target: identity, profiles: ["v1", "v3"],
      mean_return_pct: -0.07545, freeze_dates: ["2026-12-31"] }],
    previous_trade_date: "2027-01-04",
    previous_selected: { ...empty, tier: "selected", freeze_dates: ["2027-01-04"] },
  };
}

const sync = (strategy, profile, releaseMismatch = false) => window.TraderOutcomeAnalysis.sync(
  { strategy, profile, releaseMismatch }, controller => ({ signal: controller.signal }),
);
const settled = () => new Promise(resolve => setImmediate(resolve));

async function run() {
  sync("tomorrow", "v2");
  assert.equal(panel.hidden, false);
  assert.equal(requests.length, 0);
  panel.open = true;
  panel.listeners.toggle();
  assert.equal(requests[0].url, "/api/freezes/tomorrow/outcomes?profile=v2");
  sync("tomorrow", "v2");
  assert.equal(requests.length, 1);
  sync("d25", "v5");
  assert.equal(requests[0].signal.aborted, true);
  assert.equal(requests[1].url, "/api/freezes/d25/outcomes?profile=v5");
  assert.match(scope.textContent, /D25 · V5/);
  requests[1].finish({ error: { code: "outcome_summary_pending" } }, 503);
  await settled();
  assert.match(results.textContent, /正在汇总/);
  assert.equal(timer.ms, 1000);
  timer.callback();
  const multi = payload("d25", "v5", 100);
  multi.outcome_summaries.push(...payload("d25", "v5", 250).outcome_summaries);
  requests[2].finish(multi);
  await settled();
  requests[0].finish(payload("tomorrow", "v2"));
  await settled();
  assert.equal(timer.ms, 30000);
  assert.equal(results.children.length, 2);
  const [, previous, selected, recommended] = results.children[0].children;
  assert.match(previous.textContent, /昨日分析 2027-01-04 · 1 席 已结算 \/ 未结算 0 \/ 1 命中率 —/);
  assert.match(selected.textContent, /^全部入选 4 席/);
  assert.match(recommended.textContent, /^其中可执行/);
  assert.equal(previous.children.length, 9);
  assert.deepEqual(previous.children.slice(1).map(cell => cell.children[0].textContent),
    selected.children.slice(1).map(cell => cell.children[0].textContent));
  assert.doesNotMatch(results.children[1].textContent, /昨日分析/);
  assert.match(results.textContent, /T\+2 至 T\+5 可比收盘平均涨幅 ≥ 1%/);
  assert.match(results.textContent, /≥ 2.5%/);
  assert.match(results.textContent, /2026-12-31 至 2027-01-04/);
  assert.match(results.textContent, /33.33% 1\/3/);
  assert.match(selected.textContent, /上涨比例 50.00% 1\/2 收益最佳算法 V1、V3 -0\.08%/);
  assert.match(previous.textContent, /收益最佳算法 —/);
  assert.match(recommended.textContent, /收益最佳算法 —/);
  assert.doesNotMatch(results.children[1].textContent, /V1、V3/);
  assert.doesNotMatch(results.textContent, /下跌比例/);
  assert.match(results.textContent, /大跌比例 50.00% 1\/2/);
  assert.match(results.textContent, /平均涨跌幅 0.00%/);
  assert.match(results.textContent, /最差涨跌幅 -5.00%/);
  assert.match(results.textContent, /其中可执行.*命中率 —/);
  assert.doesNotMatch(results.textContent, /0\/0/);
  timer.callback();
  requests.at(-1).finish({ ...multi, comparison_status: "pending", return_leaders: [] });
  await settled();
  assert.match(results.textContent, /全部入选.*收益最佳算法 汇总中/);
  assert.equal(timer.ms, 1000);
  timer.callback();
  requests.at(-1).finish({ ...multi, return_leaders: [
    { ...multi.return_leaders[0], profiles: ["v5"], mean_return_pct: 2 },
  ] });
  await settled();
  assert.match(results.textContent, /收益最佳算法 V5 \+2.00%/);
  assert.equal(timer.ms, 30000);
  timer.callback();
  requests.at(-1).finish({ ...multi, previous_trade_date: "2027-01-05", previous_selected: null });
  await settled();
  assert.match(results.textContent, /昨日分析 2027-01-05 · 无正式荐股 已结算 \/ 未结算 —/);
  assert.match(results.textContent, /全部入选 4 席/);
  timer.callback();
  requests.at(-1).finish({ ...multi, previous_trade_date: null, previous_selected: null });
  await settled();
  assert.match(results.textContent, /昨日分析 交易日历暂不可用/);
  assert.match(results.textContent, /全部入选 4 席/);
  sync("d25", "v1");
  assert.doesNotMatch(results.textContent, /33.33%/);
  requests.at(-1).finish(multi);
  await settled();
  assert.match(results.textContent, /暂时无法核实/);
  timer.callback();
  requests.at(-1).finish({ strategy: "d25", scoring_profile: "v1", outcome_summaries: [],
    previous_trade_date: "2027-01-04", previous_selected: null, comparison_status: "ready", return_leaders: [] });
  await settled();
  assert.match(results.textContent, /没有带达标目标/);
  document.visibilityState = "hidden";
  document.listeners.visibilitychange();
  assert.equal(timer, null);
  document.visibilityState = "visible";
  document.listeners.visibilitychange();
  panel.open = false;
  panel.listeners.toggle();
  assert.equal(requests.at(-1).signal.aborted, true);
  sync("long", "v1");
  assert.equal(panel.hidden, true);
  assert.equal(requests.length, 10);
  sync("tomorrow", "v1", true);
  assert.equal(panel.hidden, true);
}

run().catch(error => { console.error(error); process.exitCode = 1; });
