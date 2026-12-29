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
  setAttribute(key, value) { this[key] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.text = ""; this.children = nodes; }
  addEventListener(key, handler) { this.listeners[key] = handler; }
}

const panel = new Element();
const scope = new Element();
const results = new Element();
const ids = { "research-boards": panel, "research-scope": scope, "research-results": results };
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
require("../../../../src/trader/web/static/research_boards.js");

const sync = (strategy, changes = {}) => window.TraderResearchBoards.sync(
  { strategy, ...changes }, controller => ({ signal: controller.signal }),
);
const settled = () => new Promise(resolve => setImmediate(resolve));
const pending = { v6: { status: "v6_waiting_sources" }, v8: { status: "waiting_close" } };
const closed = { status: "closed", trade_date: "2026-12-28", observed_at: "2026-12-28T15:00:00+08:00" };
const payload = {
  strategy: "d25",
  v6: {
    ...closed, population_count: 3000, common_count: 400,
    seats: [{
      code: "600123", industry: "行业甲", price: 5, rank: 1, score: 95.125,
      disposition: "observe_only", local_percentile: 90, v1_percentile: 95,
      v2_percentile: 96, v3_percentile: 99.5,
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
  sync("tomorrow");
  assert.equal(panel.hidden, false);
  assert.equal(requests.length, 0);
  panel.open = true;
  panel.listeners.toggle();
  assert.equal(requests[0].url, "/api/research/boards/tomorrow");
  sync("tomorrow", { profile: "v3" });
  assert.equal(requests.length, 1);
  sync("d25");
  assert.equal(requests[0].options.signal.aborted, true);
  assert.equal(requests[1].url, "/api/research/boards/d25");
  assert.match(scope.textContent, /D25/);
  requests[1].finish(payload);
  await settled();
  requests[0].finish({ ...pending, strategy: "tomorrow" });
  await settled();
  assert.match(results.textContent, /400 \/ 3000/);
  assert.match(results.textContent, /600123.*95.13.*99.50.*仅观察/);
  assert.match(results.textContent, /16:25:00.*000001.*6.01.*-1.01.*20.00%.*受限保留/);
  assert.match(results.textContent, /000002（跌出前 50 名）/);
  assert.equal(timer.ms, 30000);
  timer.callback();
  requests[2].finish({ ...pending, strategy: "d25" });
  await settled();
  assert.match(results.textContent, /等待三档同批结果.*等待收盘数据/);
  assert.doesNotMatch(results.textContent, /600123/);
  timer.callback();
  requests[3].finish({ ...payload, strategy: "tomorrow" });
  await settled();
  assert.match(results.textContent, /暂时无法读取/);
  timer.callback();
  sync("d25", { date: "2026-12-14" });
  assert.equal(requests[4].options.signal.aborted, true);
  assert.equal(panel.hidden, true);
  requests[4].finish(payload);
  await settled();
  assert.equal(results.textContent, "");
  sync("long");
  sync("d25", { releaseMismatch: true });
  assert.equal(requests.length, 5);
  sync("d25");
  document.visibilityState = "hidden";
  document.listeners.visibilitychange();
  assert.equal(requests[5].options.signal.aborted, true);
  assert.equal(timer, null);
  document.visibilityState = "visible";
  document.listeners.visibilitychange();
  Date.now = () => Date.parse("2026-12-29T08:00:00+08:00");
  requests[6].finish(payload);
  await settled();
  assert.doesNotMatch(results.textContent, /600123/);
  assert.equal(requests[7].url, "/api/research/boards/d25");
  requests[7].finish({ ...pending, strategy: "d25", v8: { status: "v8_daily_basic_missing" } });
  await settled();
  assert.match(results.textContent, /缺少每日估值和交易指标/);
  timer.callback();
  panel.open = false;
  panel.listeners.toggle();
  assert.equal(requests[8].options.signal.aborted, true);
  console.log("research boards contract passed");
}

run().catch(error => { console.error(error); process.exitCode = 1; });
