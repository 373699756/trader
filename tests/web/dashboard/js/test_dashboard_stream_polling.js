"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");

test("断线轮询在运行状态降级时继续读取当前榜单", async () => {
  let poll;
  global.window = {
    setInterval(callback) { poll = callback; return 1; },
    clearInterval() {},
    setTimeout() { return 2; },
    clearTimeout() {},
  };
  global.EventSource = class {
    addEventListener() {}
    close() {}
  };
  require("../../../../src/trader/web/static/dashboard_stream.js");
  const state = { date: "", selectionSequence: 1, releaseMismatch: false, streamRetryDelayMs: 1000 };
  const loads = [];
  let readStatus = async () => null;
  const controller = window.TraderDashboardStream.create({
    state,
    els: { streamStatus: {} },
    loadStatus: () => readStatus(),
    loadRecommendations: (source) => loads.push(source),
    requestRecommendationResync() {},
  });
  controller.connect();
  state.stream.onerror();
  await Promise.resolve();
  assert.deepEqual(loads.splice(0), ["stream_disconnect"]);

  async function tick() {
    poll();
    await Promise.resolve();
    return loads.splice(0);
  }
  assert.deepEqual(await tick(), ["poll"]);
  state.date = "2026-12-01";
  assert.deepEqual(await tick(), []);
  state.date = "";
  readStatus = async () => { state.releaseMismatch = true; return null; };
  assert.deepEqual(await tick(), []);
  state.releaseMismatch = false;
  readStatus = async () => { state.selectionSequence += 1; return null; };
  assert.deepEqual(await tick(), []);
  readStatus = async () => ({ status: "running" });
  assert.deepEqual(await tick(), ["poll"]);
  controller.connect();
  readStatus = async () => { state.stream.onopen(); return null; };
  assert.deepEqual(await tick(), []);
});
