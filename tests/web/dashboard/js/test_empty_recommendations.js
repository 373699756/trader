"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const sandbox = { window: {} };
for (const name of ["render.js", "dashboard_patches.js"]) {
  const source = path.join(__dirname, "../../../../src/trader/web/static", name);
  vm.runInNewContext(fs.readFileSync(source, "utf8"), sandbox, { filename: source });
}
const { emptyRecommendationMessage, frozenEmptyMessage } = sandbox.window.TraderDashboardPatches;
const action = {
  pipeline: { stages: [{ key: "action_gate", facets: [
    { key: "observation_threshold_met", count: 0 },
    { key: "executable_threshold_met", count: 0 },
  ] }] },
};

for (const quality of [action, null]) {
  const message = emptyRecommendationMessage({
    strategy: "tomorrow",
    selection_diagnostics: {
      empty_reason: "score_below_observation_floor", maximum_final_score: 92, observation_floor: 73,
      executable_threshold: 78,
    },
  }, 0, quality);
  assert.equal(message, "本地评分未达到观察线，未产生推荐或观察项");
}

const tomorrowLocal = {
  strategy: "tomorrow", scoring_profile: "v1", prediction_target: { threshold_bps: 500 },
  input_versions: { score_scale: "weighted_evidence_quality_0_100" },
  selection_diagnostics: { empty_reason: "score_below_observation_floor", maximum_final_score: 70,
    observation_floor: 72, executable_threshold: 78 },
};
assert.match(emptyRecommendationMessage(tomorrowLocal, 0, action), /最高分 70\.00，距离正式线 8\.00/);
assert.match(emptyRecommendationMessage(tomorrowLocal, 0, null), /最高评分 70\.00，低于观察门槛 72\.00/);

for (const [profile, scale] of [
  ["v1", "weighted_evidence_quality_0_100"],
  ["v2", "model_prediction_percentile_0_100"],
  ["v3", "learned_rank_percentile_0_100"],
  ["v5", "model_prediction_percentile_0_100"],
]) {
  const snapshot = {
    strategy: "d25",
    scoring_profile: profile,
    input_versions: { score_scale: scale },
    coverage: { evaluated_count: 0 },
    selection_diagnostics: { empty_reason: "no_scored_candidates" },
  };
  assert.equal(emptyRecommendationMessage(snapshot, 0, action), "本轮没有可评分候选");
  assert.equal(frozenEmptyMessage({ ...snapshot, historical: true, status: "not_ready" }), "所选日期没有评分榜单");
  for (const historical of [false, true]) {
    const frozen = { ...snapshot, historical, status: "ready", frozen: true, phase: "local", freeze_kind: "scheduled" };
    const message = frozenEmptyMessage(frozen);
    assert.match(message, /已正式冻结，没有股票入选。本轮没有可评分候选/);
    assert.doesNotMatch(message, /没有评分榜单|未保存|收盘补算/);
    assert.match(frozenEmptyMessage({ ...frozen, freeze_kind: "close_fallback" }), /收盘补算后已冻结/);
    assert.match(frozenEmptyMessage({ ...frozen, selection_diagnostics: null }), /未提供可识别的空榜原因/);
  }
}

for (const [strategy, scale, label] of [
  ["tomorrow", "tomorrow_close_gain_probability_0_100", "达标概率"],
  ["d25", "model_prediction_percentile_0_100", "排名百分位"],
  ["d25", "learned_rank_percentile_0_100", "排名百分位"],
]) {
  for (const maximum of [97, 15.125]) {
    const snapshot = {
      strategy,
      input_versions: { score_scale: scale },
      selection_diagnostics: {
        empty_reason: "score_below_observation_floor",
        maximum_final_score: maximum,
        observation_floor: 73,
        executable_threshold: 78,
      },
    };
    const frozen = frozenEmptyMessage({ ...snapshot, historical: true, status: "ready", frozen: true });
    assert.ok(frozen.includes(label));
    assert.match(frozen, /本地评分未达到观察线/);
    assert.doesNotMatch(frozen, /距离正式线|已达到正式线|低于观察门槛/);
    for (const quality of [action, null]) {
      const detail = emptyRecommendationMessage(snapshot, 0, quality);
      assert.ok(detail.includes(label));
      assert.ok(detail.includes(maximum === 97 ? "97.00" : "15.13"));
      assert.match(detail, /本地评分未达到观察线/);
      assert.doesNotMatch(detail, /距离正式线|已达到正式线|低于观察门槛/);
    }
  }
}
