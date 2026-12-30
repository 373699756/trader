"use strict";

const assert = require("node:assert/strict");

class Element {
  constructor() {
    this.listeners = {};
    this.children = [];
    this.text = "";
  }
  set textContent(value) { this.children = []; this.text = value; }
  set innerHTML(value) { this.textContent = value.replace(/<[^>]+>/g, " ").replace(/\s+/g, " "); }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(" "); }
  setAttribute(key, value) { this[key] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ""; this.children = nodes; }
  addEventListener(key, handler) { this.listeners[key] = handler; }
}

const panel = new Element();
const scope = new Element();
const results = new Element();
const notes = new Element();
const ids = { "research-notes": notes, "research-boards": panel, "research-scope": scope, "research-results": results };
for (const field of ["summary", "title", "date", "status", "timing"]) ids["research-" + field] = new Element();
const requests = [];
let timer;
global.window = Object.assign(new Element(), {
  setTimeout(callback, ms) { timer = { callback, ms }; return timer; },
  clearTimeout() { timer = null; },
});
global.document = Object.assign(new Element(), {
  visibilityState: "visible",
  getElementById: id => ids[id],
  createElement: () => new Element(),
});
global.fetch = (url, options) => new Promise(resolve => requests.push({
  url, options,
  finish: body => resolve({ ok: true, json: async () => body }),
}));
require("../../../../src/trader/web/static/render.js");
require("../../../../src/trader/web/static/research_boards.js");

const sync = (strategy, changes = {}) => window.TraderResearchBoards.sync(
  { strategy, ...changes }, controller => ({ signal: controller.signal }),
);
const settled = () => new Promise(resolve => setImmediate(resolve));
const pending = { v6: { status: "v6_waiting_sources" }, v8: { status: "v8_waiting_v1" } };
const closed = { status: "closed", trade_date: "2026-12-28", observed_at: "2026-12-28T15:00:00+08:00" };
const payload = {
  strategy: "d25",
  v6: {
    ...closed, population_count: 3000, common_count: 400, percentile_count: 400, veto_count: 23,
    generated_at: "2026-12-28T15:02:34+08:00", frozen: true, frozen_at: "2026-12-28T15:02:34+08:00",
    seats: [{
      code: "600123", industry: "行业甲", price: 5, rank: 1, score: 95.125,
      disposition: "observe_only", local_percentile: 90, v1_percentile: 95,
      downside_votes: 1, voters: [
        { profile: "v1", downside_probability: 0.6, neutral_probability: 0.3, target_probability: 0.1 },
        { profile: "v2", downside_probability: 0, neutral_probability: 0.8, target_probability: 0.2 },
        { profile: "v3", downside_probability: 0.4, neutral_probability: 0.3, target_probability: 0.3 },
      ],
      market: { name: "示例甲", price: 5.5, pct_change: -1.2, turnover_rate: 0.83, market_cap: 200000000 },
      v2_percentile: 96, v3_percentile: 99.5,
    }, {
      code: "688353", industry: "行业丙", price: 64.58, rank: 2, score: 92,
      quote_source_time: "2026-12-28T15:00:49+08:00",
    }],
  },
  v8: {
    ...closed, generated_at: "2026-12-28T16:25:00+08:00", previous_date: "2026-12-25", universe_size: 1000,
    positions: [{ code: "000001", industry: "行业乙", price: 6.005, rank: 0, score: -1.005,
      reason: "restricted_hold", weight: 0.2 }],
    exits: [{ code: "000002", reason: "outside_top50" }],
  },
};

async function run() {
  Date.now = () => Date.parse("2026-12-28T16:45:00+08:00");
  sync("tomorrow", { researchBoard: "v6" });
  assert.equal(panel.hidden, false);
  assert.equal(requests[0].url, "/api/research/boards/tomorrow");
  sync("d25", { researchBoard: "v8" });
  assert.equal(requests[0].options.signal.aborted, true);
  requests[1].finish(payload);
  await settled();
  requests[0].finish({ ...payload, strategy: "tomorrow" });
  await settled();
  assert.match(results.textContent, /000001.*6.01.*-1.01.*20.00%.*受限保留/);
  assert.doesNotMatch(results.textContent, /600123/);
  assert.match(notes.textContent, /000002（跌出前 50 名）/);
  assert.equal(timer.ms, 30000);
  sync("d25", { researchBoard: "v6" });
  requests[2].finish(payload);
  await settled();
  assert.match(results.textContent, /今日涨跌.*换手率.*成交额.*总市值/);
  assert.match(results.textContent, /仅观察.*示例甲.*600123.*5.50.*-1.20%.*0.83%.*2.00亿.*95.13/);
  assert.match(notes.textContent, /600123.*99.50/);
  assert.match(results.textContent, /看跌 1\/3/);
  assert.match(notes.textContent, /本次排除 23 只/);
  assert.match(notes.textContent, /先按全部共同候选计算分位，再剔除/);
  assert.match(notes.textContent, /参与分位计算 400 只/);
  assert.match(ids["research-timing"].textContent, /生成 .*15:02:34/);
  assert.match(notes.textContent, /V2 0.00% \/ 80.00% \/ 20.00%/);
  assert.match(results.textContent, /688353.*64\.58/);
  assert.doesNotMatch(results.textContent, /榜单价|收盘价|15:00:49/);
  assert.match(notes.textContent, /688353.*采用入榜时行情.*15:00:49/);
  assert.doesNotMatch(results.textContent, /000001/);
  assert.match(notes.textContent, /400 \/ 3000/);
  timer.callback();
  requests[3].finish({ ...pending, strategy: "d25" });
  await settled();
  assert.match(results.textContent, /等待三档同批结果/);
  timer.callback();
  sync("d25");
  assert.equal(requests[4].options.signal.aborted, true);
  assert.equal(panel.hidden, true);
  assert.equal(results.hidden, true);
  assert.equal(results.textContent, "");
  assert.equal(timer, null);
  sync("tomorrow", { researchBoard: "v8" });
  document.visibilityState = "hidden";
  document.listeners.visibilitychange();
  assert.equal(requests[5].options.signal.aborted, true);
  document.visibilityState = "visible";
  document.listeners.visibilitychange();
  Date.now = () => Date.parse("2026-12-29T08:00:00+08:00");
  requests[6].finish({ ...payload, strategy: "tomorrow" });
  await settled();
  assert.equal(requests[7].url, "/api/research/boards/tomorrow");
  assert.doesNotMatch(results.textContent, /000001/);
  requests[7].finish({ ...pending, strategy: "tomorrow", v8: { status: "v8_daily_basic_missing" } });
  await settled();
  assert.match(results.textContent, /缺少每日估值和交易指标/);
  window.TraderResearchBoards.refresh();
  requests[8].finish(payload);
  await settled();
  assert.match(results.textContent, /暂时无法读取/);
  Date.now = () => Date.parse("2026-12-29T14:55:00+08:00");
  const live = {
    strategy: "tomorrow",
    v8: { ...payload.v8, status: "live", factor_source: "local_estimate", trade_date: "2026-12-29", generated_at: "2026-12-29T14:54:50+08:00",
      positions: [{ ...payload.v8.positions[0], quote_source_time: "2026-12-29T14:54:45+08:00" }] },
  };
  timer.callback();
  requests.at(-1).finish(live);
  await settled();
  assert.match(results.textContent, /6.01.*榜单价.*14:54:45/);
  assert.match(ids["research-timing"].textContent, /V8.*本地替代因子.*1 席.*14:54:50/);
  assert.equal(ids["research-status"].textContent, "盘中预估");
  document.visibilityState = "hidden";
  document.listeners.visibilitychange();
  document.visibilityState = "visible";
  document.listeners.visibilitychange();
  assert.match(results.textContent, /000001/);
  requests.at(-1).finish(live);
  await settled();
  window.TraderResearchBoards.refresh();
  requests.at(-1).finish({});
  await settled();
  assert.match(results.textContent, /000001/);
  assert.match(ids["research-status"].textContent, /保留上次结果/);
  assert.equal(timer.ms, 5000);
  timer.callback();
  requests.at(-1).finish(live);
  await settled();
  assert.equal(ids["research-status"].textContent, "盘中预估");
  Date.now = () => Date.parse("2026-12-29T15:00:00+08:00");
  timer.callback();
  assert.doesNotMatch(results.textContent, /000001/);
  requests.at(-1).finish({ strategy: "tomorrow", v8: { status: "v8_daily_basic_missing",
    missing_days: { daily: 0, daily_basic: 68, moneyflow: 68 } } });
  await settled();
  assert.match(results.textContent, /每日指标缺 68 天.*真实个股资金流缺 68 天/);
  assert.doesNotMatch(results.textContent, /日线补充缺/);

  window.TraderResearchBoards.refresh();
  const disabled = { strategy: "tomorrow", v8: { status: "v8_disabled" } };
  requests.at(-1).finish(disabled);
  await settled();
  assert.match(results.textContent, /V8 未启动/);
  assert.match(notes.textContent, /查看已有冻结记录/);
  assert.equal(timer, null);
  const count = requests.length;
  document.visibilityState = "hidden";
  document.listeners.visibilitychange();
  document.visibilityState = "visible";
  document.listeners.visibilitychange();
  assert.equal(requests.length, count);
  window.TraderResearchBoards.refresh();
  requests.at(-1).finish({});
  await settled();
  assert.equal(timer, null);
  assert.match(ids["research-status"].textContent, /V8 未启动，刷新失败/);
  window.TraderResearchBoards.refresh();
  requests.at(-1).finish(disabled);
  await settled();
  assert.equal(timer, null);
  assert.equal(ids["research-status"].textContent, "V8 未启动");

  sync("tomorrow", { researchBoard: "v9" });
  requests.at(-1).finish({ strategy: "tomorrow", v9: { status: "v9_model_missing" } });
  await settled();
  assert.match(results.textContent, /未找到本策略的 V9 模型/);
  assert.match(notes.textContent, /\.\/run\.sh train v9 tomorrow/);
  assert.equal(timer.ms, 5000);
  sync("d25", { researchBoard: "v9" });
  assert.equal(requests.at(-1).url, "/api/research/boards/d25");
  requests.at(-1).finish({
    ...payload, v9: {
      ...closed, generated_at: "2026-12-28T15:01:23+08:00", frozen_at: "2026-12-28T15:01:23+08:00",
      source_cutoff: "2026-12-24", trained_at: "2026-12-25T19:00:00+08:00",
      frozen: true, population_count: 4000, common_count: 1200,
      seats: [{
        code: "600987", rank: 1, score: 90.5, board: "main", industry: "行业丁", price: 12.78,
        quote_source_time: closed.observed_at, predicted_return: -0.005, risk_probability: 0.1234,
        return_percentile: 95, rank_percentile: 90, safety_percentile: 84, execution_gate: "local_risk_veto",
      }],
    },
  });
  await settled();
  assert.match(ids["research-title"].textContent, /V9.*D25.*量价研究榜/);
  assert.match(ids["research-timing"].textContent, /生成 .*15:01:23/);
  assert.match(results.textContent, /仅观察.*600987.*12.78.*90.50.*预测相对收益 -0.50%.*严重亏损概率 12.34%/);
  assert.match(results.textContent, /本地风险触发限制/);
  assert.match(notes.textContent, /五个交易日最低价.*2.5 倍/);
  assert.match(notes.textContent, /40%.*35%.*25%.*1200 \/ 4000.*600987.*95.00 \/ 90.00 \/ 84.00/);
  assert.match(notes.textContent, /等权平均收益.*训练数据截至 2026-12-24.*训练时间 2026-12-25 19:00:00/);
  assert.doesNotMatch(results.textContent + notes.textContent, /风险复核|看跌|目标权重|模拟持仓|600123|000001/);
  assert.equal(timer.ms, 30000);

  sync("d25", { researchBoard: "v6" });
  requests.at(-1).finish({ ...payload, v6: { ...payload.v6, generated_at: null, frozen_at: null, percentile_count: null } });
  await settled();
  assert.match(ids["research-timing"].textContent, /生成时间未知/);
  assert.match(notes.textContent, /冻结时间 未知.*观察时间 2026-12-28 15:00:00.*未保存分位计算的样本数/);
  assert.doesNotMatch(notes.textContent, /先按全部共同候选计算分位/);
  console.log("research boards contract passed");
}

run().catch(error => { console.error(error); process.exitCode = 1; });
