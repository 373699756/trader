"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const dashboardPath = process.argv[2] || path.join(__dirname, "../../../../src/trader/web/static/dashboard.js");
const selectionPath = path.join(path.dirname(dashboardPath), "selection.js");
const renderPath = path.join(path.dirname(dashboardPath), "render.js");
const longGroupsPath = path.join(path.dirname(dashboardPath), "long_groups.js");
const formattersPath = path.join(path.dirname(dashboardPath), "dashboard_formatters.js");
const patchesPath = path.join(path.dirname(dashboardPath), "dashboard_patches.js");
const patchesSource = fs.readFileSync(patchesPath, "utf8");
const statusHealthPath = path.join(path.dirname(dashboardPath), "status_health.js");
const errorDrawerPath = path.join(path.dirname(dashboardPath), "error_drawer.js");
const statusViewPath = path.join(path.dirname(dashboardPath), "status_view.js");
const statusViewSource = fs.readFileSync(statusViewPath, "utf8");
assert(statusViewSource.includes('[["static_filter"], "静态资格过滤", true]'));
assert(statusViewSource.includes('[["dynamic_filter"], "动态过滤", true]'));
assert(!statusViewSource.includes('["一级稳定过滤", ["dynamic_filter"]]'));
const releaseContractPath = path.join(path.dirname(dashboardPath), "release_contract.js");
const streamPath = path.join(path.dirname(dashboardPath), "dashboard_stream.js");
const streamSource = fs.readFileSync(streamPath, "utf8");
let source = fs.readFileSync(dashboardPath, "utf8");
const suffix = "\n})();";
source = source.trimEnd();
assert(source.endsWith(suffix), "dashboard.js must retain its IIFE boundary");

const sandbox = {
  AbortController,
  AbortSignal,
  URLSearchParams,
  TextEncoder,
  performance,
  console,
  document: {
    addEventListener() {},
    createElement() { return {}; },
    querySelectorAll(selector) {
      if (selector === ".strategy-tab") return [];
      assert.strictEqual(selector, ".profile-tab");
      return ["v1", "v5"].map((profile) => ({
        dataset: { profile }, classList: { toggle() {} }, setAttribute() {},
      }));
    },
    querySelector(selector) {
      const content = {
        'meta[name="trader-web-snapshot-retention-ms"]': "35000",
        'meta[name="trader-default-scoring-profile"]': "v2",
        'meta[name="trader-long-scoring-profile"]': "v2",
      }[selector];
      assert.notStrictEqual(content, undefined);
      return { content };
    },
  },
  window: {
    addEventListener() {},
    setTimeout,
    clearTimeout,
    TraderLongWatchlistData: {
      watchlist_version: "test-watchlist",
      items: [{
        code: "600001", name: "配置名称", industry: "配置行业",
        selected_on: "2026-10-31", selection_price: 10,
      }],
      groups: [{ name: "半导体设备", category: "chokepoint", codes: ["600001"] }],
    },
  },
};
vm.runInNewContext(fs.readFileSync(renderPath, "utf8"), sandbox, { filename: renderPath });
const modelQualityPath = path.join(path.dirname(dashboardPath), "model_quality.js");
vm.runInNewContext(fs.readFileSync(modelQualityPath, "utf8"), sandbox, { filename: modelQualityPath });
{
  const elements = Object.fromEntries([
    "listModel", "listModelTitle", "listModelVerdict", "listModelTimes", "modelFacts", "modelTimeFacts",
  ].map((key) => [key, { classList: { toggle() {} } }]));
  const quality = {
    calibration: { method: "fixed_negative", raw_slope: -0.18, slope: 1, rows: 10, positive_rows: 3 },
    trained_at: "2026-12-08T01:30:00+08:00", source_cutoff: "2026-12-04", label_cutoff: "2026-11-27",
    validation_start: "2026-11-02", validation_end: "2026-11-27", scored_rows: 99,
    coverage_complete: true, brier: 0.3, baseline_brier: 0.2,
  };
  const row = {
    profile_id: "v3", strategy: "d25", loaded: { model_hash: "one", quality },
    lag_sessions: 0, training_expected_cutoff: "2026-12-07", training_lag_sessions: 1,
    local_history_cutoff: "2026-12-04", expected_history_cutoff: "2026-12-08",
    latest_attempt: { status: "failed", source_cutoff: "2026-12-07", finished_at: "2026-12-08T04:00:00+08:00" },
  };
  const payload = {
    strategy: "d25", scoring_profile: "v3", trade_date: "2026-12-08", status: "ready",
    freeze_version: "freeze:d25:2026-12-08:formal:1", model_hash: "one", model_quality: quality,
    model_adopted_at: "2026-12-08T14:56:00+08:00", generated_at: "2026-12-08T15:00:00+08:00",
    quote_as_of: "2026-12-08T14:59:52+08:00", prediction_target: { threshold_bps: 100 },
    prediction_dates: ["2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15"],
  };
  const state = { date: "", strategy: "d25", profile: "v3", statusPayload: { model_overview: [row] }, payload };
  const paint = () => sandbox.window.TraderModelQuality.render(elements, state);
  paint();
  assert(!elements.listModel.hidden);
  assert(elements.listModelTitle.textContent.includes("D25 · V3"));
  assert.match(elements.listModelTitle.textContent, /全市场 LightGBM LambdaRank 排序（按交易日分组）/);
  assert(elements.listModelVerdict.textContent.includes("概率调过"));
  assert(elements.listModelVerdict.textContent.includes("预测误差更小"));
  assert.match(elements.listModelTimes.textContent, /比当时应有行情落后\s*1\s*个交易日/);
  assert(elements.modelFacts.innerHTML.includes("0.30000"));
  assert(elements.modelFacts.innerHTML.includes("-0.18"));
  assert(elements.modelTimeFacts.innerHTML.includes("14:59:52"));
  assert(elements.modelTimeFacts.innerHTML.includes("2026-12-14"));
  state.payload = { strategy: "d25", scoring_profile: "v3", status: "not_ready",
    draft: { freeze_version: "draft-1", model_hash: "draft-model", model_quality: quality } };
  paint();
  assert(elements.listModelTitle.textContent.includes("观察草稿"));
  assert.doesNotMatch(elements.listModelTitle.textContent, /LambdaRank/);
  assert(elements.modelFacts.innerHTML.includes("0.30000"));
  assert(!elements.listModelTimes.textContent.includes("落后 1 个交易日"));
  state.payload = { ...payload, model_hash: "older", head_availability: { status: "retained" } };
  paint();
  assert(elements.listModelTitle.textContent.includes("上次有效榜"));
  assert.doesNotMatch(elements.listModelTitle.textContent, /LambdaRank/);
  assert(!elements.listModelTimes.textContent.includes("比当时应有行情落后"));
  state.date = payload.trade_date;
  state.payload = { ...payload, historical: true, model_hash: null, model_quality: null };
  paint();
  assert.match(elements.listModelVerdict.textContent, /未记录|没有记录|缺少/);
  assert(!elements.modelFacts.innerHTML.includes("0.30000"));
  assert(!elements.modelTimeFacts.innerHTML.includes("04:00:00"));
  assert(!elements.listModelTimes.textContent.includes("1 个交易日"));
  state.payload.model_hash = "historical";
  state.payload.model_quality = { ...quality, calibration: { method: "fitted", raw_slope: 1, slope: 1 } };
  paint();
  assert(elements.modelFacts.innerHTML.includes("0.30000"));
  assert(!elements.listModelVerdict.textContent.includes("概率调过"));
  assert(!elements.listModelVerdict.textContent.includes("最近训练失败"));
  state.profile = "v1";
  paint();
  assert(elements.listModel.hidden);
  state.strategy = "long";
  paint();
  assert(elements.listModel.hidden);
  state.date = "";
  state.strategy = "tomorrow";
  state.profile = "v2";
  state.payload = null;
  state.statusPayload = { model_overview: [{
    ...row, strategy: "tomorrow", profile_id: "v2",
    latest_attempt: { status: "reused", finished_at: "2026-12-08T06:10:00+08:00", source_cutoff: "2026-12-04" },
    loaded: { model_hash: "two", quality: {
      ...quality, calibration: { method: "fitted", raw_slope: 1, slope: 1 },
      diagnostic_calibration: quality.calibration, hits: 2, seats: 4, unsettled: 0,
    } },
  }] };
  paint();
  assert(!elements.listModel.hidden);
  assert(elements.listModelTitle.textContent.includes("Tomorrow · V2"));
  assert(elements.listModelTitle.textContent.includes("当前加载的模型"));
  assert.match(elements.listModelTitle.textContent, /全市场 LightGBM 三分类/);
  assert(elements.modelFacts.innerHTML.includes("4 个已结算席位中 2 个达标"));
  assert(elements.modelTimeFacts.innerHTML.includes("06:10:00"));
  assert(!elements.modelTimeFacts.innerHTML.includes("14:59:52"));
  state.profile = "v5";
  paint();
  assert(!elements.modelFacts.innerHTML.includes("4 个已结算席位中 2 个达标"));
  const tomorrowRow = state.statusPayload.model_overview[0];
  for (const [profile, tomorrow, d25] of [
    ["v1", "全市场多项逻辑回归", "全市场多项逻辑回归"],
    ["v2", "全市场 LightGBM 三分类", "分行业 LightGBM 三分类"],
    ["v3", "全市场 LightGBM LambdaRank 排序", "全市场 LightGBM LambdaRank 排序"],
    ["v5", "全市场 LSTM + TRA（三分类）", "分行业 LSTM + TRA（三分类）"],
  ]) {
    for (const [strategy, algorithm] of [["tomorrow", tomorrow], ["d25", d25]]) {
      state.strategy = strategy;
      state.profile = profile;
      const head = { ...tomorrowRow, strategy, profile_id: profile };
      state.statusPayload.model_overview = [head];
      paint();
      assert(elements.listModelTitle.textContent.includes(algorithm));
      state.statusPayload.model_overview = [{ ...head, loaded: null }];
      paint();
      assert(!elements.listModelTitle.textContent.includes(algorithm));
      assert.match(elements.listModelVerdict.textContent, /尚未加载模型/);
    }
  }
  state.strategy = "tomorrow";
  state.profile = "v1";
  state.statusPayload.model_overview = [{ ...tomorrowRow, profile_id: "v1",
    loaded: { model_hash: "one", quality: { ...tomorrowRow.loaded.quality, hits: null, seats: null, unsettled: null } },
  }];
  paint();
  assert.match(elements.modelFacts.innerHTML, /不适用.*缺少选席所需的本地评分/);
  assert.doesNotMatch(elements.modelFacts.innerHTML, /0 个达标/);
  state.date = payload.trade_date;
  state.payload = { strategy: "tomorrow", scoring_profile: "v1", trade_date: state.date,
    historical: true, model_hash: "earlier", model_quality: tomorrowRow.loaded.quality };
  paint();
  assert.match(elements.modelFacts.innerHTML, /4 个已结算席位中 2 个达标/);
  assert.doesNotMatch(elements.modelFacts.innerHTML, /不适用/);
  assert.doesNotMatch(elements.listModelTitle.textContent, /逻辑回归/);
}
vm.runInNewContext(fs.readFileSync(selectionPath, "utf8"), sandbox, { filename: selectionPath });
vm.runInNewContext(fs.readFileSync(longGroupsPath, "utf8"), sandbox, { filename: longGroupsPath });
vm.runInNewContext(fs.readFileSync(formattersPath, "utf8"), sandbox, { filename: formattersPath });
vm.runInNewContext(patchesSource, sandbox, { filename: patchesPath });
{
  const previous = { model_hash: "old", model_quality: { brier: 0.8 }, prediction_dates: ["yesterday"] };
  const replace = sandbox.window.TraderDashboardPatches.replacementPayload;
  const cleared = replace(previous, { coverage: {} }, []);
  assert.strictEqual(cleared.model_quality, null);
  assert.strictEqual(cleared.prediction_dates.length, 0);
  const current = replace(previous, {
    coverage: {}, model_hash: "new", model_quality: { brier: 0.21 },
    quote_as_of: "2026-12-07T14:59:00+08:00", prediction_dates: ["2026-12-08"],
  }, []);
  assert.strictEqual(current.model_hash, "new");
  assert.strictEqual(current.model_quality.brier, 0.21);
  assert.strictEqual(current.prediction_dates[0], "2026-12-08");
}
vm.runInNewContext(fs.readFileSync(statusHealthPath, "utf8"), sandbox, { filename: statusHealthPath });
vm.runInNewContext(fs.readFileSync(errorDrawerPath, "utf8"), sandbox, { filename: errorDrawerPath });
vm.runInNewContext(fs.readFileSync(statusViewPath, "utf8"), sandbox, { filename: statusViewPath });
vm.runInNewContext(fs.readFileSync(releaseContractPath, "utf8"), sandbox, { filename: releaseContractPath });
vm.runInNewContext(streamSource, sandbox, { filename: streamPath });
const freezePayloadPath = path.join(path.dirname(dashboardPath), "freeze_payload.js");
vm.runInNewContext(fs.readFileSync(freezePayloadPath, "utf8"), sandbox, { filename: freezePayloadPath });
vm.runInNewContext(source.replace(suffix, `
  window.TraderDashboardTest = Object.freeze({
    normalizeFreezePayload, configuredScoringProfile, state,
    applyRecommendationBatch, requestRecommendations, loadRecommendations, confirmMissingHistory,
    showProfile, loadStatus, reconcileRecommendationIdentity, updateHistoryWatch,
    selectCurrentDate, toggleDateCalendar, updateDatePickerButton, refreshCalendarDates, changeCalendarMonth,
    renderHealth, selectProfile, closeDrawer,
    configureHealthTest(setIssues) {
      Object.assign(dom, { runtimeStatus: {}, runtimeDot: { dataset: {} }, marketPhase: {}, streamStatus: {},
        budgetStatus: {}, budgetMeta: {},
        quoteAge: {}, quoteTime: {} });
      errorDrawer = { setIssues, close() {}, isOpen: () => false };
      return dom;
    },
    publicationMeta: () => dom.publicationMeta.textContent,
    renderSettlementTest(payload) {
      const elements = { sixSeatStatus: {}, sixSeatMeta: {} };
      const previous = Object.fromEntries(Object.keys(elements).map((key) => [key, dom[key]]));
      Object.assign(dom, elements);
      renderSixSeatSummary(payload, payload.items);
      Object.assign(dom, previous);
      return elements;
    },
    configureDateTest(elements, load) {
      Object.assign(dom, elements);
      updateHistoryWatch = () => {};
      loadRecommendations = load;
      renderCalendar = () => {};
    },
    configureBatchTest(paint, resync) {
      renderPayload = paint;
      requestRecommendationResync = resync;
      dom.refreshButton = { classList: { add() {}, remove() {} } };
      Object.assign(dom, { dateCalendar: { hidden: true }, datePickerButton: {}, dateControl: {},
        strategyDescription: {}, errorDetailsButton: { dataset: {} }, healthBadge: {},
        publicationMeta: {}, publicationStatus: {}, drawerCode: {}, drawerTitle: {}, drawerBackdrop: {},
        detailDrawer: { contains: () => false, classList: { contains: () => false, remove() {} }, setAttribute() {} } });
      detailDrawer = { clear() {} };
      errorDrawer = { close() {}, setIssues() {}, isOpen: () => false };
      stateRenderer = { renderLoadingState() {}, renderTableState() {}, setLongControls() {}, setNotice() {},
        renderHistoryState() { state.payload = null; } };
    },
  });
})();`), sandbox, { filename: dashboardPath });
const missingPatchSandbox = {
  URLSearchParams,
  console,
  document: { addEventListener() {}, createElement() { return {}; } },
  window: { addEventListener() {} },
};
missingPatchSandbox.window.TraderSelection = sandbox.window.TraderSelection;
missingPatchSandbox.window.TraderFreezePayload = sandbox.window.TraderFreezePayload;
vm.runInNewContext(fs.readFileSync(formattersPath, "utf8"), missingPatchSandbox, { filename: formattersPath });
vm.runInNewContext(source, missingPatchSandbox, { filename: dashboardPath });
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(missingPatchSandbox.window.TraderDashboardDiagnostics.snapshot().browserErrors)),
  [
    "dependency_missing:TraderDashboardPatches",
    "dependency_missing:TraderReleaseContract",
    "dependency_missing:TraderDashboardStream",
    "dependency_missing:TraderModelQuality",
  ],
);
const state = {
  ...sandbox.window.TraderSelection,
  ...sandbox.window.TraderDashboardPatches,
  latencySummary: sandbox.window.TraderDashboardFormatters.latencySummary,
  drawer: sandbox.window.TraderRender.drawer,
  longTable: sandbox.window.TraderRender.longTable,
  sourceLabel: sandbox.window.TraderRender.sourceLabel,
  formatDurationHms: sandbox.window.TraderStatusView.formatDurationHms,
  inputPipelineDetails: sandbox.window.TraderStatusView.inputPipelineDetails,
  pipelineFunnelSummary: sandbox.window.TraderStatusView.pipelineFunnelSummary,
  freezePipelineDetails: sandbox.window.TraderStatusView.freezePipelineDetails,
  healthView: sandbox.window.TraderStatusView.healthView,
  quoteAvailabilitySummary: sandbox.window.TraderStatusView.quoteAvailabilitySummary,
  renderInputQuality: sandbox.window.TraderStatusView.renderInputQuality,
  renderHealth: sandbox.window.TraderStatusView.renderHealth,
  renderPublicationStatus: sandbox.window.TraderStatusView.renderPublicationStatus,
  renderObservationStages: sandbox.window.TraderStatusView.renderObservationStages,
  renderSummary: sandbox.window.TraderStatusView.renderSummary,
  runtimeErrorRows: sandbox.window.TraderStatusView.runtimeErrorRows,
  updateQuoteAge: sandbox.window.TraderStatusView.updateQuoteAge,
  freezePayloadCompatibility: sandbox.window.TraderReleaseContract.freezePayloadCompatibility,
  statusPayloadCompatibility: sandbox.window.TraderReleaseContract.statusPayloadCompatibility,
  tableColumnCount: sandbox.window.TraderRender.tableColumnCount,
  tableRows: sandbox.window.TraderRender.tableRows,
  longGroupAveragePct: sandbox.window.TraderLongGroups.groupAveragePct,
  longGroupStaticFallbackPayload: sandbox.window.TraderLongGroups.staticFallbackPayload,
  longGroupNormalized: sandbox.window.TraderLongGroups.normalized,
  longGroupRenderBar: sandbox.window.TraderLongGroups.renderBar,
  longGroupVisibleRecommendations: sandbox.window.TraderLongGroups.visibleRecommendations,
};
assert.strictEqual(state.descriptions.long, "长期研究 · 名单资格待核实\n· 仅展示当前数据");

const historyLoadingStatus = { market_data: {
  published_history_state: "unavailable",
  history_maintenance_state: "loading",
  history_maintenance_stage: "reading_published_snapshot",
} };
const historyLoadingPayload = { strategy: "tomorrow", status: "not_ready", trade_date: "2026-10-08" };
for (const strategy of ["tomorrow", "d25"]) {
  const failedPayload = { ...historyLoadingPayload, strategy };
  const readiness = sandbox.window.TraderStatusView.recommendationReadinessStatus(failedPayload, {
    market_data: {
      ...historyLoadingStatus.market_data,
      history_maintenance_state: "failed",
      history_maintenance_reason: "history_snapshot_changed",
    },
  });
  assert.deepStrictEqual(
    JSON.parse(JSON.stringify(state.notReadyMessage(failedPayload, readiness))),
    {
      message: "本地历史加载失败，暂不能生成荐股",
      notice: "原因：history_snapshot_changed；处理后重启服务重新加载",
      level: "warn",
    },
  );
}
const historyReadiness = sandbox.window.TraderStatusView.recommendationReadinessStatus(
  historyLoadingPayload, historyLoadingStatus,
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(historyLoadingPayload, historyReadiness))),
  { message: "正在加载本地历史数据", notice: "历史加载完成后自动重试评分，请稍候", level: "idle" },
);
for (const payload of [
  { ...historyLoadingPayload, historical: true },
  { ...historyLoadingPayload, strategy: "long" },
  { ...historyLoadingPayload, status: "ready" },
]) {
  assert.notStrictEqual(
    sandbox.window.TraderStatusView.recommendationReadinessStatus(payload, historyLoadingStatus)?.primary_blocker,
    "history_projection_loading",
  );
}
assert.strictEqual(
  sandbox.window.TraderStatusView.recommendationReadinessStatus(historyLoadingPayload, {
    market_data: { ...historyLoadingStatus.market_data, published_history_state: "published" },
  })?.primary_blocker,
  "history_projection_loading",
);
for (const [stage, label] of [
  ["reading_published_snapshot", "正在加载本地历史数据"],
  ["publishing_history_projection", "正在校验历史投影容量"],
  ["reading_company_inputs", "正在加载公司资料"],
  ["binding_startup_inputs", "正在绑定评分输入"],
]) {
  const readiness = sandbox.window.TraderStatusView.recommendationReadinessStatus(historyLoadingPayload, {
    market_data: { ...historyLoadingStatus.market_data,
      published_history_state: "published", history_maintenance_stage: stage,
      history_maintenance_completed_units: 4401, history_maintenance_total_units: 4401,
      history_maintenance_elapsed_seconds: 903.2,
    },
  });
  assert.match(state.notReadyMessage(historyLoadingPayload, readiness).message, new RegExp(label));
  assert.match(state.notReadyMessage(historyLoadingPayload, readiness).message, /4401\/4401/);
  assert.match(state.notReadyMessage(historyLoadingPayload, readiness).message, /903/);
  assert.strictEqual(state.notReadyMessage(historyLoadingPayload, readiness).level, "idle");
}
assert(state, "dashboard state helpers were not exported into the test sandbox");
const unselectedLeader = {
  code: "688199", name: "久日新材", selected: false,
  action: "observe", action_reason: "industry_limit", scores: { final_score: 79.45 },
};
assert.strictEqual(
  state.detailItem({ strategy: "tomorrow", items: [], top_scores: [unselectedLeader] }, "688199").action_reason,
  "industry_limit",
);
assert.match(state.drawer(unselectedLeader, { strategy: "tomorrow" }), /未入池/);
assert.match(state.drawer(unselectedLeader, { strategy: "tomorrow" }), /超过行业集中度上限/);
const rankSnapshot = {
  strategy: "tomorrow",
  status: "ready",
  input_versions: {
    score_scale: "learned_rank_percentile_0_100",
    score_model_id: "learned_rank",
    execution_mode: "shadow",
    production_authority: "false",
  },
  selection_diagnostics: { maximum_final_score: 99.5, executable_threshold: 78, observation_floor: 73 },
};
const rankItem = {
  code: "600001", rank: 1, action: "observe", tier: "watch", review_outcome: "applied",
  scores: { local_score: 65, final_score: 99.5 },
};
assert.match(sandbox.window.TraderRender.tableDefinition(rankSnapshot).head, /本地评分 \/ 模型排名/);
const rankRow = sandbox.window.TraderRender.tableRows([rankItem], rankSnapshot);
assert.match(rankRow, /<b title="模型分是同轮排名百分位">模型 99\.50<\/b>/);
assert.match(rankRow, /<b>本地 65\.00<\/b> · 加减分暂无/);
assert.strictEqual((rankRow.match(/class="score-stack"[\s\S]*?<\/div>/)[0].match(/<span\b/g) || []).length, 2);
assert.doesNotMatch(rankRow.match(/class="score-stack"[\s\S]*?<\/div>/)[0], /风险复核/);
assert.match(rankRow, /class="reason-cell">[\s\S]*风险复核：已复核/);
const rankDrawer = state.drawer(rankItem, rankSnapshot);
assert.match(rankDrawer, /模型排序分/);
assert.match(rankDrawer, /本地评分/);
assert.match(rankDrawer, /65\.00/);
assert.match(rankDrawer, /99\.50/);
assert.match(rankDrawer, /排名百分位，不是上涨概率/);
assert.match(rankDrawer, /Shadow 仅供观察/);
assert(!rankDrawer.includes("最终评分仍为本地分"));
assert.match(state.drawer(rankItem, { strategy: "tomorrow", scoring_profile: "v1" }), /最终评分/);
assert(!state.drawer(rankItem, { strategy: "tomorrow", scoring_profile: "v1" }).includes("模型排序分"),
  "profile name alone must not reinterpret a historical score scale");
assert(!sandbox.window.TraderRender.tableDefinition({ ...rankSnapshot, strategy: "long" }).head.includes("模型排序"));
const rankEmpty = state.emptyRecommendationMessage(rankSnapshot, 0, null);
assert.match(rankEmpty, /排名百分位不与本地动作线比较/);
assert(!rankEmpty.includes("距离正式线"));
assert(!rankEmpty.includes("已达到正式线"));
const rankNotice = state.snapshotNotice(rankSnapshot, null);
assert.match(rankNotice.message, /Shadow/);
assert.match(rankNotice.message, /不计入正式推荐业绩/);
const productionRankSnapshot = {
  ...rankSnapshot,
  input_versions: { ...rankSnapshot.input_versions, execution_mode: "production", production_authority: "true" },
};
assert.strictEqual(sandbox.window.TraderRender.scorePresentation(productionRankSnapshot).shadow, false);
assert.match(sandbox.window.TraderRender.tableDefinition(productionRankSnapshot).head, /本地评分 \/ 模型排名/);
assert(!state.drawer(rankItem, productionRankSnapshot).includes("Shadow"));
assert(!JSON.stringify(state.snapshotNotice(productionRankSnapshot, null)).includes("Shadow"));
const v5Snapshot = {
  ...rankSnapshot,
  scoring_profile: "v5",
  input_versions: {
    score_scale: "model_prediction_percentile_0_100",
    score_model_id: "v5_industry_tra",
    score_model: "v5_industry_tra:model-hash",
    execution_mode: "production",
    production_authority: "true",
  },
};
const v5Item = {
  ...rankItem,
  action: "executable",
  action_reason: "threshold_met",
  scores: { local_score: 80, final_score: 95 },
};
assert.strictEqual(sandbox.window.TraderRender.scorePresentation(v5Snapshot).shadow, false);
assert.strictEqual(sandbox.window.TraderRender.scorePresentation(v5Snapshot).learnedRank, true);
assert.match(sandbox.window.TraderRender.tableDefinition(v5Snapshot).head, /本地评分 \/ 模型排名/);
const v5Row = sandbox.window.TraderRender.tableRows([v5Item], v5Snapshot);
assert.match(v5Row, /<b title="模型分是同轮排名百分位">模型 95\.00<\/b>/);
assert.match(v5Row, /<b>本地 80\.00<\/b> · 加减分暂无/);
assert.strictEqual((v5Row.match(/class="score-stack"[\s\S]*?<\/div>/)[0].match(/<span\b/g) || []).length, 2);
const v5Drawer = state.drawer(v5Item, v5Snapshot);
assert.match(v5Drawer, /模型排序分/);
assert(!v5Drawer.includes("Shadow 仅供观察"));
const v5Notice = state.snapshotNotice(v5Snapshot, null);
assert(!JSON.stringify(v5Notice).includes("Shadow"));
assert.strictEqual(sandbox.window.TraderRender.scorePresentation({
  ...v5Snapshot, input_versions: { score_scale: "weighted_evidence_quality_0_100" },
}).shadow, false, "profile name must not reinterpret historical V5 authority");
const nextCloseSnapshot = {
  strategy: "tomorrow",
  trade_date: "2026-08-14", observed_at: "2026-08-14T15:00:05+08:00",
  scoring_profile: "v2",
  prediction_target: { strategy: "tomorrow", threshold_bps: 500, identity: "next_close_gain_at_least_500_bps" },
  input_versions: { score_scale: "tomorrow_close_gain_probability_0_100", tomorrow_close_evidence: "official-close:fixture" },
};
const targetItem = {
  ...v5Item,
  scores: {
    local_score: 81,
    final_score: 64.32,
    target_probability: 0.6432,
    ledger: { weighted_base_score: 83, applied_bonus: 2, applied_risk_penalty: 4 },
  },
};
const nextCloseItem = { ...targetItem, scores: { ...targetItem.scores,
  model_signal_score: null, target_probability: undefined } };
const nextCloseRow = state.tableRows([nextCloseItem], nextCloseSnapshot);
const nextCloseScore = nextCloseRow.match(/class="score-stack"[\s\S]*?<\/div>/)[0];
const nextCloseHeading = sandbox.window.TraderRender.tableDefinition(nextCloseSnapshot).head;
const threeClassItem = { ...targetItem, scores: { ...targetItem.scores,
  downside_probability: 0, neutral_probability: 0.3568 } };
const threeClassRow = state.tableRows([threeClassItem], nextCloseSnapshot);
assert.deepStrictEqual(Array.from(threeClassRow.matchAll(/data-outcome="(\w+)"[^>]*>([\d.]+%)<svg/g),
  match => match.slice(1)), [["target", "64.32%"], ["neutral", "35.68%"], ["downside", "0.00%"]]);
assert.match(threeClassRow, /aria-label="下跌 0\.00%（＜0%）"/);
assert.match(threeClassRow, /aria-label="平盘或小涨 35\.68%（≥0% 且＜5%）"/);
assert.match(threeClassRow, /aria-label="收盘达标概率 64\.32%（≥5%）"/);
assert.match(state.drawer(threeClassItem, nextCloseSnapshot),
  /收盘达标概率[\s\S]*64\.32%[\s\S]*平盘或小涨概率[\s\S]*35\.68%[\s\S]*下跌概率[\s\S]*0\.00%/);
assert.doesNotMatch(nextCloseRow, /平盘或小涨/);
assert.match(nextCloseHeading, /模型排序分 \/ 收盘达标概率/);
assert.match(nextCloseScore, /<b title="模型排序分为达标预估值换算成0–100分">模型 64\.32<\/b> <b>本地 81\.00<\/b>/);
assert.match(nextCloseScore, /（基础 83\.00 \+2\.00 <em>−4\.00<\/em>）<\/span><span class="score-probabilities">/);
assert.match(nextCloseScore, /data-outcome="target"[^>]*>64\.32%<svg/);
assert.match(nextCloseScore, /title="本地评分 81\.00 · 基础分 83\.00 · 加分 \+2\.00 · 扣分 −4\.00"/);
assert.doesNotMatch(nextCloseScore.replace(/<[^>]*>/g, ""), /达标|≥|实际涨幅/);
const nextCloseDrawer = state.drawer(nextCloseItem, nextCloseSnapshot);
assert.match(nextCloseDrawer, /收盘达标概率<\/span><strong>64\.32%/);
assert.doesNotMatch(nextCloseDrawer, /涨幅目标|≥5%/);
const missingTomorrowScore = { ...nextCloseItem, scores: { ...nextCloseItem.scores, final_score: null } };
assert.match(state.tableRows([missingTomorrowScore], nextCloseSnapshot), /模型 -<\/b>.*data-outcome="target"[^>]*>-<svg/);
const unconfirmedSnapshot = { ...nextCloseSnapshot, input_versions: { score_scale: "tomorrow_close_gain_probability_0_100" } };
const intradayItem = { ...nextCloseItem, anchor_source_time: "2026-08-14T06:59:59Z",
  source_time: "2026-08-14T15:00:10+08:00" };
assert.match(state.tableRows([intradayItem], unconfirmedSnapshot), /盘中达标预估 64\.32%/);
assert.match(state.drawer(intradayItem, unconfirmedSnapshot), /盘中达标预估[\s\S]*缺少同时段历史校准证据/);
assert.match(state.drawer(nextCloseItem, unconfirmedSnapshot), /达标预估（时点待核）/);
assert.match(state.drawer({ ...intradayItem, anchor_source_time: "2026-08-13T10:00:00+08:00" }, unconfirmedSnapshot),
  /达标预估（时点待核）/);
assert.match(state.drawer(nextCloseItem, { ...unconfirmedSnapshot, run_mode: "preview",
  market_trade_date: "2026-08-14", market_as_of: "2026-08-14T15:00:00+08:00" }), /收盘达标概率/);

const localTomorrow = { ...nextCloseSnapshot, scoring_profile: "v1",
  input_versions: { ...nextCloseSnapshot.input_versions, score_scale: "weighted_evidence_quality_0_100" } };
const localItem = { ...targetItem, scores: { ...targetItem.scores, final_score: 81 } };
assert.match(sandbox.window.TraderRender.tableDefinition(localTomorrow).head, /最终评分 \/ 收盘达标概率/);
assert.match(state.tableRows([localItem], localTomorrow), /最终\/本地 81\.00<\/b>.*data-outcome="target"[^>]*>64\.32%<svg/);
assert.match(state.tableRows([{ ...localItem, scores: { final_score: 81 } }], localTomorrow), /收盘达标概率 -（≥5%）/);
assert.match(state.tableRows([targetItem], localTomorrow), /最终 64\.32<\/b> <b>本地 81\.00<\/b>/);
assert.match(state.tableRows([localItem], nextCloseSnapshot), /模型 81\.00<\/b> <b>本地 81\.00<\/b>/);
const localDetail = state.drawer(localItem, { ...localTomorrow, historical: true });
assert.match(localDetail, /最终评分<\/span><strong>81\.00/);
assert.match(localDetail, /收盘达标概率<\/span><strong>64\.32%/);
assert.match(localDetail, /席位按本地评分排序/);
assert.doesNotMatch(localDetail, /81\.00%|模型排序分|按模型达标预估排序/);
const liveLocal = { ...localTomorrow, input_versions: { score_scale: "weighted_evidence_quality_0_100" } };
const liveLocalItem = { ...localItem, anchor_source_time: intradayItem.anchor_source_time };
assert.match(state.drawer(liveLocalItem, liveLocal), /盘中达标预估[\s\S]*64\.32%[\s\S]*缺少同时段历史校准证据/);
const priorDetail = state.drawer(nextCloseItem, { ...nextCloseSnapshot, scoring_profile: "v1", historical: true });
assert.match(priorDetail, /收盘达标概率<\/span><strong>64\.32%/);
assert.doesNotMatch(priorDetail, /席位按本地评分排序/);
const recovered = { scoring_profile: "v1", historical: true, phase: "close_fallback",
  frozen: true, degraded_reasons: ["deepseek_pending"] };
assert.match(state.snapshotNotice({ ...localTomorrow, ...recovered }).message, /按本地评分排序.*按本地评分固化/);
assert.match(state.snapshotNotice({ ...nextCloseSnapshot, ...recovered }).message, /模型排序.*保留已固定的模型排序/);

const d25Target = { strategy: "d25", threshold_bps: 125 };
for (const [profile, scale, finalScore, scoreLabel, visibleLabel] of [
  ["v1", "weighted_evidence_quality_0_100", 81, "最终评分", "最终/本地"],
  ["v2", "model_prediction_percentile_0_100", 93.37, "模型排序分", "模型"],
  ["v3", "learned_rank_percentile_0_100", 93.37, "模型排序分", "模型"],
  ["v5", "model_prediction_percentile_0_100", 93.37, "模型排序分", "模型"],
]) {
  const d25Snapshot = { strategy: "d25", scoring_profile: profile, prediction_target: d25Target,
    input_versions: { score_scale: scale } };
  const item = { ...targetItem, scores: { ...targetItem.scores, final_score: finalScore } };
  const row = state.tableRows([item], d25Snapshot);
  const score = row.match(/class="score-stack"[\s\S]*?<\/div>/)[0];
  const heading = sandbox.window.TraderRender.tableDefinition(d25Snapshot).head;
  assert(heading.includes(`<th>${scoreLabel} / 达标概率</th>`));
  assert(score.includes(`>${visibleLabel} ${finalScore.toFixed(2)}</b>`));
  assert.match(score, /本地 81\.00<\/b>（基础 83\.00 \+2\.00 <em>−4\.00<\/em>）<\/span>/);
  assert.match(score, /aria-label="达标概率 64\.32%（≥1\.25%）">64\.32%<svg/);
  assert.doesNotMatch(score.replace(/<[^>]*>/g, ""), /≥|实际涨幅|本地\/模型/);
}

const noAdjustment = { ...targetItem, scores: { ...targetItem.scores,
  ledger: { weighted_base_score: 81, applied_bonus: 0, applied_risk_penalty: 0 } } };
assert.match(state.tableRows([noAdjustment], nextCloseSnapshot), /基础 81\.00 \+0\.00 <em>−0\.00<\/em>/);

const oldD25 = { ...v5Snapshot, strategy: "d25" };
assert.match(sandbox.window.TraderRender.tableDefinition(oldD25).head, /本地评分 \/ 模型排名/);
assert.match(state.tableRows([v5Item], oldD25), /<b title="模型分是同轮排名百分位">模型 95\.00<\/b>/);
for (const [profile, scale, label] of [
  ["v1", "learned_rank_percentile_0_100", "模型排序分"],
  ["v2", "weighted_evidence_quality_0_100", "最终评分"],
  ["v3", "weighted_evidence_quality_0_100", "最终评分"],
]) {
  const historical = { strategy: "d25", historical: true, scoring_profile: profile,
    prediction_target: d25Target, input_versions: { score_scale: scale } };
  assert.strictEqual(sandbox.window.TraderRender.scorePresentation(historical).finalLabel, label);
}

const settledItem = { ...targetItem, tomorrow_outcome: "hit", actual_return_pct: 5 };
const settledSnapshot = { ...nextCloseSnapshot, historical: true, items: [settledItem], outcome_summaries: [
  { tier: "recommend", target: nextCloseSnapshot.prediction_target, complete_count: 2, hit_count: 1, sample_count: 3 },
  { tier: "recommend", target: { threshold_bps: 625, identity: "next_close_gain_at_least_625_bps" },
    complete_count: 7, hit_count: 0, sample_count: 7 },
] };
const settledRow = state.tableRows([settledItem], settledSnapshot);
assert.match(settledRow, /正式结算">\+5\.00%[\s\S]*data-result="hit">命中/);
assert.doesNotMatch(settledRow, /≥5%|涨幅目标/);
{
  const gain = (21.01 / 20.01 - 1) * 100;
  const near = { ...settledItem, tomorrow_outcome: "miss", actual_return_pct: gain,
    performance: { status: "complete", high_pct: gain, closes: [
      { date: "2026-08-14", price: 20.01, gain_pct: 0 },
      { date: "2026-08-17", price: 21.01, gain_pct: gain },
    ] } };
  assert.match(state.tableRows([near], settledSnapshot), /正式结算">\+4\.9975%[\s\S]*未命中/);
  const detail = state.drawer(near, settledSnapshot);
  assert.match(detail, /未命中[\s\S]*次日涨幅 ≥ 5%[\s\S]*\+4\.9975%/);
  assert.doesNotMatch(detail, /\+5\.00%/);
  assert.match(state.tableRows([{ ...near, actual_return_pct: 4.999999 }], settledSnapshot), /低于5\.00%/);
  assert.match(state.tableRows([{ ...near, actual_return_pct: -0.001 }], settledSnapshot), /class="negative"[^>]*>-0\.001%/);
  assert.match(state.tableRows([{ ...near, actual_return_pct: null }], settledSnapshot), /正式结算">-<\/td>[\s\S]*未命中/);
}
const pendingRow = state.tableRows([{ ...settledItem, tomorrow_outcome: "pending" }], settledSnapshot);
assert.match(pendingRow, /待结算/);
assert.doesNotMatch(pendingRow, /实测/);
const nextTradingDay = { ...settledSnapshot, trade_date: "2026-12-18", prediction_dates: ["2026-12-21"] };
const quoteClose = { date: "2026-12-21", price: 105, gain_pct: 5 };
const friday = { date: "2026-12-18", price: 100, gain_pct: 0 };
const monday = { date: "2026-12-21", price: null, gain_pct: null };
const observed = { ...targetItem, tomorrow_outcome: "pending",
  performance: { status: "incomplete", closes: [friday, monday], quote_close: quoteClose } };
const observedRow = state.tableRows([observed], nextTradingDay);
assert.match(observedRow, /2026-12-21 · 收盘参考[^"]*">\+5\.00%<span[^>]*>收盘参考[\s\S]*待补日线/);
assert.doesNotMatch(observedRow, /data-result="(?:hit|miss)"/);
const observedDetail = state.drawer(observed, nextTradingDay);
assert.match(observedDetail, /次日涨幅 收盘参考[\s\S]*\+5\.00%[\s\S]*2026-12-21[\s\S]*105\.00/);
assert.doesNotMatch(observedDetail, /class="close-chart"/);
const retainedDay = { ...observed, performance: { ...observed.performance, retained_through: "2026-12-18" } };
assert.match(state.tableRows([retainedDay], nextTradingDay), /收盘参考[\s\S]*保留日线/);
assert.match(state.drawer(retainedDay, nextTradingDay), /日线更新失败，保留至 2026-12-18/);
for (const [change, expected] of [
  [{ quote_close: null }, /2026-12-21 · 缺少可比收盘行情">缺日线/],
  [{ quote_close: { ...quoteClose, date: "2026-12-22" } }, /缺日线/],
  [{ status: "loading", closes: [] }, /加载中/],
  [{ status: "anchor_mismatch" }, /待核[\s\S]*冻结价待核/],
  [{ status: "missing" }, /待核[\s\S]*缺冻结日行情/],
  [{ closes: [friday] }, /2026-12-21 · 等待对应交易日收盘">未到期/],
  [{ closes: [friday, { ...monday, price: 100, gain_pct: 0 }] }, /日线观察[^"]*">0\.00%/],
]) {
  const row = state.tableRows([{ ...observed, performance: { ...observed.performance, ...change } }], nextTradingDay);
  assert.match(row, expected);
  assert.doesNotMatch(row, /收盘参考/);
}
const formal = { ...observed, tomorrow_outcome: "miss", actual_return_pct: 4 };
assert.match(state.tableRows([formal], nextTradingDay), /正式结算">\+4\.00%[\s\S]*未命中/);
assert.doesNotMatch(state.drawer(formal, nextTradingDay), /收盘参考/);
const settledView = sandbox.window.TraderDashboardTest.renderSettlementTest(settledSnapshot);
assert.doesNotMatch(settledRow, /命中率|已结算|推荐 T\+/);
const dailySnapshot = { ...settledSnapshot, strategy: "d25", prediction_target: d25Target };
const dailyItem = { ...targetItem, d25_outcome: "pending", performance: {
  status: "incomplete", high_pct: 6, drawdown_pct: -2,
  closes: [0, 6, null, 4, 5, 5].map((gain_pct, i) => ({
    date: "2026-11-1" + i, price: gain_pct == null ? null : 100 + gain_pct, gain_pct,
  })),
} };
assert.match(state.tableRows([dailyItem], dailySnapshot), /日线观察[\s\S]*行情数据不足/);
assert.match(state.tableRows([dailyItem], { ...dailySnapshot, read_reasons: ["settlement_pending"] }), /正在读取结算/);
assert.match(state.tableRows([dailyItem], { ...dailySnapshot, prediction_target: null }), /历史未结算/);
const partialD25 = { ...dailyItem, performance: { status: "incomplete", closes: dailyItem.performance.closes.slice(0, 4) } };
assert.match(state.tableRows([partialD25], dailySnapshot), /缺日线[\s\S]*\+4\.00%[\s\S]*未到期[\s\S]*行情数据不足/);
const observedD25 = { ...dailyItem, performance: { status: "incomplete", quote_close: quoteClose,
  closes: [{ date: "2026-12-16", price: 100, gain_pct: 0 }, { date: "2026-12-17", price: 99, gain_pct: -1 }, friday, monday],
} };
const wednesdaySnapshot = { ...dailySnapshot, trade_date: "2026-12-16" };
assert.match(state.tableRows([observedD25], wednesdaySnapshot),
  /日线观察[^"]*">0\.00%[\s\S]*\+5\.00%<span[^>]*>收盘参考[\s\S]*未到期[\s\S]*平均涨幅[^"]*">-<\/td>[\s\S]*等待交易日/);
assert.match(state.drawer(observedD25, wednesdaySnapshot), /T\+2 日线观察[\s\S]*T\+3 收盘参考[\s\S]*T\+4[\s\S]*未到期/);
const thursdayD25 = { ...observedD25, performance: { ...observedD25.performance,
  closes: [{ date: "2026-12-17", price: 100, gain_pct: 0 }, friday, monday] } };
assert.match(state.drawer(thursdayD25, { ...dailySnapshot, trade_date: "2026-12-17" }), /T\+2 收盘参考[\s\S]*T\+3[\s\S]*未到期/);
const fridayD25 = state.tableRows([{ ...dailyItem, performance: observed.performance }], {
  ...dailySnapshot, trade_date: "2026-12-18", prediction_dates: ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"],
});
assert.match(fridayD25, /2026-12-22 · 等待对应交易日收盘">未到期<span[^>]*>12-22<\/span>/);
assert.doesNotMatch(fridayD25, /收盘参考|缺日线/);
const finalDaily = { ...dailyItem, d25_outcome: "miss", d25_returns_pct: [2, -1, 0, 1], actual_return_pct: 0.5 };
assert.match(state.tableRows([finalDaily], dailySnapshot), /\+2\.00%[\s\S]*-1\.00%[\s\S]*\+0\.50%[\s\S]*未命中/);
{
  const snapshot = { ...dailySnapshot, prediction_target: { strategy: "d25", threshold_bps: 100 } };
  const gain = (101.01 / 100.01 - 1) * 100;
  const near = { ...finalDaily, actual_return_pct: gain, d25_returns_pct: Array(4).fill(gain) };
  assert.strictEqual(state.tableRows([near], snapshot).match(/\+0\.9999%/g).length, 5);
  assert.match(state.drawer(near, snapshot), /未命中[\s\S]*四日平均涨幅<\/span><strong>\+0\.9999%/);
  const mixed = { ...finalDaily, actual_return_pct: 1.249999, d25_returns_pct: [1.25, 1.25, 1.25, 1.249996] };
  assert.match(state.tableRows([mixed], dailySnapshot), /正式结算">\+1\.25%[\s\S]*≈\+1\.25%[\s\S]*平均涨幅[^"]*">低于1\.25%/);
  const exact = { ...mixed, d25_outcome: "hit", actual_return_pct: 1.25, d25_returns_pct: Array(4).fill(1.25) };
  assert.match(state.tableRows([exact], dailySnapshot), /平均涨幅[^"]*">\+1\.25%[\s\S]*data-result="hit"/);
}
{
  const snapshot = { ...productionRankSnapshot, scoring_profile: "v3", strategy: "d25", prediction_target: d25Target };
  const avoided = { ...rankItem, selected: true, tier: "avoid", action: "unavailable", action_reason: "below_score_threshold",
    scores: { local_score: 69, final_score: 99 }, downside: { status: "observe", reasons: ["trend_breakdown"] } };
  assert.match(state.tableRows([avoided], snapshot), /回避[\s\S]*模型 99\.00[\s\S]*本地评分低于观察线/);
  assert.strictEqual(sandbox.window.TraderRender.pipelineReasonLabel(avoided.action_reason), "本地评分低于观察线");
  for (const historical of [false, true]) {
    const view = { ...snapshot, historical };
    const detail = state.drawer(avoided, view);
    assert.match(detail, /不可执行[\s\S]*下行保护<\/span><strong>触发[\s\S]*本地评分低于观察线/);
    const veto = state.drawer({ ...avoided, action_reason: "risk_veto" }, view);
    assert.match(veto, /不可执行[\s\S]*风险事实触发限制/);
    assert.doesNotMatch(detail + veto, /转观察|仅供观察/);
  }
  assert.match(state.drawer(avoided, { ...snapshot, historical: true, prediction_target: null }), /评分未达到执行门槛/);
  const guarded = { ...avoided, tier: "watch", action: "observe", action_reason: "downside_guard:trend_breakdown",
    scores: { local_score: 80, final_score: 99 } };
  assert.match(state.tableRows([guarded], snapshot), /关注[\s\S]*下行保护[\s\S]*仅供观察/);
  const unknownGuard = { ...guarded, action_reason: "downside_guard:constructor",
    downside: { ...guarded.downside, reasons: ["constructor"] } };
  assert.match(state.tableRows([unknownGuard], snapshot), /下行保护条件触发/);
  assert.strictEqual(state.drawer(unknownGuard, snapshot).split("下行保护条件触发").length, 3);
}
const dailyDetail = state.drawer(finalDaily, dailySnapshot);
assert.match(dailyDetail, /冻结排名[\s\S]*T\+5 结算[\s\S]*最大收盘回撤[\s\S]*累计涨幅/);
assert.match(dailyDetail, /<path d="M[^"]+M[^"]+"/);
assert.doesNotMatch(settledView.sixSeatMeta.textContent, /涨幅目标|≥/);
const liveView = sandbox.window.TraderDashboardTest.renderSettlementTest({ ...nextCloseSnapshot, items: [targetItem] });
assert.match(liveView.sixSeatMeta.textContent, /关注 1/);
assert.doesNotMatch(liveView.sixSeatMeta.textContent, /涨幅目标|≥/);
const rankPublication = summaryFixture();
state.renderPublicationStatus(rankPublication, rankSnapshot, null);
assert.strictEqual(rankPublication.publicationStatus.textContent, "Shadow 观察");
const previousQuerySelector = sandbox.document.querySelector;
sandbox.document.querySelector = () => ({ content: "v1" });
assert.strictEqual(sandbox.window.TraderDashboardTest.configuredScoringProfile(), "v1");
sandbox.document.querySelector = previousQuerySelector;
const configuredLongDetail = state.longGroupStaticFallbackPayload("pending");
assert.strictEqual(state.detailItem(configuredLongDetail, "600001").name, "配置名称");
assert.strictEqual(state.detailItem(configuredLongDetail, "600001").action, "observe");
const scoreOnlySummary = summaryFixture();
state.renderSummary(
  scoreOnlySummary,
  {
    status: "ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    observed_at: "2026-08-14T19:53:30+08:00",
    frozen: true,
    score_status: "scored",
    input_versions: { score_scale: "weighted_evidence_quality_0_100" },
    coverage: { candidate_count: 57, evaluated_count: 57, rejected_count: 57 },
    items: [],
    selection_diagnostics: {
      maximum_final_score: 55,
      executable_threshold: 78,
      observation_floor: 73,
      empty_reason: "score_below_observation_floor",
    },
  },
  [],
  "closed",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {},
);
assert.strictEqual(scoreOnlySummary.inputQualityScoreTime.textContent, "评分于 19:53:30 完成");
for (const restart of [false, true]) {
  const summary = summaryFixture();
  const payload = { status: "ready", strategy: "d25", trade_date: "2026-10-20", items: [] };
  const status = { scoring_profile: { maintenance: [{
    strategy: "d25", owned: true, restart_required: restart, publication_observation_failure: "d25_probability_target_mismatch",
  }] } };
  state.renderSummary(summary, payload, [], "closed", null, sandbox.window.TraderSelection, sandbox.window.TraderRender, status);
  assert(summary.publicationMeta.textContent.includes(restart ? "重启后该模型将不可用" : "缺少与当前目标匹配的模型"));
  assert(!summary.publicationMeta.textContent.includes("重启后采用"));
}
for (const [failure, message] of [
  ["tomorrow_probability_training_contract_mismatch", "需要重新训练"], ["publication_busy", "等待发布完成"],
]) {
  const summary = summaryFixture();
  const payload = { status: "ready", strategy: "tomorrow", trade_date: "2026-10-20", items: [] };
  const status = { scoring_profile: { maintenance: [{
    strategy: "tomorrow", owned: true, restart_required: true, publication_observation_failure: failure,
  }] } };
  state.renderSummary(summary, payload, [], "closed", null, sandbox.window.TraderSelection, sandbox.window.TraderRender, status);
  assert(summary.publicationMeta.textContent.includes(message));
  assert(!summary.publicationMeta.textContent.includes("重启后采用"));
}
for (const [coverageState, message] of [
  ["expiring", "D25 预测日期即将不足"], ["d25_incomplete", "2026-12-28 的 D25 预测日期不全"],
  ["windows_incomplete", "Tomorrow 和 D25 均缺预测日期"], ["unavailable", "已不可用"],
]) {
  const summary = summaryFixture();
  const calendar = { state: coverageState, through: "2026-12-31", signal_date: "2026-12-28" };
  const status = { market_data: { restart_required: true, reference_publication: { calendar } } };
  const draw = (extra) => state.renderSummary(summary,
    { status: "ready", strategy: "tomorrow", frozen: true, items: [], ...extra }, [], "closed", null,
    sandbox.window.TraderSelection, sandbox.window.TraderRender, status);
  draw({});
  assert.strictEqual(summary.publicationStatus.textContent, "已冻结");
  assert(summary.publicationMeta.textContent.includes("当前交易日历截至 2026-12-31"));
  assert.strictEqual(summary.publicationMeta.className, "calendar-warning");
  assert(summary.publicationMeta.textContent.includes(message) && summary.publicationMeta.title.includes("重启后采用"));
  for (const extra of [{ historical: true }, { view: "history" }, { strategy: "long" }]) {
    draw(extra);
    assert.strictEqual(summary.publicationMeta.className, "");
    assert(!summary.publicationMeta.textContent.includes("交易日历"));
  }
  calendar.state = "ready";
  draw({ strategy: "d25" });
  assert(!summary.publicationMeta.textContent.includes("交易日历") && !summary.publicationMeta.title.includes("交易日历"));
}
for (const historical of [false, true]) {
  for (const status of [
    { market_data: { restart_required: true } },
    { scoring_profile: { maintenance: [{ restart_required: true }] } },
  ]) {
    const summary = summaryFixture();
    const payload = { status: "ready", strategy: "tomorrow", historical, trade_date: "2026-10-20", items: [] };
    state.renderSummary(summary, payload, [], "closed", null,
      sandbox.window.TraderSelection, sandbox.window.TraderRender, status);
    assert.strictEqual(summary.publicationMeta.textContent.includes("重启后采用"), !historical);
    state.renderSummary(summary, payload, [], "closed", null,
      sandbox.window.TraderSelection, sandbox.window.TraderRender, {});
    assert(!summary.publicationMeta.textContent.includes("重启后采用"));
  }
}
assert.strictEqual(
  sandbox.window.TraderDashboardDiagnostics.snapshot().webSnapshotRetentionMs,
  35000,
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.statusPayloadCompatibility({ status: "running", runtime_started: "true" }))),
  { compatible: false, reason: "status_shape_invalid" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.statusPayloadCompatibility({
    status: "running", runtime_started: true, runtime_version: "actual-runtime", strategies: {},
  }))),
  { compatible: true, reason: "" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.freezePayloadCompatibility({ strategy: "tomorrow", items: {} }))),
  { compatible: false, reason: "freeze_shape_invalid" },
);
const unreadableStatus = {
  status: "degraded", runtime_started: true, runtime_version: null, strategies: {},
  degraded_reasons: ["runtime_status_unavailable"],
};
assert.deepStrictEqual(JSON.parse(JSON.stringify(state.statusPayloadCompatibility(unreadableStatus))),
  { compatible: true, reason: "runtime_status_unavailable" });
for (const malformed of [{ status: "running" }, { runtime_version: "" }, { degraded_reasons: [] }, { strategies: [] }]) {
  assert.strictEqual(state.statusPayloadCompatibility({ ...unreadableStatus, ...malformed }).compatible, false);
}
assert(patchesSource.includes("draft: null,"), "formal recommendation patches must clear observation drafts");
assert(
  source.includes("loadRecommendations, loadStatus, applyRecommendationPatch, applyRecommendationBatch, applyOverlayPatch"),
  "dashboard must inject the direct recommendation patch handler into the SSE controller",
);
assert(
  streamSource.includes("applyRecommendationPatch(payload)"),
  "freeze SSE must render its replacement patch without an unconditional snapshot GET",
);
assert.strictEqual(state.formatDurationHms(0), "0秒");
assert.strictEqual(state.formatDurationHms(-1), "0秒");
assert.strictEqual(state.formatDurationHms(Number.NaN), "0秒");
assert.strictEqual(state.formatDurationHms(59), "59秒");
assert.strictEqual(state.formatDurationHms(60), "1分 0秒");
assert.strictEqual(state.formatDurationHms(3599), "59分 59秒");
assert.strictEqual(state.formatDurationHms(3600), "1时 0分 0秒");
assert.strictEqual(state.formatDurationHms(95580), "26时 33分 0秒");
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.quoteAvailabilitySummary([
    {
      code: "600001",
      name: "完整股票",
      industry: "银行",
      price: 10.5,
      pct_change: 0,
      source: "tencent",
      source_time: "2026-08-14T10:00:00+08:00",
      quote_status: "live",
    },
    {
      code: "600002",
      name: "",
      industry: "银行",
      price: 11.5,
      pct_change: 1.2,
      source: "tencent",
      source_time: "2026-08-14T10:00:01+08:00",
      quote_status: "retained",
    },
    {
      code: "600003",
      name: "缺行情股票",
      industry: "银行",
      price: null,
      pct_change: null,
      source: "long_watchlist",
      source_time: null,
      quote_status: "missing",
    },
  ]))),
  { total: 3, available: 2, quoteMissing: 1 },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.quoteAvailabilitySummary([]))),
  { total: 0, available: 0, quoteMissing: 0 },
);
function summaryFixture() {
  return {
    inputQualityStatus: { textContent: "" },
    inputQualityMeta: { textContent: "" },
    inputQualityBlockers: { textContent: "" },
    inputQualityDegradations: { textContent: "" },
    inputQualityStages: { textContent: "" },
    funnelStatus: { textContent: "" },
    funnelStages: { textContent: "" },
    funnelMeta: { textContent: "" },
    sixSeatStatus: { textContent: "" },
    sixSeatMeta: { textContent: "" },
    quoteSource: { textContent: "" },
    quoteAge: { textContent: "" },
    quoteTime: { textContent: "" },
    quoteFreshness: { dataset: {} },
    budgetStatus: { textContent: "" },
    budgetMeta: { textContent: "" },
    inputQualityStrategy: { textContent: "" },
    inputQualityScoreTime: { textContent: "" },
    publicationStatus: { textContent: "" },
    publicationMeta: { textContent: "" },
    observationStageList: { innerHTML: "" },
  };
}
const modelBlockedPayload = { status: "not_ready", strategy: "tomorrow", view: "current", items: [] };
const modelBlockedRuntime = {
  run_mode: "preview", preview_state: "failed", preview_error: "production_model_contract_conflict",
  market_trade_date: "2026-10-23", preview_started_at: "2026-10-24T16:00:00+08:00",
  market_data: { latest_source: "unavailable", candidate_quote_cache_entries: 0, candidate_quote_age: { sample_count: 0 } },
};
function renderModelBlockedSummary(runtime, payload = modelBlockedPayload, firstVisible = null) {
  const elements = summaryFixture();
  state.renderSummary(elements, payload, [], "closed", firstVisible ? [firstVisible] : [],
    sandbox.window.TraderSelection, sandbox.window.TraderRender, runtime);
  return elements;
}
for (const reason of ["missing", "corrupt", "integrity_conflict", "contract_conflict", "publication_busy", "dependency_missing"]) {
  for (const strategy of ["tomorrow", "d25"]) {
    const summary = renderModelBlockedSummary(
      { ...modelBlockedRuntime, preview_error: `production_model_${reason}` },
      { ...modelBlockedPayload, strategy },
    );
    assert.strictEqual(summary.quoteSource.textContent, "行情尚未准备");
    assert.strictEqual(summary.inputQualityScoreTime.textContent, "模型未就绪，预览已阻断");
    assert.strictEqual(summary.publicationStatus.textContent, "测试预览 · 已阻塞");
  }
}
const cachedQuoteRuntime = { ...modelBlockedRuntime, market_data: {
  latest_source: "unavailable", candidate_quote_latest_source: "tencent", candidate_quote_cache_entries: 1,
  candidate_quote_age: { sample_count: 1, latest_source_time: "2026-10-23T15:00:00+08:00" },
} };
assert.strictEqual(renderModelBlockedSummary(cachedQuoteRuntime).quoteSource.textContent, "腾讯行情");
assert.strictEqual(renderModelBlockedSummary(cachedQuoteRuntime).inputQualityScoreTime.textContent,
  "模型未就绪，预览已阻断");
assert.strictEqual(renderModelBlockedSummary(modelBlockedRuntime, modelBlockedPayload, {
  source: "tencent", source_time: "2026-10-23T15:00:00+08:00",
}).quoteSource.textContent, "腾讯行情");
for (const runtime of [
  { ...modelBlockedRuntime, preview_error: "quote_timeout" },
  { ...modelBlockedRuntime, preview_error: "production_model_features_missing" },
  { ...modelBlockedRuntime, preview_state: "waiting_inputs" },
  { ...modelBlockedRuntime, run_mode: "production" },
]) {
  const summary = renderModelBlockedSummary(runtime);
  assert.strictEqual(summary.quoteSource.textContent, "行情暂不可用");
  assert(!summary.inputQualityScoreTime.textContent.includes("预览已阻断"));
}
for (const payload of [
  { ...modelBlockedPayload, strategy: "long" },
  { ...modelBlockedPayload, historical: true, view: "history" },
  { ...modelBlockedPayload, status: "ready" },
]) {
  const summary = renderModelBlockedSummary(modelBlockedRuntime, payload);
  assert.notStrictEqual(summary.quoteSource.textContent, "行情尚未准备");
  assert(!summary.inputQualityScoreTime.textContent.includes("预览已阻断"));
}
const switchingElements = {
  ...summaryFixture(),
  recommendationTable: { classList: { remove() {}, add() {} } },
  tableColumns: { innerHTML: "" },
  tableHead: { innerHTML: "" },
  tableBody: { innerHTML: "" },
  longStockHeader: { hidden: false },
  longSidebar: { hidden: false },
  longScopeTabs: { hidden: false },
  resultLayout: { dataset: {}, classList: { toggle() {} } },
};
switchingElements.budgetStatus.textContent = "旧策略预算";
const switchState = { strategy: "d25", payload: null };
const switchRenderer = sandbox.window.TraderStatusView.createDashboardStateRenderer(
  switchingElements, switchState, sandbox.window.TraderSelection, sandbox.window.TraderRender,
);
switchRenderer.renderLoadingState();
assert.strictEqual(switchingElements.quoteSource.textContent, "行情待确认");
assert.strictEqual((switchingElements.observationStageList.innerHTML.match(/class="observation-stage"/g) || []).length, 11);
assert.strictEqual(switchingElements.budgetStatus.textContent, "—");
assert.ok(switchingElements.tableHead.innerHTML.includes("<th>排名</th><th>状态</th><th>股票</th>"));
assert.strictEqual(switchingElements.longStockHeader.hidden, true);
switchRenderer.renderHistoryState("d25", "2026-10-13", "missing");
assert.strictEqual((switchingElements.observationStageList.innerHTML.match(/class="observation-stage"/g) || []).length, 11);
assert.ok(switchingElements.tableHead.innerHTML.includes("<th>排名</th><th>动作</th><th>股票</th>"));
assert.ok(switchingElements.tableHead.innerHTML.includes("<th>T+5</th>"));
switchRenderer.renderHistoryState("d25", "2026-10-13", "pending");
assert.strictEqual(switchingElements.publicationMeta.textContent, "正在读取历史榜单");
assert.strictEqual(switchingElements.sixSeatStatus.textContent, "正在读取");
switchRenderer.renderHistoryState("d25", "2026-10-13", "unavailable");
assert.strictEqual(switchingElements.publicationMeta.textContent, "历史榜单暂不可读");
assert.doesNotMatch(switchingElements.sixSeatMeta.textContent, /0/);
const stageKeys = ["local_data", "static_filter", "dynamic_market", "dynamic_filter", "market_features",
  "model_filter", "local_score", "local_risk", "fixed_selection", "risk_review", "action_publish"];
const outputs = [5289, 4000, 4000, 390, 380, 370, 370, 370, 6, 6, 6];
const stageSnapshots = stageKeys.map((stage, index) => ({
  stage, state: "ready", input_count: index ? outputs[index - 1] : 5289, output_count: outputs[index],
  input_batch_id: "round-a:" + index, output_batch_id: "round-a:" + (index + 1),
  rejected_count: index > 0 && index !== 8 ? outputs[index - 1] - outputs[index] : 0,
  pending_count: 0, failed_count: 0, not_selected_count: index === 8 ? 364 : 0,
  latency_ms: [135, 0, 1250, null][index % 4], reasons: [],
  as_of: "2026-08-14T09:15:00+08:00",
  operation_durations: index === 0 ? [{ operation: "cache_reuse", duration_ms: 135 }]
    : index === 1 ? [{ operation: "startup_reuse", duration_ms: null }] : [],
}));
stageSnapshots[1].reasons = [{ code: "historical_st_unverified", count: 3307, severity: "info" }];
const pipelineFixture = {
  current_stage: "action_publish", elapsed_ms: 2000, stage_snapshots: stageSnapshots,
  stages: stageSnapshots.map((stage) => ({ ...stage, key: stage.stage, state: "completed",
    facets: stage.stage === "action_publish" ? [
      { key: "action_executable", count: 3 }, { key: "action_observe", count: 2 },
      { key: "action_unavailable", count: 1 },
    ] : [], reason_counts: [] })),
};
const publishedPayload = { status: "ready", strategy: "tomorrow", trade_date: "2026-08-14",
  freeze_version: "freeze:tomorrow:immutable", content_hash: "hash-a",
  coverage: { evaluated_count: 370 }, items: [], pipeline: pipelineFixture };
const matchingReceipt = { operation: "formal_write", strategy: "tomorrow", trade_date: "2026-08-14",
  state: "failed", input_count: 1, output_count: 0, rejected_count: 0, pending_count: 0, failed_count: 1,
  latency_ms: 125, reasons: [{ code: "io_oserror", count: 1 }],
  freeze_version: "freeze:tomorrow:immutable", content_hash: "hash-a",
  source_health: { state: "unavailable", age_seconds: 20 } };
const canonicalObservationElements = summaryFixture();
const renderPublished = (receipts, extra = {}) => state.renderSummary(
  canonicalObservationElements, publishedPayload, [], "open", null,
  sandbox.window.TraderSelection, sandbox.window.TraderRender,
  { scheduler: { publication_io: receipts, ...extra } },
);
renderPublished([matchingReceipt, { ...matchingReceipt, operation: "checkpoint_consume", content_hash: "old-hash" }]);
assert.strictEqual((canonicalObservationElements.observationStageList.innerHTML.match(/class="observation-stage"/g) || []).length, 11);
for (const value of ["135 ms", "1.25 s", "0 ms", "未测量", "未入选 364", "固定评分前六",
  "本轮缓存复用 135 ms", "沿用启动结果", "本轮未重新执行", "文件或数据库读写失败（1次）",
  "资格与过滤说明：历史 ST 未核实，已放行（3307只）"]) {
  assert(canonicalObservationElements.observationStageList.innerHTML.includes(value), value);
}
assert(canonicalObservationElements.funnelStages.textContent.includes("本轮至决策 2.00 s"));
assert(canonicalObservationElements.observationStageList.innerHTML.includes('data-publication-operation="formal_write"'));
assert(!canonicalObservationElements.observationStageList.innerHTML.includes('data-publication-operation="checkpoint_consume"'));
assert.match(canonicalObservationElements.observationStageList.innerHTML,
  /<button class="observation-stage-toggle"[^>]*aria-expanded="false"/);
renderPublished([{ ...matchingReceipt, freeze_version: "old-round" }]);
assert(!canonicalObservationElements.observationStageList.innerHTML.includes('data-publication-operation="formal_write"'));
renderPublished([{ ...matchingReceipt, trade_date: "2026-08-13" }]);
assert(!canonicalObservationElements.observationStageList.innerHTML.includes('data-publication-operation="formal_write"'));
renderPublished([{ ...matchingReceipt, state: "ready", failed_count: 0, output_count: 1, reasons: [] }], {
  input_quality: { tomorrow: { summary: { trade_date: publishedPayload.trade_date },
    stage_snapshots: [{ output_batch_id: "round-b" }] } },
});
assert(canonicalObservationElements.funnelStages.textContent.includes("新输入轮正在处理"));
assert(canonicalObservationElements.observationStageList.innerHTML.includes("未入选 364"));
assert(!canonicalObservationElements.observationStageList.innerHTML.includes("文件或数据库读写失败"));

// Closing time must not remove the chain when no freeze has been published.
const pendingClosePayload = {
  status: "not_ready", strategy: "tomorrow", trade_date: "2026-08-14", frozen: false,
  coverage: {}, items: [],
};
const closeChainElements = summaryFixture();
const renderCloseChain = (payload, quality = null) => state.renderSummary(
  closeChainElements, payload, [], "closed_market", null,
  sandbox.window.TraderSelection, sandbox.window.TraderRender,
  { phase: "after_close", scheduler: { input_quality: quality ? { tomorrow: quality } : {} } },
);
const chainCount = () => (closeChainElements.observationStageList.innerHTML.match(/class="observation-stage"/g) || []).length;
renderCloseChain(pendingClosePayload);
assert.strictEqual(chainCount(), 11);
assert(closeChainElements.observationStageList.innerHTML.includes("淘汰 — · 待补 — · 失败 —"));
assert(closeChainElements.observationStageList.innerHTML.includes("缺失字段不代表零"));
const pendingQuality = {
  summary: { trade_date: "2026-08-14" },
  stage_snapshots: stageSnapshots.slice(0, 3), pipeline: pipelineFixture,
};
renderCloseChain(pendingClosePayload, pendingQuality);
assert.strictEqual(chainCount(), 11);
assert(closeChainElements.observationStageList.innerHTML.includes("4000 → 4000"));
renderCloseChain(pendingClosePayload, {
  ...pendingQuality,
  stage_snapshots: pendingQuality.stage_snapshots.map((stage) => stage.stage === "dynamic_market"
    ? { ...stage, output_count: 3333 } : stage),
});
assert(closeChainElements.observationStageList.innerHTML.includes("4000 → 3333"));
renderCloseChain(pendingClosePayload, { ...pendingQuality, summary: { trade_date: "2026-08-13" } });
assert.strictEqual(chainCount(), 11);
assert(!closeChainElements.observationStageList.innerHTML.includes("4000"));
const frozenClosePayload = { ...publishedPayload, frozen: true };
renderCloseChain(frozenClosePayload, pendingQuality);
assert.strictEqual(chainCount(), 11);
assert(closeChainElements.observationStageList.innerHTML.includes("未入选 364"));
assert(!closeChainElements.observationStageList.innerHTML.includes("3333"));
renderCloseChain({ ...frozenClosePayload, historical: true }, pendingQuality);
assert.strictEqual(chainCount(), 11);
renderCloseChain({ ...pendingClosePayload, historical: true }, pendingQuality);
assert.strictEqual(chainCount(), 11);
assert(!closeChainElements.observationStageList.innerHTML.includes("4000"));
const nextRoundQuality = {
  ...pendingQuality, stage_snapshots: [{ ...stageSnapshots[0], output_batch_id: "round-b" }],
};
renderCloseChain(publishedPayload, nextRoundQuality);
assert(closeChainElements.funnelStages.textContent.includes("新输入轮正在处理"));
for (const payload of [frozenClosePayload, { ...publishedPayload, historical: true },
  { ...publishedPayload, view: "history" }]) {
  renderCloseChain(payload, nextRoundQuality);
  assert(!closeChainElements.funnelStages.textContent.includes("新输入轮正在处理"),
    "frozen and historical chains must not display a current scoring round");
  assert(closeChainElements.observationStageList.innerHTML.includes("未入选 364"));
}
renderCloseChain(publishedPayload, {
  ...nextRoundQuality, summary: { trade_date: "2026-08-13" },
});
assert(!closeChainElements.funnelStages.textContent.includes("新输入轮正在处理"),
  "a different trade date must not appear as the next round");
const selectableObservationElements = summaryFixture();
const missingModelElements = summaryFixture();
state.renderObservationStages(missingModelElements, stageSnapshots.map((stage) => stage.stage === "model_filter"
  ? { ...stage, state: "not_ready", input_count: 1401, output_count: 0, rejected_count: 0,
      pending_count: 1401, failed_count: 0, not_selected_count: 0, latency_ms: 1570,
      reasons: [{ code: "history_model_date_mismatch", count: 1401 }] }
  : stage), pipelineFixture, false, []);
assert(missingModelElements.observationStageList.innerHTML.includes("模型输入未就绪"));
assert(missingModelElements.observationStageList.innerHTML.includes("淘汰 0 · 待补 1401 · 失败 0"));
assert(missingModelElements.observationStageList.innerHTML.includes("模型历史截止日期不匹配"));
state.renderObservationStages(selectableObservationElements, stageSnapshots, pipelineFixture, false, []);
selectableObservationElements.observationStageList.querySelectorAll = () => [{ dataset: { stageKeys: "dynamic_filter" } }];
state.renderObservationStages(selectableObservationElements, stageSnapshots, pipelineFixture, false, []);
assert.match(selectableObservationElements.observationStageList.innerHTML,
  /class="observation-stage is-expanded"[^>]*data-stage-keys="dynamic_filter"[\s\S]*?aria-expanded="true"/);
const selectedMarkup = selectableObservationElements.observationStageList.innerHTML;
selectableObservationElements.observationStageList.contains = () => true;
sandbox.window.getSelection = () => ({ isCollapsed: false, anchorNode: {}, focusNode: {} });
state.renderObservationStages(selectableObservationElements, [], null, false, []);
assert.strictEqual(selectableObservationElements.observationStageList.innerHTML, selectedMarkup);
delete sandbox.window.getSelection;
assert.strictEqual(state.pipelineFunnelSummary(stageSnapshots, 3, 2),
  "荐股链路 5289→4000→4000→390→380→370→370→370→6→6→6 · 正式 3 · 观察 2");
assert.strictEqual(state.pipelineFunnelSummary([{ state: "not_ready", output_count: 0 }], 0, "已关闭"), null);
assert(state.inputPipelineDetails(pipelineFixture).includes("模型过滤 380→370"));
assert(state.freezePipelineDetails(pipelineFixture).includes("固定评分前六 370→6"));
assert.strictEqual(sandbox.window.TraderRender.pipelineReasonLabel("<script>alert(1)</script>"), "原因说明暂未提供");
const legacyElements = summaryFixture();
state.renderObservationStages(legacyElements, [{ stage: "data_source", output_count: 800 }], null, false, []);
assert(legacyElements.observationStageList.innerHTML.includes("历史记录按原协议只读"));
state.renderObservationStages(legacyElements, stageSnapshots, pipelineFixture, true, []);
assert(legacyElements.observationStageList.innerHTML.includes("长期固定观察池不经过"));
const summaryElements = summaryFixture();
state.renderSummary(
  summaryElements,
  {
    status: "ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    frozen: false,
    score_status: "scored",
    coverage: { candidate_count: 120, evaluated_count: 80, rejected_count: 40 },
  },
  [
    {
      code: "600002", name: "观察股票", industry: "证券", action: "observe",
      price: null, pct_change: null, source: "freeze", source_time: "2026-08-14T09:59:00+08:00",
      scores: { final_score: 75 },
    },
    {
      code: "600001", name: "正式股票", industry: "银行", action: "executable",
      price: 10, pct_change: 1, source: "tencent", source_time: "2026-08-14T10:00:00+08:00",
      scores: { final_score: 82 },
    },
  ],
  "open",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  { deepseek_budget: { limit: 168, used: 2, remaining: 166 } },
);
assert.strictEqual(summaryElements.inputQualityStatus.textContent, "已评分 80 / 总体 120");
assert.strictEqual(summaryElements.inputQualityMeta.textContent, "最高 82.00 · 阶段范围与门槛未保存");
assert.strictEqual(summaryElements.funnelStatus.textContent, "阶段观测不可用");
assert.strictEqual(summaryElements.funnelStages.textContent, "旧快照未保存逐阶段运行观测；不以聚合计数拼接漏斗");
assert.strictEqual(summaryElements.inputQualityStrategy.textContent, "明天");
assert.strictEqual(summaryElements.inputQualityScoreTime.textContent, "评分时间不可用");
assert.strictEqual(summaryElements.publicationStatus.textContent, "实时滚动");
assert.strictEqual(summaryElements.publicationMeta.textContent, "明天 15:00 固化");
const persistedPipelineElements = summaryFixture();
state.renderSummary(
  persistedPipelineElements,
  {
    status: "ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    frozen: true,
    observed_at: "2026-08-14T14:48:00+08:00",
    score_status: "scored",
    coverage: { candidate_count: 5289, evaluated_count: 110, rejected_count: 5093 },
    selection_diagnostics: { maximum_final_score: 65.42 },
    pipeline: pipelineFixture,
  },
  [],
  "closed",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  { scheduler: { input_quality: {} }, deepseek_budget: { limit: 168, used: 0, remaining: 168 } },
);
assert.strictEqual(persistedPipelineElements.inputQualityStatus.textContent, "已发布轮 · 评分 370");
assert.ok(persistedPipelineElements.inputQualityStages.textContent.includes("本地资料加载 5289"));
assert.ok(persistedPipelineElements.inputQualityStages.textContent.includes("动态过滤 4000→390"));
assert.ok(persistedPipelineElements.inputQualityStages.textContent.includes("模型过滤 380→370"));
assert.strictEqual(persistedPipelineElements.funnelStatus.textContent, "已发布本地结果");
assert.ok(!persistedPipelineElements.funnelStages.textContent.includes("模型成本门"));
assert.ok(!persistedPipelineElements.funnelStages.textContent.includes("最终入池"));
state.renderSummary(
  summaryElements,
  {
    status: "ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    frozen: false,
    score_status: "scored",
    coverage: { candidate_count: 120, evaluated_count: 80, rejected_count: 40 },
  },
  [{
    code: "600001", name: "正式股票", industry: "银行", action: "executable",
    price: 10, pct_change: 1, source: "tencent", source_time: "2026-08-14T10:00:00+08:00",
    scores: { final_score: 82 },
  }],
  "open",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {
    scheduler: {
      input_quality: {
        tomorrow: {
          candidate_count: 120,
          candidate_scored_count: 80,
          pipeline: { current_stage: "evidence_score", stages: [
            { key: "input_coverage", state: "completed", input_count: 120, output_count: null, facets: [
              { key: "candidate_features", count: 120, total: 120 },
              { key: "security_master", count: 118, total: 120 },
              { key: "history", count: 96, total: 120 },
            ] },
            { key: "evidence_score", state: "completed", input_count: 120, output_count: 80 },
          ] },
          summary: { trade_date: "2026-08-14", quote_total_count: 120, quote_covered_count: 120 },
          candidate_optional_reason_counts: { cross_source_deviation: 3 },
        },
      },
    },
  },
);
assert.strictEqual(summaryElements.inputQualityStatus.textContent, "已评分 80 / 总体 120");
assert.strictEqual(summaryElements.funnelStatus.textContent, "阶段观测不可用");
assert.ok(!summaryElements.inputQualityMeta.textContent.includes("历史 96"));
assert.ok(!summaryElements.inputQualityBlockers.textContent.includes("历史不足 24"));
assert.ok(!summaryElements.inputQualityDegradations.textContent.includes("跨源价格偏差 3"));
state.renderSummary(
  summaryElements,
  {
    status: "not_ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    frozen: false,
    score_status: "scored",
    coverage: { candidate_count: 0, evaluated_count: 0, rejected_count: 0 },
    items: [],
  },
  [],
  "open",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {
    deepseek_budget: { used: 0, remaining: 168, planned_limit: 71 },
    market_data: {
      security_master: {
        provider: "free_market+production_calendar",
        tushare_required: false,
      },
    },
    scheduler: {
      input_quality: {
        tomorrow: {
          status: "not_ready",
          candidate_optional_reason_counts: {
            missing_listing_date: 240,
            board_identity_degraded: 240,
          },
          pipeline: { current_stage: "concentration", stages: [
            { key: "dynamic_filter", state: "completed", input_count: 576, output_count: 360,
              facets: [{ key: "filter_reject", count: 216, total: 576 }] },
            { key: "candidate_refresh", state: "completed", input_count: 360, output_count: 360 },
            { key: "input_coverage", state: "degraded", input_count: 360, output_count: null, facets: [
              { key: "candidate_features", count: 360, total: 360 },
              { key: "security_master", count: 120, total: 360 },
              { key: "history", count: 78, total: 360 },
            ] },
            { key: "evidence_score", state: "completed", input_count: 360, output_count: 56 },
            { key: "fusion", state: "completed", input_count: 56, output_count: 56,
              metric_ranges: [{ metric: "final_score", minimum: 41.25, maximum: 74.25 }] },
            { key: "action_gate", state: "completed", input_count: 56, output_count: 4, facets: [
              { key: "action_executable", count: 2, total: 56 },
              { key: "action_observe", count: 2, total: 56 },
            ] },
            { key: "concentration", state: "completed", input_count: 4, output_count: 4, facets: [
              { key: "selected_executable", count: 2, total: 4 },
              { key: "selected_observe", count: 2, total: 4 },
            ] },
          ] },
          summary: {
            trade_date: "2026-08-14",
            quote_total_count: 360,
            quote_covered_count: 360,
            quote_missing_count: 0,
            security_identity_missing_count: 240,
            latest_quote_source: "tencent",
            latest_quote_source_time: "2026-08-14T10:00:00+08:00",
            highest_final_score: 74.25,
          },
        },
      },
    },
  },
);
assert.strictEqual(summaryElements.inputQualityStatus.textContent, "尚无已发布轮");
assert.strictEqual(summaryElements.funnelStatus.textContent, "尚无已发布轮");
assert(!summaryElements.funnelMeta.textContent.includes("360"));
assert.strictEqual(summaryElements.quoteSource.textContent, "腾讯行情");
assert.strictEqual(summaryElements.budgetStatus.textContent, "0 / 168");
assert.strictEqual(summaryElements.budgetMeta.textContent, "已用 / 剩余 · 上限 168 · 复核 0/0");
state.renderSummary(
  summaryElements,
  {
    status: "not_ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    frozen: false,
    score_status: "scored",
    coverage: {},
    items: [],
    draft: null,
  },
  [],
  "warming",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {
    deepseek_budget: { used: 0, remaining: 168, limit: 168 },
    market_data: {
      latest_source: "eastmoney",
      candidate_quote_latest_source: "tencent",
      candidate_quote_cache_entries: 360,
      candidate_quote_age: {
        sample_count: 360,
        latest_source_time: "2026-08-14T10:01:00+08:00",
      },
    },
    scheduler: { input_quality: {}, lanes: [{ strategy: "tomorrow", running: true, pending: true }] },
  },
);
assert.strictEqual(summaryElements.inputQualityStatus.textContent, "尚无已发布轮");
assert.strictEqual(summaryElements.funnelMeta.textContent, "等待本轮发布");
assert.strictEqual(summaryElements.inputQualityStages.textContent, "运行中输入不与已发布名单拼接");
assert.strictEqual(summaryElements.quoteSource.textContent, "腾讯行情");
assert.strictEqual(summaryElements.publicationStatus.textContent, "采集中");
assert.strictEqual(summaryElements.publicationMeta.textContent, "等待本轮正式结果");
const notReadyAgeElements = summaryFixture();
state.renderSummary(
  notReadyAgeElements,
  {
    status: "not_ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    items: [],
    published_at: null,
  },
  [], "warming", [], sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {
    market_data: {
      candidate_quote_age: {
        latest_source_time: new Date(Date.now() - 65_000).toISOString(),
      },
    },
  },
);
assert.strictEqual(notReadyAgeElements.quoteAge.textContent, "1分 5秒");
assert.notStrictEqual(notReadyAgeElements.quoteTime.textContent, "-");
const emptyTomorrowElements = summaryFixture();
const liveCandidateTime = new Date(Date.now() - 65_000).toISOString();
state.renderSummary(
  emptyTomorrowElements,
  {
    status: "ready",
    strategy: "tomorrow",
    trade_date: "2026-08-14",
    observed_at: "2026-08-14T11:19:00+08:00",
    frozen: false,
    score_status: "scored",
    coverage: { candidate_count: 295, evaluated_count: 85, rejected_count: 210 },
    items: [],
  },
  [],
  "empty",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  {
    market_data: {
      candidate_quote_latest_source: "tencent",
      candidate_quote_age: { latest_source_time: liveCandidateTime },
    },
    scheduler: {
      input_quality: {
        tomorrow: {
          summary: {
            trade_date: "2026-08-14",
            latest_quote_source: "tencent",
            latest_quote_source_time: "2026-08-14T11:19:00+08:00",
          },
        },
      },
    },
  },
);
state.updateQuoteAge(emptyTomorrowElements);
assert.strictEqual(emptyTomorrowElements.quoteSource.textContent, "腾讯行情");
assert.strictEqual(emptyTomorrowElements.quoteAge.textContent, "1分 5秒");
assert.strictEqual(emptyTomorrowElements.inputQualityScoreTime.textContent, "评分于 11:19:00 完成");
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "实时滚动");
assert.strictEqual(emptyTomorrowElements.publicationMeta.textContent, "明天 15:00 固化");
const retainedHead = {
  status: "ready", strategy: "tomorrow", observed_at: "2026-08-14T14:30:00+08:00", items: [],
  head_availability: { status: "retained", reason: "model_scoring_deadline", failed_at: "2026-08-14T14:33:00+08:00" },
};
state.renderPublicationStatus(emptyTomorrowElements, retainedHead, {});
assert.match(emptyTomorrowElements.publicationStatus.textContent, /保留上次榜单/);
assert.match(emptyTomorrowElements.publicationMeta.textContent, /模型评分超时.*14:30:00.*14:33:00/);
assert.strictEqual(emptyTomorrowElements.publicationMeta.title, emptyTomorrowElements.publicationMeta.textContent);
state.renderPublicationStatus(emptyTomorrowElements, { ...retainedHead, view: "history" }, {});
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "历史只读");
state.renderPublicationStatus(emptyTomorrowElements, {
  ...retainedHead, status: "not_ready", head_availability: { ...retainedHead.head_availability, status: "unavailable" },
}, {});
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "本轮评分暂不可用");
assert.match(emptyTomorrowElements.publicationMeta.textContent, /模型评分超时/);
assert.doesNotMatch(emptyTomorrowElements.publicationMeta.textContent, /原榜/);
const previewResult = { ...retainedHead, head_availability: null, run_mode: "preview",
  input_versions: { preview_run_id: "first" }, generated_at: retainedHead.observed_at };
const previewStatus = { run_mode: "preview", preview_run_id: "first", preview_state: "running" };
state.renderPublicationStatus(emptyTomorrowElements, previewResult, previewStatus);
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "测试预览 · 已完成");
state.renderPublicationStatus(emptyTomorrowElements, previewResult, { ...previewStatus, preview_state: "failed" });
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "测试预览 · 已阻塞");
state.renderPublicationStatus(
  emptyTomorrowElements,
  { status: "ready", strategy: "d25", frozen: true },
  {},
);
assert.strictEqual(emptyTomorrowElements.publicationStatus.textContent, "已冻结");
assert.strictEqual(emptyTomorrowElements.publicationMeta.textContent, "D25 15:00 已固化");
state.renderSummary(
  summaryElements,
  {
    status: "ready",
    strategy: "long",
    trade_date: "2026-08-14",
    frozen: false,
    score_status: "not_applicable",
    coverage: { candidate_count: 1, evaluated_count: 1, rejected_count: 0 },
  },
  [{
    code: "600001", name: "长期股票", industry: "行业", action: "observe",
    price: 10, pct_change: 0, source: "tencent", source_time: "2026-08-14T10:00:00+08:00",
  }],
  "closed",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  { deepseek_budget: { limit: 168, used: 2, remaining: 166 } },
);
assert.strictEqual(summaryElements.funnelStatus.textContent, "不适用");
assert.strictEqual(summaryElements.inputQualityScoreTime.textContent, "长期策略不评分");
assert.strictEqual(summaryElements.publicationStatus.textContent, "不适用");
assert.strictEqual(summaryElements.publicationMeta.textContent, "长期固定观察池，不评分、不冻结");
state.renderInputQuality(summaryElements, {
  strategy: "long",
  status: "ready",
}, [{
  code: "600001", name: "长期股票", industry: "行业",
  price: null, pct_change: null, source: "long_watchlist", source_time: null,
  quote_status: "missing",
}], null, null);
assert.strictEqual(summaryElements.inputQualityStatus.textContent, "不适用");
assert.strictEqual(summaryElements.inputQualityMeta.textContent, "长期固定观察池不评分");
const degradedHealth = state.healthView({
  health: { level: "degraded", issue_count: 2 },
  recent_errors: [
    {
      code: "refresh:source_unavailable",
      severity: "degraded",
      strategy: "tomorrow",
      stage: "refresh",
      last_occurred_at: "2026-08-14T10:15:42+08:00",
      count: 2,
      recovery_status: "active",
    },
  ],
}, ["corporate_risk_window_unavailable"]);
assert.strictEqual(degradedHealth.level, "degraded");
assert.strictEqual(degradedHealth.issueCount, 2);
assert.strictEqual(degradedHealth.badge, "降级 · 2项");
assert.strictEqual(degradedHealth.primary.message, "行情刷新暂时不可用");
assert.strictEqual(degradedHealth.primary.meta.includes("明"), true);
assert.strictEqual(degradedHealth.primary.meta.includes("数据刷新"), true);
assert.strictEqual(degradedHealth.issues.length, 2);
const runtimeRows = state.runtimeErrorRows(degradedHealth.issues);
assert.strictEqual(runtimeRows.includes("refresh:source_unavailable"), true);
assert.strictEqual(runtimeRows.includes("近一年公司风险覆盖不足"), true);
assert.strictEqual(runtimeRows.includes("活动中"), true);
const normalHealth = state.healthView({ health: { level: "normal", issue_count: 0 }, recent_errors: [] }, []);
assert.strictEqual(normalHealth.badge, "正常 · 无最近错误");
assert.strictEqual(normalHealth.primary, null);
const closeContext = ["close_fallback", "official_close", "local_only"];
for (const code of ["settlement:settlement_evidence_conflict", "settlement:d25_settlement:OutcomeScanConflictError",
  "settlement:tomorrow_settlement:OutcomeScanConflictError"]) {
  const conflict = state.healthView({ recent_errors: [{ code, stage: "settlement" }] }, []);
  assert.match(conflict.primary.message, /结算证据冲突/);
}
const fallbackHealth = state.healthView({recent_errors: [
  {code: "settlement:d25_settlement:FreezeRecordUnavailableError", stage: "settlement",
    strategy: "d25", count: 57, last_occurred_at: "2026-11-27T19:30:00+08:00"},
  {code: "refresh:source_unavailable", stage: "refresh", recovery_status: "recovered"},
], degraded_reasons: ["d25:settlement:d25_settlement:FreezeRecordUnavailableError"]},
  [...closeContext, "research_data_degraded", "research_data_degraded"], "d25");
assert.strictEqual(fallbackHealth.issueCount, 2);
const drawerSummary = sandbox.window.TraderStatusHealth.observationSummary(
  fallbackHealth.issues.filter((issue) => issue.recoveryStatus === "active"), fallbackHealth.snapshotContext,
);
for (const label of ["当前运行异常 · 1", "所看快照的质量提示 · 1", "D25 结算无法读取所需冻结记录",
  "累计 57 次", "research_data_degraded", "收盘补算冻结", "采用正式收盘价", "仅本地评分"]) {
  assert(drawerSummary.includes(label));
}
assert(!drawerSummary.includes("refresh:source_unavailable"));
assert(!drawerSummary.includes("时间待确认"));
const summarizeCompany = sandbox.window.TraderStatusHealth.observationSummary;
const qualityCodes = [
  "board_data_reliability_below_threshold", "corporate_risk_window_unavailable", "intraday_data_degraded",
  "research_data_degraded", "structured_risk_unavailable", "strategy_history_coverage_partial",
];
const qualityIssues = state.healthView({}, [...qualityCodes, "intraday_data_degraded"], "tomorrow");
const qualitySummary = summarizeCompany(qualityIssues.issues, []);
assert.strictEqual(qualityIssues.issueCount, qualityCodes.length);
for (const text of [...qualityCodes, "所看快照的质量提示 · 6", "板块有效样本", "近一年公司风险记录",
  "分时行情未满足实时使用条件", "最近一次采集错误", "读取成功", "质押、解禁", "复权基准"]) {
  assert(qualitySummary.includes(text), text);
}
assert(!qualitySummary.includes("当前运行异常"));
assert(!qualitySummary.includes("快照数据质量降级"));
assert(qualitySummary.includes("其中 3 项检查公司资料"));
assert(qualitySummary.includes("具体影响范围未知"));
assert(!qualitySummary.includes("未知 / 未知"));
const currentCompany = (company_evidence) => ({ market: { sources: { company_evidence } } });
assert(summarizeCompany([], [], currentCompany({ success_count: 4401, error_count: 4401 })).includes("已读取证券数 4401，其中带来源问题的证券数 4401"));
assert(summarizeCompany([], [], currentCompany({ success_count: 0 })).includes("已读取证券数 0，其中带来源问题的证券数 未知"));
assert(!summarizeCompany([], [], {}).includes("已读取证券数"));
assert.strictEqual(state.healthView({}, closeContext, "d25").issueCount, 0);
{
  const stock = { code: "600001", action: "observe" };
  const contextOnly = {
    strategy: "d25", historical: true, frozen: true, phase: "local", freeze_kind: "close_fallback",
    degraded_reasons: closeContext, read_reasons: [],
  };
  assert.strictEqual(state.recommendationSummary(contextOnly, [stock]).dataQuality, "正常");
  assert.match(state.snapshotNotice(contextOnly).message, /收盘补算.*采用正式收盘价/);
  assert.doesNotMatch(state.snapshotNotice(contextOnly).message, /降级|暂不可用/);
  assert.match(summarizeCompany([], closeContext, { snapshot: { ...contextOnly, strategy: "tomorrow" } }), /收盘补算不使用尾盘分时因子/);
  assert.doesNotMatch(state.drawer(stock, contextOnly), /数据降级|部分数据暂不可用/);
  const partial = { ...contextOnly, read_reasons: ["history_quotes:partial"] };
  assert.strictEqual(state.snapshotNotice(partial).level, "warning");
  assert.match(state.snapshotNotice(partial).message, /当前读取状态.*历史榜单的最新报价暂不可用/);
  assert.match(state.tableRows([{ ...stock, quote_status: "missing" }], partial), /行情加载中/);
  const retained = { ...stock, quote_status: "retained", source_time: "2026-08-14T11:29:55+08:00", price: 11 };
  assert.match(state.tableRows([retained], partial), /11\.00.*保留行情.*08-14 11:29/);
  assert.match(state.drawer(retained, partial), /当前读取状态.*历史榜单的最新报价暂不可用/);
  assert.strictEqual(state.snapshotNotice(contextOnly).level, "ok");
  const pending = { ...contextOnly, read_reasons: ["outcome_summary_pending", "settlement_pending"] };
  assert.match(state.snapshotNotice(pending).message, /当前读取状态.*正在读取结算汇总、正在读取结算/);
  assert.doesNotMatch(state.snapshotNotice(pending).message, /固化时降级/);
  assert.match(state.drawer(stock, pending), /当前读取状态.*正在读取结算/);
  assert.match(summarizeCompany([], [], { readReasons: ["current_freeze_unavailable"] }), /当前榜单尚未就绪/);
  assert.doesNotMatch(summarizeCompany([], [], { readReasons: pending.read_reasons }), /质量提示|运行异常/);

  const boardCode = "board_data_reliability_below_threshold";
  const boardIssue = { ...contextOnly, degraded_reasons: [...closeContext, boardCode, boardCode],
    quality_counts: { [boardCode]: 1, candidate_feature_count: 500, main_below_threshold: 1,
      main_sample_limited: 0, main_missing_value_score: 1, history_window_insufficient: 47,
      industry_model_unavailable: 2, production_model_features_missing: 133 },
    filter_reason_counts: { [boardCode]: 1 },
  };
  const diagnostics = state.healthView({}, boardIssue.degraded_reasons, "d25");
  const summary = summarizeCompany(diagnostics.issues, diagnostics.snapshotContext, { snapshot: boardIssue });
  assert.strictEqual(state.recommendationSummary(boardIssue, [stock]).dataQuality, "降级 · 1项");
  for (const text of ["质量提示 · 1", "定向候选中 1 / 500 只", "全量评估中 1 只", "估值 1", "行业模型不可用 2",
    "对齐后的历史窗口不足 47", "模型输入字段缺失 133"]) assert(summary.includes(text), text);
  assert.doesNotMatch(summary, /缺尾盘指标|当前来源状态/);
  assert.doesNotMatch(summary, /具体影响范围未知/);
  const history = state.healthView({}, ["strategy_history_coverage_partial"], "d25");
  const checked = summarizeCompany(history.issues, [], { snapshot: {
    quality_counts: { strategy_history_eligible: 953, strategy_history_total: 1000 },
  } });
  assert.match(checked, /策略历史合格 953 \/ 实际核验历史 1000 只/);
  assert.doesNotMatch(checked, /动态过滤通过/);
  for (let index = 0; index < 6; index++) {
    const detail = state.drawer({ ...stock, code: String(600001 + index) }, boardIssue);
    assert.doesNotMatch(detail, /板块数据可靠度不足/);
    assert.match(detail, /无法据此判断本股是否受影响/);
  }

  const replacement = state.replacementPayload(boardIssue, {
    coverage: {}, strategy: "tomorrow", read_reasons: [], degraded_reasons: ["intraday_data_degraded", "market_data_degraded"],
    quality_counts: { candidate_feature_count: 8, intraday_data_degraded: 0, chinext_tail_missing: 4, chinext_tail_assessed: 6 },
    filter_reason_counts: { market_data_degraded: 3 },
  }, []);
  assert.strictEqual(replacement.filter_reason_counts[boardCode], undefined);
  assert.strictEqual(replacement.quality_counts[boardCode], undefined);
  assert.doesNotMatch(state.snapshotNotice(replacement).message, /收盘补算/);
  const live = state.healthView({}, replacement.degraded_reasons, "tomorrow");
  const current = summarizeCompany(live.issues, live.snapshotContext, {
    snapshot: replacement, market: {
      measured_at: "2026-12-17T06:24:59Z", sources: {
        company_evidence: { success_count: 99, error_count: 14, last_error_code: "company_preload_deadline" },
        tencent_market: { data_age_seconds: 5.1, last_error_code: "rate_limited" }, sina: { data_age_seconds: 0 },
      },
      research_component_coverage: { financial: 2, announcements: 1, pledge: 0, unlock: 1 },
      corporate_risk_evidence_covered_count: 0,
      intraday_tail_round: { checked_at: "2026-12-17T14:23:00+08:00", completed_at: "2026-12-17T14:23:02+08:00",
        latest_source_time: null, last_error_code: "intraday_batch_deadline",
        boards: { all: { planned: 101, covered: 91, stale: 2, failed: 3 } } },
    },
  });
  for (const text of ["质量提示 · 2", "定向候选中 0 / 8 只", "全量评估中 3 只", "部分行情未满足实时使用条件",
    "缺尾盘指标 4 / 已核 6", "14:24:59", "14:23:02", "已读取证券数 99", "公告 1", "质押 0", "最新来源 未知",
    "company_preload_deadline", "腾讯行情 · 来源数据年龄 5 秒", "rate_limited", "新浪行情 · 来源数据年龄 0 秒",
    "intraday_batch_deadline", "序列完整</th><td>91", "超龄</th><td>2"]) assert(current.includes(text), text);
  assert.doesNotMatch(current, /质量提示 · 3|估值 1/);
}
const referenceFailure = state.healthView({
  recent_errors: [{ code: "refresh:static_reference_degraded", stage: "refresh", count: 4 }],
  degraded_reasons: ["refresh:static_reference_degraded"],
}, []);
assert.strictEqual(referenceFailure.level, "degraded");
assert.strictEqual(referenceFailure.issues.length, 1);
assert.strictEqual(referenceFailure.issues[0].count, 4);
assert.strictEqual(referenceFailure.primary.message, "官方证券参考已过期或不可用，请更新参考资料后重启服务");
assert(state.runtimeErrorRows(referenceFailure.issues).includes("refresh:static_reference_degraded"));
const companyFailure = state.healthView({
  health: { level: "degraded", issue_count: 1 },
  degraded_reasons: ["company_snapshot:sqlite_schema_unsupported"],
}, []);
assert.strictEqual(companyFailure.level, "degraded");
assert.strictEqual(companyFailure.issues.length, 1);
assert.strictEqual(companyFailure.primary.message, "公司资料结构不兼容，请先备份并在独立目录重下验证");
assert(state.runtimeErrorRows(companyFailure.issues).includes("company_snapshot:sqlite_schema_unsupported"));
const duplicateHealth = state.healthView({
  recent_errors: [{ code: "refresh:source_unavailable", strategy: "tomorrow", severity: "error" }],
  degraded_reasons: ["tomorrow:refresh:source_unavailable"],
}, []);
assert.strictEqual(duplicateHealth.issues.length, 1);
assert.strictEqual(duplicateHealth.level, "error");
for (const [stage, message, label] of [
  ["freeze", "策略结果暂时无法构建", "策略构建"],
  ["seal", "正式快照冻结失败", "快照冻结"],
]) {
  const failure = state.healthView({
    recent_errors: [{ code: `${stage}:freeze_unavailable`, stage, severity: "error",
      strategy: "tomorrow", recovery_status: "active", count: 1 }],
  }, []);
  assert.strictEqual(failure.primary.message, message);
  assert(failure.primary.meta.includes(label));
}
const healthElements = {
  errorDetailsButton: { hidden: false, disabled: false, dataset: {}, title: "" },
  healthBadge: { textContent: "" },
};
const recoveredHealth = state.renderHealth(healthElements, {
  health: { level: "normal", issue_count: 0 },
  recent_errors: [{
    code: "review:review_unavailable",
    severity: "degraded",
    strategy: "tomorrow",
    stage: "review",
    recovery_status: "recovered",
  }],
}, [], "tomorrow");
assert.strictEqual(healthElements.errorDetailsButton.hidden, true);
assert.strictEqual(recoveredHealth.visibleIssues.length, 0);
const activeHealth = state.renderHealth(healthElements, {
  health: { level: "degraded", issue_count: 1 },
  recent_errors: [{
    code: "refresh:source_unavailable",
    severity: "degraded",
    strategy: "tomorrow",
    stage: "refresh",
    recovery_status: "active",
  }],
}, [], "tomorrow");
assert.strictEqual(healthElements.errorDetailsButton.hidden, false);
assert.strictEqual(healthElements.errorDetailsButton.disabled, false);
assert.strictEqual(healthElements.healthBadge.textContent, "异常 1");
assert.strictEqual(activeHealth.visibleIssues.length, 1);
const cancelledCode = "refresh:market_feature_calculation_cancelled";
const taskHealth = state.renderHealth(healthElements, {
  recent_errors: [
    { code: cancelledCode, task: "close_quotes", recovery_status: "recovered", count: 9 },
    { code: cancelledCode, task: "full_market", recovery_status: "active", count: 2 },
    { code: cancelledCode, task: "candidate_quotes", recovery_status: "active", count: 4 },
  ],
  degraded_reasons: [cancelledCode, cancelledCode],
}, [], "tomorrow");
assert.strictEqual(taskHealth.primary.message, "本轮行情特征计算已取消");
assert.deepStrictEqual(Array.from(taskHealth.visibleIssues, (issue) => issue.count), [2, 4]);
const taskRows = state.runtimeErrorRows(taskHealth.visibleIssues);
assert(taskRows.includes("全市场行情") && taskRows.includes("候选报价") && !taskRows.includes("收盘报价"));
assert.strictEqual(healthElements.healthBadge.textContent, "异常 2");
const longHealth = state.renderHealth(healthElements, {
  health: { level: "degraded", issue_count: 1 },
  recent_errors: [{
    code: "refresh:source_unavailable",
    severity: "degraded",
    strategy: null,
    stage: "refresh",
    recovery_status: "active",
  }],
}, [], "long");
assert.strictEqual(healthElements.errorDetailsButton.disabled, true);
assert.strictEqual(healthElements.errorDetailsButton.title, "长期策略不展示评分链路观察面板");
assert.strictEqual(healthElements.healthBadge.textContent, "观察不适用");
assert.strictEqual(longHealth.visibleIssues.length, 1);
assert.strictEqual(
  sandbox.window.TraderStatusView.issueSummaryTitle(degradedHealth.issues),
  "最近错误 · 活动2项",
);
assert.strictEqual(
  sandbox.window.TraderStatusView.issueSummaryTitle([
    ...degradedHealth.issues,
    {
      code: "review:review_unavailable",
      severity: "degraded",
      strategy: "tomorrow",
      stage: "review",
      recoveryStatus: "recovered",
    },
  ]),
  "最近错误 · 活动2项 / 已恢复1项",
);
assert.strictEqual(state.currentViewMatches("long", "current"), true);
assert.strictEqual(state.currentViewMatches("tomorrow", "current"), true);
assert.strictEqual(state.currentViewMatches("tomorrow", "current"), true);
assert.strictEqual(state.currentViewMatches("d25", "current"), true);
assert.strictEqual(state.currentViewMatches("tomorrow", "live"), true);
assert.strictEqual(state.currentViewMatches("tomorrow", "official"), true);
const longStaticFallback = state.longGroupStaticFallbackPayload("long_api_unavailable");
assert.strictEqual(longStaticFallback.status, "ready");
assert.strictEqual(longStaticFallback.strategy, "long");
assert.strictEqual(longStaticFallback.score_status, "not_applicable");
assert.strictEqual(longStaticFallback.items.length, 1);
assert.strictEqual(longStaticFallback.items[0].code, "600001");
assert.strictEqual(longStaticFallback.items[0].price, null);
assert.match(state.snapshotNotice(longStaticFallback).message, /随包长期名单/);
assert.match(state.drawer(longStaticFallback.items[0], longStaticFallback), /当前读取状态 · 长期名单读取失败/);
assert.match(state.snapshotNotice(state.longGroupStaticFallbackPayload("long_api_pending")).message, /正在读取服务名单/);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(longStaticFallback.read_reasons)),
  ["long_api_unavailable"],
);
const liveShort = {
  status: "ready",
  strategy: "tomorrow",
  historical: false,
  frozen: false,
  items: [
    { code: "600001", action: "executable" },
    { code: "600002", action: "observe" },
  ],
};
assert.strictEqual(state.observationDisplayState(liveShort, "warmup"), "closed_market");
assert.strictEqual(state.observationDisplayState(liveShort, "before_close"), "open");
assert.strictEqual(state.observationDisplayState(liveShort, "after_close"), "closed_market");
assert.strictEqual(state.observationDisplayState({ ...liveShort, frozen: true }, "before_close"), "closed_frozen");
assert.strictEqual(state.observationDisplayState({ ...liveShort, historical: true }, "before_close"), "hidden_history");
assert.strictEqual(
  state.observationDisplayState({ ...liveShort, status: "not_ready", historical: true }, "before_close"),
  "hidden_history",
);
assert.strictEqual(state.observationDisplayState(liveShort, ""), "unknown");
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.observationRecommendations(liveShort, "before_close"))),
  [{ code: "600002", action: "observe" }],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.observationRecommendations(liveShort, "after_close"))),
  [],
);
const notReadyDraft = {
  status: "not_ready",
  strategy: "tomorrow",
  historical: false,
  frozen: false,
  items: [],
  draft: { items: [{ code: "600003", action: "observe" }] },
};
assert.strictEqual(state.observationDisplayState(notReadyDraft, "before_close"), "open");
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.observationRecommendations(notReadyDraft, "before_close"))),
  [{ code: "600003", action: "observe" }],
);
const emptyObservationDraft = { ...notReadyDraft, draft: { items: [] } };
assert.strictEqual(state.observationDisplayState(emptyObservationDraft, "before_close"), "empty");
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.observationRecommendations(emptyObservationDraft, "before_close"))),
  [],
);
assert.strictEqual(state.observationEmptyMessage("empty"), "本轮无股票达到观察条件");
assert.strictEqual(state.observationEmptyMessage("warming"), "正在生成观察草稿");
assert.strictEqual(state.observationEmptyMessage("unavailable"), "本轮尚无可用观察草稿，请查看运行状态");
assert.strictEqual(
  state.observationDisplayState(
    { ...notReadyDraft, draft: null },
    "before_close",
    { scheduler: { lanes: [{ name: "trader-tomorrow", running: true, pending: false }] } },
  ),
  "warming",
);
assert.strictEqual(
  state.observationDisplayState(
    { ...notReadyDraft, draft: null },
    "before_close",
    { scheduler: { lanes: [{ name: "trader-tomorrow", running: false, pending: false, completed_count: 58 }] } },
  ),
  "unavailable",
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage({
    strategy: "tomorrow",
    readiness_reason: "snapshot_not_published",
  }))),
  {
    message: "明天策略当前快照尚未发布",
    notice: "当前策略快照尚未形成，等待本地评分发布",
    level: "idle",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage({
    strategy: "d25",
    readiness_reason: "afternoon_freeze_pending",
  }))),
  {
    message: "15:00 正式快照尚未形成",
    notice: "冻结流程尚未完成；不会展示上一交易日结果",
    level: "warn",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage({
    strategy: "d25",
    readiness_reason: "afternoon_close_recovery_pending",
  }))),
  {
    message: "15:00 正式快照缺失",
    notice: "正在等待允许的收盘恢复；不会展示上一交易日结果",
    level: "warn",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage({
    strategy: "long",
    readiness_reason: "long_snapshot_not_ready",
  }))),
  {
    message: "长期策略当前尚无可用数据",
    notice: "长期策略只展示当前研究快照",
    level: "idle",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(
    { strategy: "tomorrow", readiness_reason: "snapshot_not_published" },
    {
      primary_blocker: "candidate_quotes_pending",
      pipeline: { stages: [{ key: "candidate_refresh", state: "running", input_count: 360, output_count: 128 }] },
    },
  ))),
  {
    message: "采集中｜候选行情 128 / 360，评分尚未完成",
    notice: "采集中｜候选行情 128 / 360，评分尚未完成",
    level: "idle",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(
    { strategy: "tomorrow", readiness_reason: "snapshot_not_published" },
    {
      primary_blocker: "stale_quote",
      population_count: 5291,
      population_filter_reason_counts: { stale_quote: 5089 },
    },
  ))),
  {
    message: "暂不可发布｜全市场行情已过期 5089 / 5291，等待本轮行情刷新",
    notice: "暂不可发布｜全市场行情已过期 5089 / 5291，等待本轮行情刷新",
    level: "warn",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(
    { strategy: "tomorrow", readiness_reason: "snapshot_not_published" },
    {
      primary_blocker: "market_liquidity_history_unavailable",
      population_count: 5279,
      population_filter_reason_counts: { missing_liquidity_history: 5165 },
    },
  ))),
  {
    message: "暂不可发布｜全市场流动性历史未就绪 5165 / 5279，请手动执行 sync history 后重启",
    notice: "暂不可发布｜全市场流动性历史未就绪 5165 / 5279，请手动执行 sync history 后重启",
    level: "warn",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(
    { strategy: "tomorrow", readiness_reason: "snapshot_not_published" },
    {
      primary_blocker: "model_input_unavailable",
      pipeline: { stages: [
        { key: "strategy_history", state: "completed", input_count: 205, output_count: 201 },
        { key: "model_input", state: "completed", input_count: 201, output_count: 0 },
      ] },
    },
  ))),
  {
    message: "暂不可发布｜策略历史合格 201 只，但模型输入合格 0 只；请核对模型所需行业与特征字段",
    notice: "暂不可发布｜策略历史合格 201 只，但模型输入合格 0 只；请核对模型所需行业与特征字段",
    level: "warn",
  },
);
const securityMasterBlocked = state.notReadyMessage(
  { strategy: "tomorrow", readiness_reason: "snapshot_not_published" },
  {
    primary_blocker: "security_master_coverage_incomplete",
    pipeline: { stages: [
      { key: "candidate_refresh", state: "completed", input_count: 360, output_count: 360 },
      { key: "input_coverage", state: "degraded", input_count: 360, output_count: null, facets: [
        { key: "candidate_features", count: 360, total: 360 },
        { key: "security_master", count: 120, total: 360 },
      ] },
    ] },
    candidate_optional_reason_counts: { missing_listing_date: 240 },
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(securityMasterBlocked)),
  {
    message: "暂不可发布｜基础资料 120 / 360，要求 360 / 360",
    notice: "暂不可发布｜基础资料 120 / 360，要求 360 / 360",
    level: "warn",
  },
);
assert.ok(!securityMasterBlocked.message.includes("上市日期"));
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.notReadyMessage(
    { strategy: "d25", readiness_reason: "snapshot_not_published" },
    {
      primary_blocker: "strategy_history_unavailable",
      history_required_sessions: 61,
      pipeline: { stages: [
        { key: "candidate_refresh", state: "completed", input_count: 360, output_count: 360 },
        { key: "input_coverage", state: "degraded", input_count: 360, output_count: null,
          facets: [{ key: "history", count: 350, total: 360 }] },
      ] },
    },
  ))),
  {
    message: "暂不可发布｜符合至少 61 个交易日 350 / 360，请手动执行 sync history 后重启",
    notice: "暂不可发布｜符合至少 61 个交易日 350 / 360，请手动执行 sync history 后重启",
    level: "warn",
  },
);
assert.strictEqual(
  state.emptyRecommendationMessage({
    input_versions: { score_scale: "weighted_evidence_quality_0_100" },
    selection_diagnostics: {
      empty_reason: "score_below_observation_floor",
      maximum_final_score: 64.5,
      observation_floor: 65,
      executable_threshold: 70,
    },
  }),
  "最高评分 64.50，低于观察门槛 65.00（正式门槛 70.00），本轮无正式推荐和观察项",
);
assert.strictEqual(
  state.emptyRecommendationMessage(
    {
      strategy: "d25",
      input_versions: { score_scale: "weighted_evidence_quality_0_100" },
      selection_diagnostics: {
        empty_reason: "risk_or_execution_blocked",
        maximum_final_score: 76.4,
        observation_floor: 73,
        executable_threshold: 78,
      },
    },
    2,
    {
      pipeline: { stages: [{ key: "action_gate", state: "completed", input_count: 15, output_count: 0,
        facets: [
          { key: "observation_threshold_met", count: 15, total: 15 },
          { key: "executable_threshold_met", count: 0, total: 15 },
        ] }] },
      supply_reason_counts: {
        below_score_threshold: 12,
        risk_veto: 5,
        corporate_risk_window_unavailable: 3,
        stale_quote: 1,
      },
    },
  ),
  "评分已完成｜最高分 76.40，距离正式线 1.60；达到观察线 15只、正式线 0只；主要原因：本地评分低于观察线（12只）、风险事实触发限制（5只）、近一年公司风险覆盖不足（3只）",
);
assert.strictEqual(
  state.emptyRecommendationMessage({
    selection_diagnostics: {
      empty_reason: "risk_or_execution_blocked",
      blocked_reason_counts: { "corporate_risk_window_unavailable": 1 },
    },
  }),
  "达到观察门槛的候选均不可执行：近一年公司风险覆盖不足（1只）",
);
assert.strictEqual(
  state.emptyRecommendationMessage({
    selection_diagnostics: { empty_reason: "risk_or_execution_blocked" },
  }, 2),
  "本轮无正式推荐；2只进入观察池，具体原因见下表",
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.latencySummary([10, 20, 30]))),
  { sample_count: 3, p50_ms: 20, p95_ms: 30, maximum_ms: 30 },
);
assert.strictEqual(
  state.longTable().head,
  "<tr><th>类别</th><th>股票</th><th>最新价</th><th>今日涨跌</th><th>自加选后</th><th>成交 / 换手</th><th>总市值</th><th>行情来源 / 时间</th></tr>",
);
assert.strictEqual(state.tableColumnCount({ strategy: "long", historical: false }), 8);
assert.match(sandbox.window.TraderRender.historyTable("tomorrow").head, /次日涨幅.*结算结果.*冻结至今/);
assert.match(sandbox.window.TraderRender.historyTable("d25").head, /T\+2.*T\+3.*T\+4.*T\+5.*四日平均/);
assert.doesNotMatch(sandbox.window.TraderRender.historyTable().head, /锚点至今/);
const getItem = {
  rank: 2, code: "600001", name: "证据股票", board: "main", industry: "测试行业",
  action: "executable", action_reason: "score_threshold_met", selected: true,
  setup: { type: "volume_breakout" }, review_outcome: "applied",
  research_coverage: { evidence_count: 3, structured_risk_fact_count: 1, review_eligible: true,
    components: { financial: "known_clear", announcements: "stale", pledge: "unknown", unlock: "known_risk" } },
  risk_codes: ["unlock_risk"],
  risk_details: [{ risk_code: "unlock_risk", origin: "deepseek", veto_applied: true }],
  quote: { price: 11, pct_change: 1, amount: 10000000, turnover_rate: 2, market_cap: 1000000000 },
  anchor_quote: { price: 10 },
  scores: {
    local: 80, final: 80, deepseek: null, deepseek_risk_penalty: 0,
    model_signal_score: 82.5, predicted_excess_return_pct: 1.45,
    estimated_cost_pct: 0.2, predicted_net_excess_pct: 1.25, model_disagreement_pct: 0.1,
  },
};
const getPayload = sandbox.window.TraderDashboardTest.normalizeFreezePayload(
  { strategy: "tomorrow", status: "ready", trade_date: "2026-07-23", freeze_version: "snapshot-only",
    items: [getItem], top_scores: [getItem] },
  "tomorrow", "", "current",
);
assert.strictEqual(getPayload.snapshot_id, "snapshot-only");
assert.strictEqual(state.projectionVersion(getPayload), "");
const savedHistory = sandbox.window.TraderDashboardTest.normalizeFreezePayload(
  { strategy: "tomorrow", status: "ready", trade_date: "2026-07-23", items: [getItem],
    freeze_version: "historical-snapshot", projection_version: "historical-projection",
    coverage: { candidate_count: null, evaluated_count: null, rejected_count: null,
      selected_count: 1, executable_count: 1, observation_count: 0 }, selection_diagnostics: null },
  "tomorrow", "2026-07-23", "history",
);
assert.strictEqual(state.projectionVersion(savedHistory), "historical-projection");
assert.strictEqual(savedHistory.selection_diagnostics, null);
assert.strictEqual(savedHistory.coverage.candidate_count, null);
assert.strictEqual(savedHistory.coverage.evaluated_count, null);
assert.strictEqual(savedHistory.coverage.rejected_count, null);
const patchItem = {
  rank: 2, code: "600001", name: "证据股票", board: "main", industry: "测试行业",
  action: "executable", action_reason: "score_threshold_met", setup: { type: "volume_breakout" },
  review_outcome: "applied",
  research_coverage: { evidence_count: 3, structured_risk_fact_count: 1, review_eligible: true,
    components: { financial: "known_clear", announcements: "stale", pledge: "unknown", unlock: "known_risk" } },
  price: 11, pct_change: 1, amount: 10000000, turnover_rate: 2, market_cap: 1000000000,
  anchor_price: 10, quote_status: "freeze_anchor",
  risks: [{ risk_code: "unlock_risk", origin: "deepseek", veto_applied: true }],
  scores: {
    local_score: 80, final_score: 80, deepseek_score: null, deepseek_risk_penalty: 0,
    model_signal_score: 82.5, predicted_excess_return_pct: 1.45,
    estimated_cost_pct: 0.2, predicted_net_excess_pct: 1.25, model_disagreement_pct: 0.1,
  },
};
const patchPayload = state.replacementPayload(getPayload, {
  publication_id: "test-publication", snapshot_id: "test-publication", projection_version: "test-projection",
  strategy: "tomorrow", trade_date: "2026-07-23", view: "live", phase: "current",
  coverage: {}, upserts: [patchItem], top_scores: [patchItem],
}, [patchItem]);
for (const [reason, label] of [
  ["filter_observe_only", "数据或风险限制，仅供观察"],
  ["observation_phase", "当前时段仅供观察"],
]) {
  const observed = { ...patchItem, tier: "watch", action: "observe", action_reason: reason };
  const patch = state.replacementPayload(getPayload, { ...patchPayload, upserts: [observed] }, [observed]);
  const current = sandbox.window.TraderDashboardTest.normalizeFreezePayload(
    { ...getPayload, items: [{ ...getItem, action: "observe", action_reason: reason }] }, "tomorrow", "", "current",
  );
  for (const payload of [current, patch]) {
    assert(state.tableRows(payload.items, payload).includes(label));
    assert(state.drawer(payload.items[0], payload).includes(label));
    assert(state.drawer(payload.items[0], { ...payload, historical: true }).includes(label));
  }
  const elements = summaryFixture();
  const snapshots = stageSnapshots.map(stage => stage.stage === "action_publish"
    ? { ...stage, reasons: [{ code: reason, count: 2 }] } : stage);
  state.renderObservationStages(elements, snapshots, pipelineFixture, false, []);
  assert(elements.observationStageList.innerHTML.includes(label));
}
for (const reason of ["unknown_action", "constructor"]) {
  assert.strictEqual(sandbox.window.TraderRender.actionReason(reason), "推荐条件暂未满足");
  assert.strictEqual(sandbox.window.TraderRender.pipelineReasonLabel(reason), "原因说明暂未提供");
}
for (const payload of [getPayload, patchPayload]) {
  const item = payload.items[0];
  const row = state.tableRows([item], payload);
  const detail = state.drawer(item, payload);
  assert.match(row, /<td>2<\/td>/);
  assert.doesNotMatch(row, /风险研究：/);
  assert.match(row, /已复核/);
  assert.doesNotMatch(row, /<td>长期<\/td>|未复核/);
  assert.match(detail, /模型相对信号分<\/span><strong>82\.50/);
  assert.match(detail, /入场形态<\/span><strong>放量突破/);
  assert.match(detail, /预测成本后净超额<\/span><strong>\+1\.25%/);
  assert.match(detail, /研究证据<\/span><strong>3 条/);
  assert.match(detail, /结构化风险事实<\/span><strong>1 条/);
  assert.match(detail, /财务数据<\/span><strong>资料已获取/);
  assert.match(detail, /公司公告 \/ 减持<\/span><strong>资料已过期/);
  assert.match(detail, /股权质押<\/span><strong>未获取/);
  assert.match(detail, /限售解禁<\/span><strong>已确认风险/);
  assert.match(detail, /限售股解禁风险/);
  assert.match(detail, /DeepSeek · 已生效否决/);
  assert.doesNotMatch(detail, /未知风险|扣分 -|财务数据<\/span><strong>未获取/);
  assert.strictEqual(state.recommendationSummary(payload, [item]).modelReview, "1 / 1");
  const budgetElements = { budgetStatus: {}, budgetMeta: {} };
  sandbox.window.TraderStatusView.renderBudgetSummary(
    budgetElements, { used: 1, remaining: 167, limit: 168 }, payload,
  );
  assert.match(budgetElements.budgetMeta.textContent, /复核 1\/1/);
  assert.strictEqual(payload.top_scores[0].scores.model_signal_score, 82.5);
}
const populatedRatios = state.drawer({ ...patchItem,
  research_coverage: { ...patchItem.research_coverage, components: {
    ...patchItem.research_coverage.components, pledge: "known_clear", unlock: "known_clear" } },
  risks: [{ risk_code: "pledge_risk", origin: "local" }, { risk_code: "unlock_risk", origin: "local" }],
}, getPayload);
assert.match(populatedRatios, /股权质押<\/span><strong>资料已获取/);
assert.match(populatedRatios, /限售解禁<\/span><strong>资料已获取/);
assert.match(populatedRatios, /实际风险[\s\S]*质押[\s\S]*限售股解禁风险/);
assert.doesNotMatch(populatedRatios, /未见风险/);
const observedReview = { ...patchItem, code: "600002", action: "observe", review_outcome: "applied" };
const budgetWithObservation = { budgetStatus: {}, budgetMeta: {} };
sandbox.window.TraderStatusView.renderBudgetSummary(
  budgetWithObservation, { used: 2, remaining: 166, limit: 168 },
  { ...patchPayload, items: [patchItem, observedReview] },
);
assert.match(budgetWithObservation.budgetMeta.textContent, /复核 1\/1/);
const budgetVisibility = {
  budgetPanel: { hidden: false },
  summaryBand: { classList: { toggle(name, enabled) {
    assert.strictEqual(name, "is-three-column");
    budgetVisibility.threeColumns = enabled;
  } } },
  budgetStatus: {}, budgetMeta: {},
};
sandbox.window.TraderStatusView.renderBudgetSummary(
  budgetVisibility, { used: 0, remaining: 168, limit: 168 }, patchPayload, { enabled: false },
);
assert.strictEqual(budgetVisibility.budgetPanel.hidden, true);
assert.strictEqual(budgetVisibility.threeColumns, true);
sandbox.window.TraderStatusView.renderBudgetSummary(
  budgetVisibility, { used: 0, remaining: 168, limit: 168 }, patchPayload, { enabled: true },
);
assert.strictEqual(budgetVisibility.budgetPanel.hidden, false);
assert.strictEqual(budgetVisibility.threeColumns, false);
sandbox.window.TraderStatusView.renderBudgetSummary(
  budgetVisibility, { used: 0, remaining: 168, limit: 168 }, patchPayload,
);
assert.strictEqual(budgetVisibility.budgetPanel.hidden, true);
assert.strictEqual(budgetVisibility.threeColumns, true);
assert.match(sandbox.window.TraderRender.tableDefinition(getPayload).head, /最终评分 \/ 加减分/);
assert.match(sandbox.window.TraderRender.tableDefinition(getPayload).head, /原因 \/ 风险复核/);
assert.match(sandbox.window.TraderRender.tableDefinition(getPayload).head,
  /今日涨跌<\/th><th>换手率<\/th><th>成交额<\/th>/);
assert.match(sandbox.window.TraderRender.tableDefinition(getPayload).head,
  /股票<\/th><th>板块行业<\/th><th>最新价/);
assert.doesNotMatch(sandbox.window.TraderRender.tableDefinition(getPayload).head, /动作<\/th>/);
assert.strictEqual(state.tableColumnCount(getPayload), 11);
const noResearchItem = { ...getPayload.items[0], research_coverage: null, review_outcome: null, risks: [] };
assert.doesNotMatch(state.drawer(noResearchItem, getPayload), /公司风险研究|风险研究：|风险扣分/);
assert.match(state.tableRows([noResearchItem], getPayload), /无记录/);
const unknownResearchItem = { ...noResearchItem, code: "600312", industry: "", action: "unavailable",
  pct_change: 1.2, research_coverage: { evidence_count: 2, structured_risk_fact_count: 0,
    review_eligible: false,
    components: { financial: "unknown", announcements: "unknown", pledge: "unknown", unlock: "unknown" } } };
const unknownRow = state.tableRows([unknownResearchItem], getPayload);
assert.match(unknownRow, /600312<\/span><\/td>\s*<td class="board-industry-cell"><span class="stock-name">主板/);
assert.doesNotMatch(unknownRow, /未分类|风险研究：/);
assert.match(unknownRow, /<td class="positive">\+1\.20%<\/td>/);
assert.match(unknownRow, /未入复核/);
assert.doesNotMatch(unknownRow, /<\/b>本地|<\/b>风险复核|<\/b>最终/);
assert.doesNotMatch(unknownRow, /<td class="action-cell">/);
const classifiedRow = state.tableRows([{ ...unknownResearchItem,
  classified_industry: "D44电力、热力生产和供应业" }], getPayload);
assert.match(classifiedRow, /<td class="board-industry-cell"><span class="stock-name">主板<\/span><span class="stock-code" title="中上协行业 D44电力、热力生产和供应业">中上协行业 D44电力、热力生产和供应业/);
assert.match(state.drawer(unknownResearchItem, getPayload), /公司风险研究[\s\S]*四项资料待获取/);
assert.match(state.drawer(unknownResearchItem, getPayload), /未进入本次 DeepSeek 复核候选/);
assert.match(state.tableRows([{ ...unknownResearchItem, pct_change: -1.2 }], getPayload),
  /<td class="negative">-1\.20%<\/td>/);
assert.match(state.tableRows([{ ...unknownResearchItem, research_coverage: {
  ...unknownResearchItem.research_coverage, review_eligible: true } }], getPayload), /无结果/);
const legacyRiskItem = { ...getPayload.items[0], research_coverage: { evidence_count: 2 },
  risks: [{ risk_code: "unlock_risk" }] };
assert.doesNotMatch(state.drawer(legacyRiskItem, getPayload), /公司风险研究/);
assert.match(state.drawer(legacyRiskItem, getPayload), /来源未保存/);
const scoredItem = {
  rank: 1,
  code: "600001",
  name: "锚点股票",
  board: "main",
  industry: "测试行业",
  anchor_price: 10,
  anchor_source_time: "2026-07-23T11:19:50+08:00",
  anchor_daily_return_pct: 2,
  price: 11,
  pct_change: 4.5,
  anchor_to_now_pct: 10,
  source: "tencent",
  source_time: "2026-07-23T13:30:00+08:00",
  scores: { local_score: 80, final_score: 80 },
  action: "executable",
  action_reason: "score_threshold_met",
  risks: [],
};
const modelVersionDrawer = state.drawer(
  {
    ...scoredItem,
    scores: {
      ...scoredItem.scores,
      model_signal_score: 82.5,
      predicted_excess_return_pct: 1.45,
      estimated_cost_pct: 0.2,
      predicted_net_excess_pct: 1.25,
      model_disagreement_pct: 0.1,
    },
  },
  {
    strategy: "tomorrow",
    historical: false,
    degraded_reasons: [],
    input_versions: {
      score_model: "daily_reconstructible_ensemble:model-hash",
    },
  },
);
assert.match(modelVersionDrawer, /daily_reconstructible_ensemble:model-hash/);
assert.match(modelVersionDrawer, /模型相对信号分/);
assert.doesNotMatch(modelVersionDrawer, /P2信号分/);
const longDrawer = state.drawer(
  {
    ...scoredItem,
    action: "observe",
    action_reason: "fixed_long_watchlist",
    selection_date: "2026-10-31",
    selection_price: 10,
    selection_to_now_pct: 23,
  },
  { strategy: "long", historical: false, degraded_reasons: [] },
);
assert.match(longDrawer, /观察结论/);
assert.match(longDrawer, /核心行情/);
assert.match(longDrawer, /自加选后/);
assert.match(longDrawer, /2026-10-31/);
assert.doesNotMatch(longDrawer, /最终评分/);
assert.doesNotMatch(longDrawer, /评分与风险/);
assert.strictEqual(state.sourceLabel("unavailable"), "行情暂不可用");
assert.strictEqual(state.sourceLabel("long_watchlist"), "长期观察名单");
assert.strictEqual(state.sourceLabel("tencent"), "腾讯行情");
assert.match(
  state.tableRows([
    {
      rank: 1,
      code: "688012",
      name: "中微公司",
      industry: "半导体设备",
      price: 182.4,
      pct_change: 1.23,
      selection_to_now_pct: 23,
      amount: 900000000,
      turnover_rate: 2.5,
      market_cap: 120000000000,
      source: "tencent+sina",
      source_time: "2026-07-24T14:50:00+08:00",
    },
  ], { strategy: "long" }),
  /\+23\.00%[\s\S]*腾讯行情 · 新浪行情/,
);
assert.strictEqual(sandbox.window.TraderLongGroups.scopeLabel("chokepoint"), "卡脖子行业");
assert.strictEqual(sandbox.window.TraderLongGroups.scopeLabel("future_growth"), "高成长赛道");
const onlineLong = sandbox.window.TraderDashboardTest.normalizeFreezePayload({
  strategy: "long", status: "ready", publication_id: "loaded-watchlist",
  items: [{ code: "600003", name: "新增成员", observation_reason: "fixed_long_watchlist",
    selection_anchor: { date: "2026-12-01", price: 12 } }],
  long_groups: [{ name: "新分组", codes: ["600003"] }],
}, "long", "", "current");
assert.strictEqual(onlineLong.snapshot_id, "loaded-watchlist");
assert.strictEqual(onlineLong.items.length, 1);
assert.strictEqual(onlineLong.items[0].code, "600003");
assert.strictEqual(onlineLong.items[0].selection_price, 12);
assert.strictEqual(onlineLong.long_groups[0].name, "新分组");
const unavailableLong = sandbox.window.TraderDashboardTest.normalizeFreezePayload({
  strategy: "long", status: "not_ready", items: [], long_groups: [],
}, "long", "", "current");
assert.strictEqual(unavailableLong.status, "not_ready");
assert.strictEqual(unavailableLong.items.length, 0);

const payload = {
  status: "ready",
  snapshot_id: "tomorrow-base",
  projection_version: "tomorrow-base",
  strategy: "tomorrow",
  trade_date: "2026-07-23",
  current_trade_date: "2026-07-23",
  view: "live",
  frozen: false,
  coverage: {
    candidate_count: 360,
    evaluated_count: 0,
    rejected_count: 89,
    selected_count: 0,
    executable_count: 0,
    observation_count: 0,
  },
  items: [{ code: "600001", rank: 1 }, { code: "600002", rank: 2 }],
};
const patch = {
  publication_id: "tomorrow-next",
  publication_sequence: 2,
  base_projection_version: "tomorrow-base",
  projection_version: "tomorrow-next",
  snapshot_id: "tomorrow-next",
  content_hash: "next-content",
  phase: "local",
  published_at: "2026-07-23T14:32:00+08:00",
  strategy: "tomorrow",
  trade_date: "2026-07-23",
  view: "live",
  frozen: false,
  coverage: {
    candidate_count: 360,
    evaluated_count: 229,
    rejected_count: 89,
    selected_count: 2,
    executable_count: 2,
    observation_count: 0,
    unavailable_count: 0,
  },
  upserts: [{ code: "600001", rank: 2 }, { code: "600003", rank: 1 }],
  removed_codes: ["600002"],
  removals: [],
};

assert.strictEqual(state.patchVersionValid(patch), true);
const unavailableSeatsPatch = {
  ...patch,
  coverage: { ...patch.coverage, executable_count: 0, unavailable_count: 2 },
};
assert.strictEqual(
  state.recommendationPatchFreeze(unavailableSeatsPatch, payload, "tomorrow-base", "tomorrow", "live"),
  "apply",
  "fixed seats with unavailable actions must reach the page through SSE",
);
for (const unavailable_count of [undefined, -1, 1, 3]) {
  assert.strictEqual(
    state.recommendationPatchFreeze(
      { ...unavailableSeatsPatch, coverage: { ...unavailableSeatsPatch.coverage, unavailable_count } },
      payload, "tomorrow-base", "tomorrow", "live",
    ),
    "schema_mismatch",
  );
}
assert.strictEqual(
  state.recommendationPatchFreeze(patch, payload, "tomorrow-base", "tomorrow", "live"),
  "apply",
);
assert.strictEqual(state.projectionVersion({ snapshot_id: "tomorrow-base" }), "");
assert.strictEqual(
  state.recommendationPatchFreeze(
    { ...patch, base_projection_version: undefined, base_snapshot_id: "tomorrow-base" },
    payload, "tomorrow-base", "tomorrow", "live",
  ),
  "schema_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze(
    { ...patch, removals: undefined }, payload, "tomorrow-base", "tomorrow", "live",
  ),
  "schema_mismatch",
);
const coveragePatch = {
  ...patch,
  replace: true,
  upserts: [],
  removed_codes: [],
  coverage: {
    ...patch.coverage,
    selected_count: 0,
    executable_count: 0,
  },
};
assert.strictEqual(
  state.recommendationPatchFreeze(coveragePatch, payload, "tomorrow-base", "tomorrow", "live"),
  "apply",
);
const replacementPayload = state.replacementPayload(payload, coveragePatch, []);
assert.strictEqual(replacementPayload.publication_id, coveragePatch.publication_id);
assert.strictEqual(replacementPayload.freeze_version, coveragePatch.snapshot_id);
assert.strictEqual(replacementPayload.observed_at, coveragePatch.published_at);
assert.strictEqual(replacementPayload.content_hash, coveragePatch.content_hash);
assert.strictEqual(replacementPayload.stage, "local");
assert.strictEqual(replacementPayload.score_status, "scored");
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(replacementPayload.coverage)),
  coveragePatch.coverage,
  "a complete SSE replacement must atomically replace stale snapshot coverage",
);
const replacementSummary = summaryFixture();
state.renderSummary(
  replacementSummary,
  replacementPayload,
  [],
  "empty",
  null,
  sandbox.window.TraderSelection,
  sandbox.window.TraderRender,
  null,
);
assert.strictEqual(replacementSummary.funnelStatus.textContent, "阶段观测不可用");
assert.strictEqual(
  state.recommendationPatchFreeze(patch, payload, "tomorrow-base", "tomorrow", "current"),
  "apply",
);
assert.strictEqual(
  state.recommendationPatchFreeze({ ...patch, coverage: null }, payload, "tomorrow-base", "tomorrow", "current"),
  "schema_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze(
    { ...patch, view: "official", frozen: true },
    payload,
    "tomorrow-base",
    "tomorrow",
    "current",
  ),
  "apply",
);
assert.strictEqual(
  state.recommendationPatchFreeze({ ...patch, publication_id: null }, payload, "tomorrow-base", "tomorrow", "live"),
  "schema_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze({ ...patch, publication_id: "other-publication" }, payload, "tomorrow-base", "tomorrow", "live"),
  "schema_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze({ ...patch, trade_date: "2026-07-22" }, payload, "tomorrow-base", "tomorrow", "live"),
  "identity_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze(
    { ...patch, base_projection_version: "unknown" },
    payload,
    "tomorrow-base",
    "tomorrow",
    "live",
  ),
  "base_mismatch",
);
assert.strictEqual(
  state.recommendationPatchFreeze(
    patch,
    { ...payload, snapshot_id: "frozen", projection_version: "frozen", frozen: true, view: "official" },
    "frozen",
    "tomorrow",
    "official",
  ),
  "ignore_late_draft",
);
assert.strictEqual(
  state.recommendationPatchFreeze(
    patch,
    { ...payload, snapshot_id: "frozen", projection_version: "frozen", frozen: true, view: "official" },
    "frozen",
    "tomorrow",
    "current",
  ),
  "ignore_late_draft",
);
const overlay = {
  publication_id: "tomorrow-freeze",
  projection_version: "tomorrow-next",
  snapshot_id: "tomorrow-freeze",
  strategy: "tomorrow",
  trade_date: "2026-07-23",
  quotes: [],
};
const current = { ...payload, snapshot_id: "tomorrow-freeze", projection_version: "tomorrow-current" };
assert.strictEqual(state.overlayPatchFreeze(overlay, current, "tomorrow-current", "tomorrow"), "apply");
assert.strictEqual(
  state.overlayPatchFreeze(
    { ...overlay, publication_id: "wrong", projection_version: "wrong", snapshot_id: "wrong" },
    current,
    "tomorrow-next",
    "tomorrow",
  ),
  "overlay_projection_mismatch",
);
assert.strictEqual(state.eventMatchesCurrent({ strategy: "tomorrow", trade_date: "2026-07-23" }, "tomorrow", "2026-07-23"), true);
assert.strictEqual(state.eventMatchesCurrent({ strategy: "d25", trade_date: "2026-07-23" }, "tomorrow", "2026-07-23"), false);
assert.strictEqual(state.eventMatchesCurrent({ strategy: "tomorrow", trade_date: "2026-07-22" }, "tomorrow", "2026-07-23"), false);
assert(
  streamSource.includes("if (!state.date && eventMatchesCurrent(payload) && applyRecommendationPatch(payload))"),
  "unrelated strategy events must not apply freeze patches",
);

const merged = state.mergePatchItems(payload.items, patch.upserts, new Set(patch.removed_codes));
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(merged)),
  [{ code: "600003", rank: 1 }, { code: "600001", rank: 2 }],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.mergePatchItems(
    [{ code: "600010", rank: 1, action: "observe" }],
    [{ code: "600011", rank: 2, action: "executable" }],
    new Set(),
  ))),
  [
    { code: "600010", rank: 1, action: "observe" },
    { code: "600011", rank: 2, action: "executable" },
  ],
);
assert.strictEqual(state.topKValid(merged), true);
assert.strictEqual(
  state.topKValid(Array.from({ length: 26 }, (_value, index) => ({ code: String(600000 + index), rank: index + 1 })), "long"),
  true,
);
assert.strictEqual(
  state.topKValid(Array.from({ length: 13 }, (_value, index) => ({ code: String(600000 + index), rank: index + 1 })), "tomorrow"),
  false,
);
assert.strictEqual(
  state.topKValid(Array.from({ length: 6 }, (_value, index) => ({ code: String(600000 + index), rank: index + 1 })), "tomorrow"),
  true,
);
const splitPoolItems = [
  ...Array.from({ length: 6 }, (_value, index) => ({
    code: String(600100 + index),
    rank: index + 1,
    action: "executable",
  })),
  ...Array.from({ length: 6 }, (_value, index) => ({
    code: String(600200 + index),
    rank: index + 1,
    action: "observe",
  })),
];
assert.strictEqual(state.topKValid(splitPoolItems, "tomorrow"), false);
assert.strictEqual(state.topKValid([
  { code: "600100", rank: 1, action: "executable" },
  { code: "600101", rank: 2, action: "observe" },
  { code: "600102", rank: 3, action: "unavailable" },
], "tomorrow"), true);
assert.strictEqual(
  state.topKValid([
    ...splitPoolItems,
    { code: "600999", rank: 7, action: "executable" },
  ], "tomorrow"),
  false,
);
assert.strictEqual(state.topKValid([{ code: "600001", rank: 1 }, { code: "600002", rank: 1 }]), false);
assert.strictEqual(state.topKValid([{ code: "600001", rank: 0 }]), false);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.resolveStrategyDate("tomorrow", "tomorrow", "2026-07-22", ["2026-07-22"]))),
  { date: "2026-07-22", availability: "available" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.resolveStrategyDate("tomorrow", "d25", "2026-07-22", ["2026-07-21"]))),
  { date: "2026-07-22", availability: "missing" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.resolveStrategyDate("tomorrow", "long", "2026-07-22", []))),
  { date: "", availability: "available" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.resolveStrategyDate("long", "tomorrow", "2026-07-22", ["2026-07-22"]))),
  { date: "", availability: "available" },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.resolveStrategyDate("tomorrow", "tomorrow", "2026-07-22", null))),
  { date: "2026-07-22", availability: "unknown" },
);
const julyCells = state.calendarCells(2026, 7, ["2026-07-21", "2026-07-22"], "2026-07-22");
assert.strictEqual(julyCells.length, 35);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(julyCells.slice(0, 4))),
  [
    { date: "", day: "", hasFreeze: false, selected: false },
    { date: "", day: "", hasFreeze: false, selected: false },
    { date: "", day: "", hasFreeze: false, selected: false },
    { date: "2026-07-01", day: "1", hasFreeze: false, selected: false },
  ],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(julyCells.slice(23, 25))),
  [
    { date: "2026-07-21", day: "21", hasFreeze: true, selected: false },
    { date: "2026-07-22", day: "22", hasFreeze: true, selected: true },
  ],
);
assert.strictEqual(state.calendarCells(2024, 2, ["2024-02-29"], "").length, 35);
const mixedItems = [
  { code: "600001", action: "executable" },
  { code: "600002", action: "observe" },
];
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.visibleRecommendations({ strategy: "tomorrow", historical: false, items: mixedItems }))),
  mixedItems,
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.visibleRecommendations({ strategy: "long", historical: false, items: mixedItems }))),
  mixedItems,
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.visibleRecommendations({ strategy: "tomorrow", historical: true, items: mixedItems }))),
  mixedItems,
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(
    state.observationRecommendations({ status: "ready", strategy: "tomorrow", historical: false, items: mixedItems }, "before_close"),
  )),
  [{ code: "600002", action: "observe" }],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.observationRecommendations({ strategy: "tomorrow", historical: true, items: mixedItems }))),
  [],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.snapshotNotice({
    status: "ready",
    strategy: "tomorrow",
    frozen: true,
    phase: "before_close",
    fusion_mode: "local_degraded",
    degraded_reasons: [
      "main:board_data_reliability_below_threshold",
      "deepseek_pending",
    ],
  }))),
  {
    level: "warning",
    message: "15:00 已冻结 · 名单与评分不变 · 行情按最新可用报价展示 · 冻结时降级：主板板块数据可靠度不足、模型复核未在冻结前完成（已按本地评分固化）",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.snapshotNotice({
    status: "ready",
    strategy: "tomorrow",
    historical: false,
    frozen: true,
    phase: "close_fallback",
    published_at: "2026-07-22T15:01:00+08:00",
    degraded_reasons: [],
  }))),
  {
    level: "ok",
    message: "已冻结 · 收盘补算 · 仅本地评分 · 15:01:00",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.snapshotNotice({
    status: "ready",
    strategy: "long",
    historical: false,
    frozen: false,
    phase: "long_current",
    published_at: "2026-07-22T15:01:00+08:00",
    degraded_reasons: [],
  }))),
  {
    level: "ok",
    message: "长期实时数据 · 不评分、不冻结 · 发布于 15:01:00",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.snapshotNotice({
    status: "ready",
    strategy: "tomorrow",
    historical: true,
    trade_date: "2026-07-22",
    frozen: true,
    phase: "before_close",
    degraded_reasons: [],
  }))),
  {
    level: "ok",
    message: "历史快照 · 名单与评分为当日冻结结果 · 行情按最新可用报价展示",
  },
);
const longPayload = {
  strategy: "long",
  long_groups: [
    {
      name: "半导体设备",
      category: "chokepoint",
      source_section: "document_scan",
      codes: ["600002", "600001", "600003"],
      count: 3,
      sections: [
        { source_section: "document_scan", codes: ["600002", "600001"] },
        { source_section: "current_leaders", codes: ["600003"] },
      ],
    },
    { name: "具身智能", category: "future_growth", codes: ["600004", "600002"], count: 2 },
    { name: "芯片与电子", category: "low_price_potential", codes: ["600003", "600001"], count: 2 },
    { name: "算力与卫星", category: "low_price_potential", codes: ["600004", "600002"], count: 2 },
  ],
};
const longItems = [
  { code: "600001", rank: 11 },
  { code: "600002", rank: 12 },
  { code: "600003", rank: 13 },
  { code: "600004", rank: 14 },
];
const longAverage = state.longGroupAveragePct(longPayload.long_groups[0], [
  { code: "600001", pct_change: 1.2 },
  { code: "600002", pct_change: -0.4 },
  { code: "600003", pct_change: null },
  { code: "600004", pct_change: 99 },
]);
assert.ok(Math.abs(longAverage.average - 0.4) < 1e-12);
assert.strictEqual(longAverage.validCount, 2);
assert.strictEqual(longAverage.totalCount, 3);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.longGroupAveragePct(longPayload.long_groups[1], [
    { code: "600004", pct_change: null },
    { code: "600002", pct_change: "" },
  ]))),
  { average: null, validCount: 0, totalCount: 2 },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.longGroupAveragePct(longPayload.long_groups[2], [
    { code: "600003", pct_change: 0 },
    { code: "600001", pct_change: Number.NaN },
  ]))),
  { average: 0, validCount: 1, totalCount: 2 },
);
const longTabElements = {
  longSidebar: { hidden: true },
  longStockHeader: { hidden: true },
  longTitle: { textContent: "" },
  longScopeTabs: { querySelectorAll() { return []; } },
  longIndustryTabs: { innerHTML: "" },
  longMeta: { textContent: "" },
  longStockContext: { textContent: "" },
};
const longTabState = { longScope: "chokepoint", longGroup: "" };
state.longGroupRenderBar(longTabElements, longTabState, {
  ...longPayload,
  items: [
    { code: "600001", pct_change: 1.2 },
    { code: "600002", pct_change: -0.4 },
    { code: "600003", pct_change: null },
  ],
});
assert.match(longTabElements.longIndustryTabs.innerHTML, /半导体设备/);
assert.match(longTabElements.longIndustryTabs.innerHTML, /long-industry-average positive/);
assert.match(longTabElements.longIndustryTabs.innerHTML, /\+0\.40%/);
assert.match(longTabElements.longIndustryTabs.innerHTML, /有效行情 2\/3 只/);
assert.match(longTabElements.longIndustryTabs.innerHTML, />3 只<\/b>/);
state.longGroupRenderBar(longTabElements, longTabState, {
  ...longPayload,
  items: [
    { code: "600001", pct_change: -1 },
    { code: "600002", pct_change: -2 },
    { code: "600003", pct_change: null },
  ],
});
assert.match(longTabElements.longIndustryTabs.innerHTML, /long-industry-average negative/);
assert.match(longTabElements.longIndustryTabs.innerHTML, /-1\.50%/);
longTabState.longScope = "future_growth";
longTabState.longGroup = "";
state.longGroupRenderBar(longTabElements, longTabState, {
  ...longPayload,
  items: [{ code: "600004", pct_change: null }],
});
assert.match(longTabElements.longIndustryTabs.innerHTML, /long-industry-average is-unavailable/);
assert.match(longTabElements.longIndustryTabs.innerHTML, />--<\/em>/);
assert.match(longTabElements.longIndustryTabs.innerHTML, /有效行情 0\/2 只/);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.longGroupNormalized(longPayload, "chokepoint"))),
  [
    {
      key: "document_scan:半导体设备",
      name: "半导体设备",
      category: "chokepoint",
      source_section: "document_scan",
      sections: [
        { source_section: "document_scan", codes: ["600002", "600001"] },
        { source_section: "current_leaders", codes: ["600003"] },
      ],
      codes: ["600002", "600001", "600003"],
      count: 3,
    },
  ],
);
assert.deepStrictEqual(
  JSON.parse(
    JSON.stringify(
      state.longGroupVisibleRecommendations(longPayload, longItems, "chokepoint", "document_scan:半导体设备"),
    ),
  ),
  [
    { code: "600002", rank: 1, long_section: "document_scan", long_section_divider: false },
    { code: "600001", rank: 2, long_section: "document_scan", long_section_divider: false },
    { code: "600003", rank: 3, long_section: "current_leaders", long_section_divider: true },
  ],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.longGroupVisibleRecommendations(longPayload, longItems, "future_growth", "具身智能"))),
  [{ code: "600004", rank: 1 }, { code: "600002", rank: 2 }],
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.longGroupVisibleRecommendations(longPayload, longItems, "low_price_potential", "算力与卫星"))),
  [{ code: "600004", rank: 1 }, { code: "600002", rank: 2 }],
);
{
  const scope = "low_price_potential";
  const sample = sandbox.window.TraderDashboardTest.normalizeFreezePayload({
    ...longPayload, status: "ready", items: [
      { code: "600001", quote: { price: 12.71 }, selection_anchor: { date: "2026-09-01", price: 11.8 },
        long_review: { status: "pass", tags: ["增长延续", "负债率下降"], reasons: ["曾 ST 未核实"],
          report_date: "2026-09-30", reviewed_on: "2026-12-27", filing_verified_on: "2026-11-03",
          close_date: "2026-12-25", close_price: 12.42, pe: 18.33, pb: 1.73,
          peer_industry: "计算机", peer_count: 42, peer_pe: 20.64, peer_pb: 1.35 } },
      { code: "600002", long_review: { status: "pass", tags: ["增长延续"], reasons: [] } },
      { code: "600003", long_review: { status: "fail", tags: [], reasons: ["扣非转亏 <test>"] } },
      { code: "600004" },
    ],
  }, "long", "", "current");
  const codes = (status, tags = [], group = "") =>
    Array.from(state.longGroupVisibleRecommendations(sample, sample.items, scope, group, { status, tags }), item => item.code);
  const tab = { longScope: scope, longGroup: "" };
  state.longGroupRenderBar(longTabElements, tab, sample);
  assert.strictEqual(tab.longGroup, "all");
  assert.match(longTabElements.longIndustryTabs.innerHTML, /全部低价股/);
  assert.strictEqual(longTabElements.longMeta.textContent, "2 个分组");
  assert.deepStrictEqual(codes("all"), ["600003", "600001", "600004", "600002"]);
  assert.deepStrictEqual(codes("pass", ["增长延续"]), ["600001", "600002"]);
  assert.deepStrictEqual(codes("all", ["增长延续", "负债率下降"]), ["600001"]);
  assert.deepStrictEqual(codes("pass", ["负债率下降"], "算力与卫星"), []);
  assert.deepStrictEqual(codes("pending"), ["600004"]);
  assert.deepStrictEqual(codes("fail"), ["600003"]);
  assert.strictEqual(sample.items[0].selection_price, 11.8);
  const rows = sandbox.window.TraderRender.tableRows(sample.items, sample, true);
  assert.match(rows, /尚无可用的财务复核结果/);
  assert.match(rows, /扣非转亏 &lt;test&gt;/);
  assert.doesNotMatch(rows, /<test>/);
  const detail = state.drawer(sample.items[0], sample);
  for (const label of ["曾 ST 未核实", "增长延续", "负债率下降", "2026-09-30", "2026-12-27", "11.80", "12.71",
    "2026-11-03", "2026-12-25", "12.42", "18.33", "1.73", "简单年化", "计算机", ">42<", "20.64", "1.35"]) {
    assert(detail.includes(label), label);
  }
  assert.match(detail, /未复权收盘价（元）<\/span><strong>12\.42</);
  assert.doesNotMatch(state.drawer(sample.items[3], sample), /同业 PE|简单年化|未复权收盘价/);
  assert.doesNotMatch(detail, /最终评分|冻结排名/);
}
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.recommendationSummary(
    {
      status: "ready",
      stale: false,
      degraded_reasons: [],
    },
    [
      { scores: { final_score: 83.4 }, review_outcome: "applied" },
      { scores: { final_score: 78.25 }, review_outcome: null },
    ],
  ))),
  {
    topScore: "83.40",
    modelReview: "1 / 2",
    dataQuality: "正常",
    dataQualityTitle: "",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.recommendationSummary(
    {
      status: "ready",
      score_status: "not_applicable",
      stale: false,
      degraded_reasons: [],
    },
    [{ scores: { final_score: 0 }, review: null }],
  ))),
  {
    topScore: "-",
    modelReview: "-",
    dataQuality: "正常",
    dataQualityTitle: "",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.recommendationSummary(
    {
      status: "not_ready",
      stale: true,
      degraded_reasons: ["snapshot_not_ready"],
    },
    [],
  ))),
  {
    topScore: "-",
    modelReview: "-",
    dataQuality: "无数据",
    dataQualityTitle: "荐股快照尚未就绪",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(state.recommendationSummary(
    {
      status: "ready",
      stale: false,
      degraded_reasons: ["model_unavailable", "quote_fallback"],
    },
    [{ scores: { final_score: null }, review: null }],
  ))),
  {
    topScore: "-",
    modelReview: "0 / 1",
    dataQuality: "降级 · 2项",
    dataQualityTitle: "模型服务暂不可用、行情已使用备用数据",
  },
);
assert.deepStrictEqual(
  JSON.parse(JSON.stringify(sandbox.window.TraderRender.reasonLabels([
    "main:board_data_reliability_below_threshold",
    "corporate_risk_window_unavailable",
    "strategy_history_coverage_partial",
    "structured_risk_unavailable",
    "cross_source_deviation",
    "history_data_degraded",
  ]))),
  [
    "主板：板块数据可靠度不足",
    "近一年公司风险覆盖不足",
    "候选历史数据覆盖不完整",
    "结构化风险数据尚未就绪",
    "跨源价格校验存在偏差",
    "历史行情数据可靠度不足",
  ],
);
assert.strictEqual(
  sandbox.window.TraderRender.statusErrorLabel(
    "TopK live overlay degraded: market-data result completed after its batch deadline",
  ),
  "TopK 行情刷新暂时降级",
);
assert.strictEqual(sandbox.window.TraderRender.fusionModeLabel("local_degraded"), "本地评分模式");
assert.strictEqual(sandbox.window.TraderRender.actionReason("industry_limit"), "超过行业集中度上限");
assert.strictEqual(sandbox.window.TraderRender.actionReason("top_k_limit"), "位于正式候选池名额之外");
const pausedSeat = sandbox.window.TraderFreezePayload.applyLiveQuote(
  { action: "executable", rank: 2, code: "600001", tier: "recommend" },
  { price: 11, at_upper_limit: true, quote_status: "live" },
);
assert.strictEqual(pausedSeat.rank, 2);
assert.strictEqual(pausedSeat.code, "600001");
assert.strictEqual(pausedSeat.action, "observe");
assert.strictEqual(pausedSeat.tier, "watch");
assert.strictEqual(pausedSeat.action_reason, "upper_price_limit");
assert.strictEqual(sandbox.window.TraderRender.actionReason(pausedSeat.action_reason), "涨停，暂停推荐");
const runtimeDiagnostics = [];
sandbox.window.TraderRender.rememberDiagnostic(runtimeDiagnostics, "raw_runtime_code");
sandbox.window.TraderRender.rememberDiagnostic(runtimeDiagnostics, "raw_runtime_code");
assert.deepStrictEqual(JSON.parse(JSON.stringify(runtimeDiagnostics)), ["raw_runtime_code"]);
assert.strictEqual(state.isSnapshotNotFound({ code: "snapshot_not_found" }), true);
assert.strictEqual(state.isSnapshotNotFound({ code: "other" }), false);
assert(streamSource.includes("const STREAM_RETRY_INITIAL_MS = 1000;"), "SSE reconnect must retry after one second");
assert(streamSource.includes("const FALLBACK_POLL_MS = 3000;"), "disconnect polling must reconcile within three seconds");
const overlayPatchBody = source.match(/function applyOverlayPatch\(patch\) \{([\s\S]*?)\n  \}\n\n  function requestRecommendationResync/);
assert(overlayPatchBody, "overlay patch function must remain inspectable");
assert(!overlayPatchBody[1].includes("renderPayload(state.payload)"), "overlay patches must not rebuild the full table");
assert(overlayPatchBody[1].includes("top_scores: (state.payload.top_scores || []).map(updateQuotedItem)"),
  "overlay patches must update visible six-seat quote details without changing score identity");

async function verifyAtomicBatchCache() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const ui = dashboard.state;
  const painted = [], resyncs = [];
  dashboard.configureBatchTest((value) => painted.push(value), (reason) => resyncs.push(reason));
  ui.profile = "v1";
  ui.strategy = "tomorrow";
  ui.date = "";
  ui.view = "current";
  ui.payloads.clear();
  const batch = (sequence) => ({
    round_sequence: sequence,
    published_strategies: { v1: ["tomorrow", "d25"], v5: ["tomorrow", "d25"] },
    profiles: Object.fromEntries(["v1", "v5"].map((profile) => [profile,
      Object.fromEntries(["tomorrow", "d25"].map((strategy) => {
        const version = `${profile}-${strategy}-${sequence}`;
        return [strategy, {
          ...coveragePatch, strategy, scoring_profile: profile,
          base_projection_version: "",
          publication_id: version, snapshot_id: version, projection_version: version,
          publication_sequence: sequence,
        }];
      })),
    ])),
  });
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(1)), true);
  assert.strictEqual(painted.length, 1);
  assert.strictEqual(ui.payloads.size, 4);
  for (const value of ui.payloads.values()) assert.strictEqual(value.round_sequence, 1);
  assert.strictEqual(ui.payloads.get("v1:d25:current").snapshot_id, "v1-d25-1");
  assert.strictEqual(ui.payloads.get("v5:d25:current").scoring_profile, "v5");
  const firstBatch = ui.payloads;
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(1)), false);
  assert.strictEqual(ui.payloads, firstBatch, "an identical replay leaves all projections and overlays intact");
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(2)), true);
  const newerBatch = ui.payloads;
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(1)), false);
  assert.strictEqual(ui.payloads, newerBatch, "same-day old event must not roll back any head");
  const restarted = batch(1);
  for (const pair of Object.values(restarted.profiles)) {
    for (const value of Object.values(pair)) value.publication_sequence = 3;
  }
  assert.strictEqual(dashboard.applyRecommendationBatch(restarted), true,
    "a restarted event stream must use the actual publication watermark, not its reset round counter");
  ui.payloads = firstBatch;
  painted.length = 1;

  const before = ui.payloads;
  const incomplete = batch(2);
  delete incomplete.profiles.v5.d25;
  assert.strictEqual(dashboard.applyRecommendationBatch(incomplete), false);
  assert.strictEqual(ui.payloads, before, "invalid final branch must leave every cache unchanged");
  assert.strictEqual(painted.length, 1);
  assert.strictEqual(resyncs.length, 1);

  const withGap = batch(2);
  delete withGap.profiles.v5.d25;
  withGap.published_strategies.v5 = ["tomorrow"];
  withGap.round_head_gaps = { v5: [{ strategy: "d25", reason: "scoring_failed" }] };
  assert.strictEqual(dashboard.applyRecommendationBatch(withGap), false);
  assert.strictEqual(ui.payloads, before, "gap must reconcile the entire batch before replacing any entry");
  assert.strictEqual(resyncs.at(-1), "round_head_gap");

  ui.date = "2026-07-22";
  const historical = ui.payload;
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(2)), false);
  assert.strictEqual(ui.payload, historical, "background batch must not replace the selected history");
  assert.strictEqual(painted.length, 1);
  for (const value of ui.payloads.values()) assert.strictEqual(value.round_sequence, 2);

  ui.date = "";
  ui.strategy = "long";
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(3)), false);
  assert.strictEqual(painted.length, 1, "Long must retain its independent display");

  ui.strategy = "tomorrow";
  let resolveResponse;
  sandbox.fetch = () => new Promise((resolve) => { resolveResponse = resolve; });
  const request = dashboard.requestRecommendations("d25", "", "current");
  const oldBatch = {
    profiles: Object.fromEntries(["v1", "v5"].map((profile) => [profile,
      Object.fromEntries(["tomorrow", "d25"].map((strategy) => [strategy, {
        ...ui.payloads.get(`${profile}:${strategy}:current`), view: "current",
      }])),
    ])),
  };
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(4)), true);
  resolveResponse({
    ok: true, status: 200,
    json: async () => oldBatch,
    headers: { get: () => '"old-etag"' },
  });
  const returned = await request;
  assert.strictEqual(returned.snapshot_id, "v1-d25-4", "late HTTP response must yield the newer batch cache");
  assert.strictEqual(ui.payloads.get("v1:d25:current"), returned);
  assert.strictEqual(ui.etags.has("v1:d25:current"), false);
  const protectedCache = ui.payloads;
  ui.payloads.set("v1:d25:current", { ...returned, frozen: true });
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(5)), true);
  assert.strictEqual(ui.payloads.get("v1:d25:current"), protectedCache.get("v1:d25:current"));
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-5", "other eligible heads advance in the same commit");
  const nextDay = batch(6);
  for (const pair of Object.values(nextDay.profiles)) {
    for (const item of Object.values(pair)) item.trade_date = "2026-07-24";
  }
  assert.strictEqual(dashboard.applyRecommendationBatch(nextDay), true, "previous-day formal cache must not block a new trading day");
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(5)), false, "old-day replay must not roll back the new batch");
  const mixedDate = batch(7);
  mixedDate.profiles.v1.tomorrow.trade_date = "2026-07-25";
  assert.strictEqual(dashboard.applyRecommendationBatch(mixedDate), false);
  for (const value of ui.payloads.values()) assert.strictEqual(value.round_sequence, 6);

  const responseBatch = structuredClone(oldBatch);
  for (const pair of Object.values(responseBatch.profiles)) {
    for (const value of Object.values(pair)) value.trade_date = "2026-07-26";
  }
  let fetches = 0;
  sandbox.fetch = async (url) => {
    assert.strictEqual(url, "/api/freezes/current");
    fetches += 1;
    return { ok: true, json: async () => responseBatch };
  };
  const [tomorrow, d25] = await Promise.all([
    dashboard.requestRecommendations("tomorrow", "", "current"),
    dashboard.requestRecommendations("d25", "", "current"),
  ]);
  assert.strictEqual(fetches, 1, "short strategies must share one complete HTTP response");
  assert.strictEqual(tomorrow.trade_date, "2026-07-26");
  assert.strictEqual(d25.trade_date, tomorrow.trade_date);
  const httpCurrent = ui.payloads;
  const oldSameDay = batch(2);
  for (const pair of Object.values(oldSameDay.profiles)) {
    for (const value of Object.values(pair)) value.trade_date = "2026-07-26";
  }
  assert.strictEqual(dashboard.applyRecommendationBatch(oldSameDay), false);
  assert.strictEqual(ui.payloads, httpCurrent, "HTTP watermark must reject old SSE replay after reconnect");
  const completeCache = ui.payloads;
  delete responseBatch.profiles.v5.d25;
  await assert.rejects(dashboard.requestRecommendations("tomorrow", "", "current"));
  assert.strictEqual(ui.payloads, completeCache, "malformed HTTP batch must not replace any cache");

  const httpBatch = (sequence) => {
    const result = batch(sequence);
    for (const pair of Object.values(result.profiles)) {
      for (const lane of Object.values(pair)) {
        Object.assign(lane, {
          view: "current", status: "ready", freeze_version: lane.snapshot_id, items: [],
          observed_at: lane.published_at, stage: lane.phase, score_status: "scored",
        });
      }
    }
    return result;
  };
  const complete = (profiles) => ({ ok: true, json: async () => profiles });
  ui.payloads.clear();
  dashboard.applyRecommendationBatch(batch(4));
  sandbox.fetch = () => new Promise((resolve) => { resolveResponse = resolve; });
  const waiting = dashboard.loadRecommendations("manual");
  dashboard.applyRecommendationBatch(batch(5));
  const mixed = httpBatch(5);
  mixed.profiles.v1.tomorrow = { ...httpBatch(6).profiles.v1.tomorrow, frozen: true };
  mixed.profiles.v1.d25 = httpBatch(4).profiles.v1.d25;
  const retained = { status: "retained", reason: "scoring_failed", failed_at: "2026-07-23T14:33:00+08:00" };
  mixed.profiles.v5.d25.head_availability = retained;
  resolveResponse(complete(mixed));
  await waiting;
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-6");
  assert.strictEqual(painted.at(-1).frozen, true, "late formal HTTP response must reach the visible screen");
  assert.strictEqual(ui.payloads.get("v1:d25:current").publication_sequence, 5);
  assert.strictEqual(ui.payloads.get("v5:d25:current").head_availability.reason, "scoring_failed");
  dashboard.applyRecommendationBatch(batch(5));
  assert.strictEqual(ui.payloads.get("v5:d25:current").head_availability.reason, "scoring_failed");
  dashboard.applyRecommendationBatch(batch(7));
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-6");
  assert.strictEqual(ui.payloads.get("v5:d25:current").head_availability, null);
  const conflicting = httpBatch(8);
  conflicting.profiles.v1.tomorrow.frozen = true;
  sandbox.fetch = async () => complete(conflicting);
  await dashboard.loadRecommendations("manual");
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-6", "first formal freeze wins even over a later formal identity");

  const nextSession = httpBatch(6);
  nextSession.profiles.v1.tomorrow.head_availability = { ...retained, trade_date: "2026-07-24" };
  sandbox.fetch = async () => complete(nextSession);
  await dashboard.loadRecommendations("manual");
  assert.strictEqual(ui.payload.head_availability.trade_date, "2026-07-24");
  dashboard.applyRecommendationBatch(batch(9));
  assert.strictEqual(ui.payload.head_availability.trade_date, "2026-07-24", "prior-day replay must preserve the next session's failure");

  const empty = httpBatch(5);
  for (const pair of Object.values(empty.profiles)) {
    for (const lane of Object.values(pair)) Object.assign(lane, {
      status: "not_ready", freeze_version: null, publication_sequence: null, observed_at: null,
      snapshot_id: null, projection_version: null, publication_id: null, stage: null,
    });
  }
  ui.payloads.clear();
  ui.payload = null;
  sandbox.Date = class extends Date { static now() { return Date.parse("2026-07-23T14:32:01+08:00"); } };
  const pending = [];
  sandbox.fetch = () => new Promise((resolve) => pending.push(resolve));
  let confirmation;
  dashboard.configureBatchTest((value) => painted.push(value), () => {
    confirmation = dashboard.loadRecommendations("resync_test");
  });
  const initial = dashboard.loadRecommendations("strategy");
  dashboard.applyRecommendationBatch(batch(6));
  const six = ui.payloads;
  pending.shift()(complete(empty));
  await initial;
  assert.strictEqual(ui.payloads, six, "an empty HTTP response cannot clear an in-flight publication");
  assert.strictEqual(pending.length, 1);
  const unavailable = { ok: false, status: 503, json: async () => ({}) };
  pending.shift()(unavailable);
  await confirmation;
  assert.deepStrictEqual(Array.from(ui.payloads.values(), (item) => item.publication_sequence), [6, 6, 6, 6]);
  Object.assign(ui, { profile: "v5", strategy: "d25", payload: null });
  sandbox.fetch = async () => unavailable;
  await dashboard.loadRecommendations("strategy");
  assert.strictEqual(ui.payload.snapshot_id, "v5-d25-6");
  sandbox.fetch = () => new Promise((resolve) => { resolveResponse = resolve; });
  const nextRead = dashboard.loadRecommendations("manual");
  dashboard.applyRecommendationBatch(batch(7));
  const newDay = structuredClone(empty);
  for (const pair of Object.values(newDay.profiles)) {
    for (const lane of Object.values(pair)) lane.trade_date = "2026-07-24";
  }
  resolveResponse(complete(newDay));
  await nextRead;
  assert.strictEqual(ui.payload.status, "not_ready");
  assert.strictEqual(ui.payload.trade_date, "2026-07-24");
  delete sandbox.Date;
  ui.payloads.clear();
  Object.assign(ui, { profile: "v1", strategy: "tomorrow", payload: null });
  sandbox.fetch = async () => complete(empty);
  await dashboard.loadRecommendations("manual");
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(5)), false);
  await confirmation;
  assert.strictEqual(ui.payload.status, "not_ready", "unpublished close must survive a replayed intraday round");
  sandbox.fetch = async () => complete(httpBatch(7));
  assert.strictEqual(dashboard.applyRecommendationBatch(batch(7)), false);
  await confirmation;
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-7", "real intraday readiness is recovered by the same HTTP query");

  function preview(generation, publication, stamp, useHttp) {
    const value = useHttp ? httpBatch(publication) : batch(publication);
    for (const pair of Object.values(value.profiles)) {
      for (const lane of Object.values(pair)) Object.assign(lane, {
        run_mode: "preview", input_versions: { preview_run_id: generation }, generated_at: stamp,
        observed_at: stamp, published_at: stamp,
      });
    }
    return value;
  }
  ui.payloads.clear();
  const oldRun = preview("preview-a", 9, "2026-07-25T08:01:00+08:00", false);
  const newRun = preview("preview-b", 1, "2026-07-25T10:01:00+08:00", false);
  assert.strictEqual(dashboard.applyRecommendationBatch(oldRun), true);
  assert.strictEqual(dashboard.applyRecommendationBatch(newRun), true);
  assert.strictEqual(dashboard.applyRecommendationBatch(oldRun), false);
  sandbox.fetch = async () => complete(preview("preview-a", 10, "2026-07-25T08:30:00+08:00", true));
  await dashboard.loadRecommendations("manual");
  assert.strictEqual(ui.payload.input_versions.preview_run_id, "preview-b");
  sandbox.fetch = async () => complete(preview("preview-c", 1, "2026-07-25T11:01:00+08:00", true));
  await dashboard.loadRecommendations("manual");
  assert.strictEqual(ui.payload.input_versions.preview_run_id, "preview-c", "new preview process resets its own counter");
  assert.strictEqual(dashboard.applyRecommendationBatch(newRun), false);

  ui.payloads.clear();
  ui.payload = null;
  const requested = [];
  let finishStatus;
  sandbox.fetch = async (url, options) => {
    requested.push(url);
    assert(options.signal instanceof AbortSignal);
    if (url.startsWith("/api/status")) return new Promise((resolve) => { finishStatus = resolve; });
    return complete(httpBatch(10));
  };
  const visible = dashboard.showProfile();
  const pendingStatus = dashboard.loadStatus();
  assert.deepStrictEqual(requested, ["/api/freezes/current", "/api/status?profile=v1"]);
  await Promise.race([visible, new Promise((resolve) => setImmediate(resolve))]);
  assert.strictEqual(ui.payload.snapshot_id, "v1-tomorrow-10");
  assert.strictEqual(requested.length, 2, "one batch paints the current view without a date directory or status reply");
  ui.profile = "v5";
  finishStatus(complete({}));
  assert.strictEqual(await pendingStatus, null, "a status reply from another profile must be discarded");

  ui.payload = null;
  ui.payloads.clear();
  sandbox.fetch = async () => ({ ok: false, json: async () => ({}) });
  await dashboard.loadRecommendations("strategy");
  assert.strictEqual(ui.payload, null);
  sandbox.fetch = async () => complete(httpBatch(11));
  const status = (value) => ({ strategies: { tomorrow: value } });
  await dashboard.reconcileRecommendationIdentity(status(httpBatch(11).profiles.v5.tomorrow));
  assert.strictEqual(ui.payload.snapshot_id, "v5-tomorrow-11", "status recovers a failed initial batch without SSE");
  sandbox.fetch = async () => complete(httpBatch(12));
  await dashboard.reconcileRecommendationIdentity(status(httpBatch(12).profiles.v5.tomorrow));
  assert.strictEqual(ui.payload.snapshot_id, "v5-tomorrow-12", "status repairs a lost projection event");
  sandbox.fetch = async () => complete(empty);
  await dashboard.reconcileRecommendationIdentity(status(empty.profiles.v5.tomorrow));
  assert.strictEqual(ui.payload.status, "not_ready", "a missing formal close replaces the intraday view");
  assert.strictEqual(ui.payload.snapshot_id, null);
  assert.strictEqual(dashboard.reconcileRecommendationIdentity(status(empty.profiles.v5.tomorrow)), undefined);

  ui.runtimePhase = "morning_main";
  for (const reason of ["scoring_output_unavailable", "model_scoring_deadline"]) {
    const failed = structuredClone(empty);
    const lane = failed.profiles.v5.tomorrow;
    lane.projection_version = `+head-gap:${lane.trade_date}:${retained.failed_at}:${reason}`;
    lane.head_availability = { ...retained, status: "unavailable", reason };
    const { status: readiness, trade_date, projection_version } = lane;
    const summary = status({ status: readiness, trade_date, projection_version });
    sandbox.fetch = async () => complete(failed);
    await dashboard.reconcileRecommendationIdentity(summary);
    assert.strictEqual(ui.payload.head_availability.reason, reason, "a missed failure event must be recovered by status");
    assert.strictEqual(dashboard.reconcileRecommendationIdentity(summary), undefined, "unchanged failure is already visible");
  }
  const draft = structuredClone(empty);
  draft.profiles.v5.tomorrow.projection_version = "unpublished-draft";
  draft.profiles.v5.tomorrow.draft = { items: [], top_scores: [] };
  sandbox.fetch = async () => complete(draft);
  await dashboard.reconcileRecommendationIdentity(status(empty.profiles.v5.tomorrow));
  assert.strictEqual(ui.payload.head_availability, undefined, "the failed head was cleared before the first publication");
  assert.strictEqual(ui.payload.projection_version, "unpublished-draft");
  assert.strictEqual(dashboard.reconcileRecommendationIdentity(status(empty.profiles.v5.tomorrow)), undefined,
    "the status projection intentionally omits an unpublished draft");
  sandbox.fetch = async () => complete(httpBatch(13));
  await dashboard.reconcileRecommendationIdentity(status(httpBatch(13).profiles.v5.tomorrow));
  assert.strictEqual(ui.payload.snapshot_id, "v5-tomorrow-13");
}

async function verifyLongCurrentQuote() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const raw = {
    status: "ready", strategy: "long", view: "current", score_status: "not_applicable", scoring_profile: "v2",
    trade_date: "2026-07-26", publication_id: "long-publication", projection_version: "long-projection",
    items: [{ code: "600001", name: "长期观察股票", quote: { price: 10.28, pct_change: 2.8 } }],
  };
  sandbox.fetch = async (url) => {
    assert.strictEqual(url, "/api/freezes/long/current?profile=v2");
    return { ok: true, status: 200, json: async () => raw, headers: { get: () => null } };
  };
  const current = await dashboard.requestRecommendations("long", "", "current");
  assert.strictEqual(current.items[0].pct_change, 2.8);
  assert.match(state.tableRows(current.items, current), /<td class="positive">\+2\.80%<\/td>/);
  assert.strictEqual(state.freezePayloadCompatibility({ ...raw, frozen: true }).compatible, false);
  assert.strictEqual(state.freezePayloadCompatibility({ ...raw, view: "history" }).compatible, false);
  assert.strictEqual(state.freezePayloadCompatibility({ ...raw, score_status: "scored" }).compatible, false);
  assert.strictEqual(state.freezePayloadCompatibility({ ...raw, strategy: "tomorrow" }).compatible, false);
  assert.strictEqual(state.freezePayloadCompatibility({ ...raw, strategy: "d25", frozen: false }).compatible, true);

  const close = "2026-10-22T15:00:00+08:00", previous = "2026-10-22T14:59:59+08:00";
  const retained = dashboard.normalizeFreezePayload({
    ...raw, observed_at: "2026-10-22T15:00:10+08:00", trade_date: "2026-10-22",
    degraded_reasons: ["long_quotes_stale", "long_quotes_partial"],
    items: ["600001", "600002", "600003"].map((code) => ({
      code, quote: { status: "retained", source: "sina", source_time: previous, price: 10 },
    })),
  }, "long", "", "current");
  const summary = summaryFixture();
  const market_data = { candidate_quote_latest_source: "tencent", candidate_quote_age: { latest_source_time: close } };
  const summarize = (value, rows = value.items) => state.renderSummary(
    summary, value, value.items, "closed", rows, sandbox.window.TraderSelection, sandbox.window.TraderRender,
    { market_data },
  );
  let now = Date.parse(retained.published_at);
  sandbox.Date = class extends Date { static now() { return now; } };
  summarize(retained);
  assert.match(summary.publicationStatus.textContent, /保留行情/);
  assert.match(summary.publicationMeta.textContent, /保留 3 只/);
  assert.match(state.tableRows(retained.items, retained), /保留行情/);
  assert.match(state.drawer(retained.items[0], retained), /保留行情/);
  assert.match(state.snapshotNotice(retained).message, /保留行情.*发布于 15:00:10.*已过期/);
  assert.strictEqual(state.snapshotNotice(retained).level, "warning");
  assert.strictEqual(summary.quoteAge.textContent, "11秒");
  now += 1000;
  state.updateQuoteAge(summary);
  assert.strictEqual(summary.quoteAge.textContent, "12秒");
  assert.strictEqual(summary.quoteSource.textContent, "新浪行情");
  assert.strictEqual(summary.quoteTime.textContent, "14:59:59");
  assert.strictEqual(summary.quoteFreshness.dataset.ageState, "stale");
  const live = { ...retained.items[0], quote_status: "live", source_time: close };
  const missing = { quote_status: "missing" };
  summarize(retained, [missing, live]);
  assert.strictEqual(summary.quoteTime.textContent, "15:00:00");
  assert.strictEqual(summary.quoteFreshness.dataset.ageState, "fresh");
  summarize(retained, [missing]);
  state.updateQuoteAge(summary);
  assert.strictEqual(summary.quoteSource.textContent, "来源不可用");
  assert.strictEqual(summary.quoteTime.textContent, "-");
  assert.strictEqual(summary.quoteAge.textContent, "-");
  for (const view of [{ view: "history", historical: true }, { head_availability: { status: "retained" } }]) {
    const snapshot = { ...retained, strategy: "tomorrow", ...view };
    summarize(snapshot);
    state.updateQuoteAge(summary);
    assert.strictEqual(summary.quoteTime.textContent, "14:59:59");
    summarize(snapshot, []);
    assert.strictEqual(summary.quoteTime.textContent, "-");
  }
  delete sandbox.Date;
}

async function verifyHistoricalSettlementRefresh() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const ui = dashboard.state;
  Object.assign(ui, { profile: "v3", strategy: "tomorrow", date: "2026-07-26", payload: null,
    view: "current", selectedDateAvailability: "available" });
  const painted = [];
  dashboard.configureBatchTest((payload) => painted.push(payload), () => {});
  const pending = { code: "600001", selected: true, quote: { price: 10, status: "live" }, tomorrow_outcome: "pending" };
  const raw = { status: "ready", strategy: ui.strategy, trade_date: ui.date, scoring_profile: ui.profile,
    view: "history", frozen: true, freeze_version: "history", content_hash: "digest", items: [pending] };
  const headers = [];
  const responses = [
    { ok: true, status: 200, json: async () => raw, headers: { get: () => '"pending"' } },
    { ok: true, status: 200, json: async () => ({ ...raw, items: [{ ...pending, quote: { price: 10, status: "retained" },
      tomorrow_outcome: "hit", actual_return_pct: 5 }] }), headers: { get: () => '"settled"' } },
    { status: 304 },
  ];
  sandbox.fetch = async (url, options) => {
    assert.strictEqual(new URL(url, "http://localhost").searchParams.get("include_summary"), "0");
    headers.push(options.headers["If-None-Match"]);
    return responses.shift();
  };
  for (let poll = 0; poll < 3; poll++) await dashboard.loadRecommendations("history_overlay");
  assert.deepStrictEqual(headers, [undefined, '"pending"', '"settled"']);
  assert.deepStrictEqual(painted.map(({ items }) => [items[0].quote_status, items[0].tomorrow_outcome]), [
    ["live", "pending"], ["retained", "hit"],
  ]);
  assert.strictEqual(painted[1].items[0].actual_return_pct, 5);
  const { historyRefreshDue } = sandbox.window.TraderSelection;
  const settledDay = { ...painted[1], items: [{ ...painted[1].items[0], performance: { status: "complete" } }] };
  assert.deepStrictEqual([1, 2, 3, 4, 5].filter(tick => historyRefreshDue(settledDay, tick)), [5]);
  assert(historyRefreshDue(painted[0], 1));
  assert(historyRefreshDue(painted[1], 1));
  assert(historyRefreshDue({ ...settledDay, read_reasons: ["settlement_pending"] }, 1));

  const unavailable = (reason) => ({
    ok: true, status: 200, headers: { get: () => null },
    json: async () => ({ ...raw, status: "not_ready", items: [], frozen: false, read_reasons: [reason] }),
  });
  const key = "v3:tomorrow:2026-07-26";
  ui.selectedCode = pending.code;
  sandbox.fetch = async () => unavailable("history_pending");
  await dashboard.loadRecommendations("history_overlay");
  assert.strictEqual(ui.payload, painted[1]);
  assert.match(dashboard.publicationMeta(), /正在读取历史榜单/);
  sandbox.fetch = async () => unavailable("history_unavailable");
  await dashboard.loadRecommendations("history_overlay");
  assert.strictEqual(ui.payload, painted[1]);
  assert.strictEqual(ui.selectedCode, pending.code);
  assert.strictEqual(ui.etags.get(key), '"settled"');
  assert.match(dashboard.publicationMeta(), /刷新失败/);
  sandbox.fetch = async () => ({ status: 304 });
  await dashboard.loadRecommendations("history_overlay");
  assert.strictEqual(dashboard.publicationMeta(), "不会改变正式记录");
  const quoted = { ...pending, tomorrow_outcome: null, quote: { price: 11, status: "live" } };
  const refresh = async (fields) => {
    sandbox.fetch = async () => ({ ok: true, status: 200, headers: { get: () => null },
      json: async () => ({ ...raw, items: [quoted], top_scores: [quoted], ...fields }) });
    await dashboard.loadRecommendations("history_overlay");
  };
  const waiting = { read_reasons: ["settlement_pending"] };
  await refresh(waiting);
  assert.strictEqual(ui.payload.items[0].price, 11, "a pending settlement still updates quotes");
  assert.strictEqual(ui.payload.items[0].actual_return_pct, 5);
  assert.strictEqual(ui.payload.top_scores[0].tomorrow_outcome, "hit");
  assert.match(state.tableRows(ui.payload.items, ui.payload), /data-result="hit"/);
  assert.strictEqual(ui.payload.read_reasons[0], "settlement_pending");
  for (const replacement of [{ ...waiting, content_hash: "other" }, { ...waiting, freeze_version: "other" },
    { read_reasons: ["settlement_unavailable"] }, { read_reasons: [] }]) {
    await refresh({ items: [{ ...pending, tomorrow_outcome: "hit", actual_return_pct: 5 }] });
    await refresh(replacement);
    assert.strictEqual(ui.payload.items[0].tomorrow_outcome, null);
  }
  let visibleIssues;
  dashboard.configureHealthTest((issues) => { visibleIssues = issues; });
  ui.payload.degraded_reasons = ["research_data_degraded"];
  dashboard.renderHealth();
  assert.strictEqual(visibleIssues.length, 1);
  sandbox.fetch = async () => unavailable("formal_freeze_unavailable");
  await dashboard.loadRecommendations("history_overlay");
  assert.strictEqual(ui.selectedDateAvailability, "missing");
  assert.strictEqual(ui.selectedCode, "", "confirmed absence clears the selected detail");
  assert.strictEqual(visibleIssues.length, 0);
  assert(!ui.payload && !ui.payloads.has(key) && !ui.etags.has(key));
  const ready = { ok: true, status: 200, json: async () => raw, headers: { get: () => '"ready"' } };
  const retryHeaders = [];
  sandbox.fetch = async (_url, options) => {
    retryHeaders.push(options.headers["If-None-Match"]);
    return retryHeaders.length === 1 ? unavailable("history_pending") : ready;
  };
  let retryPending;
  sandbox.window.setTimeout = (retry) => { retryPending = retry; };
  await dashboard.loadRecommendations("manual");
  sandbox.window.setTimeout = setTimeout;
  assert.strictEqual(ui.selectedDateAvailability, "pending");
  retryPending();
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(ui.selectedDateAvailability, "available");
  assert.deepStrictEqual(retryHeaders, [undefined, undefined]);
  assert.strictEqual(ui.etags.get(key), '"ready"');
  assert.strictEqual(ui.selectedCode, "");
  sandbox.fetch = async () => unavailable("formal_freeze_unavailable");
  await dashboard.loadRecommendations("history_overlay");
  assert.strictEqual(ui.selectedDateAvailability, "missing");
  let finishRead;
  sandbox.fetch = () => new Promise((resolve) => { finishRead = resolve; });
  const retry = dashboard.loadRecommendations("manual");
  await dashboard.loadRecommendations("history_overlay");
  finishRead(ready);
  await retry;
  assert.strictEqual(ui.selectedDateAvailability, "available", "polling cannot cancel a manual retry");
  assert.strictEqual(ui.etags.get(key), '"ready"');
  const confirmedPaints = painted.length;
  const inFlight = dashboard.loadRecommendations("history_overlay");
  dashboard.confirmMissingHistory(ui.strategy, ui.date);
  finishRead(ready);
  await inFlight;
  assert(!ui.payload && !ui.payloads.has(key) && !ui.etags.has(key), "a late response cannot override the directory");

  ui.projectionVersion = "old";
  ui.date = "2026-07-27";
  ui.selectedDateAvailability = "available";
  let complete, oldSignal;
  sandbox.fetch = (_url, options) => new Promise((resolve) => {
    complete = resolve;
    oldSignal = options.signal;
  });
  const late = dashboard.loadRecommendations("date");
  assert.strictEqual(ui.payload, null, "status updates must not repaint the previous date");
  assert.strictEqual(ui.projectionVersion, "");
  ui.date = "2026-07-28";
  sandbox.fetch = async () => ({ ok: false, status: 503, json: async () => ({}) });
  await dashboard.loadRecommendations("date");
  assert(oldSignal.aborted);
  complete({ ok: true, status: 200, json: async () => ({ ...raw, trade_date: "2026-07-27" }), headers: { get: () => null } });
  await late;
  assert(!ui.payloads.has("v3:tomorrow:2026-07-27"));
  assert.strictEqual(ui.payload, null, "a failed new selection cannot revive the old list");
  assert.strictEqual(ui.selectedCode, "", "a late historical response cannot reopen a detail");
  assert.strictEqual(painted.length, confirmedPaints);
  ui.payload = painted.at(-1);
  ui.date = "";
  await dashboard.loadRecommendations("date");
  assert.strictEqual(ui.payload, null, "returning to today also clears the history");
}

async function verifyCalendarRefresh() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const ui = dashboard.state;
  const dom = dashboard.configureHealthTest(() => {});
  const buttons = [];
  const create = sandbox.document.createElement;
  sandbox.document.createElement = () => ({ dataset: {}, classList: { add() {} }, setAttribute() {} });
  Object.assign(dom, {
    dateCalendarGrid: { append(button) { buttons.push(button); }, replaceChildren() { buttons.length = 0; } },
    dateCalendarStatus: {}, dateCalendarTitle: {}, dateCalendarPrevious: {}, dateCalendarNext: {},
  });
  Object.assign(ui, { calendarYear: 2026, calendarMonth: 7, calendarDates: [], calendarDatesAvailability: "unknown" });
  const listed = dates => ({ ok: true, json: async () => ({ strategy: ui.strategy, scoring_profile: ui.profile, dates }) });
  const day = () => buttons.find(button => button.dataset.tradeDate === "2026-07-26");
  const results = [
    { ok: false, status: 503, json: async () => ({ error: { code: "history_dates_pending" } }) },
    listed(["2026-07-26"]), listed(["2026-07-26"]), listed(["2026-07-26"]),
    { ok: false, status: 503, json: async () => ({ error: { code: "history_dates_unavailable" } }) },
    listed([]), listed(["2026-07-26"]),
  ];
  sandbox.fetch = async () => results.shift();
  await dashboard.refreshCalendarDates();
  const selected = day();
  assert.strictEqual(selected.disabled, false);
  const loading = dashboard.refreshCalendarDates();
  assert.strictEqual(day(), selected);
  await loading;
  assert.strictEqual(day(), selected, "an unchanged month keeps its buttons");
  ui.calendarToday = "2000-01-01";
  await dashboard.refreshCalendarDates();
  assert.notStrictEqual(day(), selected, "a new Shanghai day updates the today marker");
  await dashboard.refreshCalendarDates();
  assert.strictEqual(day().disabled, false);
  assert.match(dom.dateCalendarStatus.textContent, /刷新失败/);
  await dashboard.refreshCalendarDates();
  assert.strictEqual(day().disabled, true, "a confirmed empty month clears dates");
  await dashboard.refreshCalendarDates();
  await dashboard.changeCalendarMonth(1);
  assert.strictEqual(ui.calendarDates.length, 0);
  assert(!day());
  sandbox.document.createElement = create;
}

async function verifyHistoryWatchRelease() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const calls = [];
  sandbox.fetch = async (_url, options) => {
    calls.push(options.method);
    return { ok: calls.length !== 2 };
  };
  const tick = async (date) => {
    dashboard.state.date = date;
    dashboard.updateHistoryWatch();
    await new Promise((resolve) => setImmediate(resolve));
  };
  await tick("");
  assert.deepStrictEqual(calls, [], "viewing only today's batch needs no month registration or release");
  await tick("2026-07-26");
  await tick("");
  await tick("");
  await tick("");
  assert.deepStrictEqual(calls, ["PUT", "DELETE", "DELETE"], "retry a failed release, then stop");
  calls.length = 0;
  sandbox.fetch = async (_url, options) => {
    calls.push(options.method);
    return { ok: true };
  };
  for (const visibility of ["visible", "visible", "hidden", "hidden", "visible"]) {
    sandbox.document.visibilityState = visibility;
    await tick("2026-07-26");
  }
  await tick("");
  assert.deepStrictEqual(calls, ["PUT", "PUT", "DELETE", "PUT", "DELETE"]);
}

async function verifyStatusRecovery() {
  const dashboard = sandbox.window.TraderDashboardTest;
  let codes;
  const elements = dashboard.configureHealthTest((issues) => { codes = Array.from(issues, (issue) => issue.code); });
  sandbox.fetch = async () => ({ ok: false, json: async () => ({}) });
  await dashboard.loadStatus();
  assert.strictEqual(dashboard.state.statusPayload, null);
  assert.deepStrictEqual(codes, ["runtime_status_unavailable"]);
  dashboard.state.payload = { degraded_reasons: ["research_data_degraded"] };
  dashboard.renderHealth();
  assert.deepStrictEqual(codes, ["runtime_status_unavailable", "research_data_degraded"]);
  assert.strictEqual(elements.runtimeDot.dataset.state, "error");
  await dashboard.loadRecommendations("date");
  assert.deepStrictEqual(codes, ["runtime_status_unavailable"]);
  dashboard.state.payload = null;
  const healthy = { status: "running", runtime_started: true, runtime_version: "live", strategies: {} };
  sandbox.fetch = async () => ({ ok: true, json: async () => healthy });
  assert.strictEqual(await dashboard.loadStatus(), healthy);
  assert.deepStrictEqual(codes, []);
  assert.strictEqual(elements.runtimeDot.dataset.state, "ok");
  dashboard.state.payload = { degraded_reasons: ["research_data_degraded"] };
  dashboard.renderHealth();
  assert.strictEqual(elements.runtimeDot.dataset.state, "warn");

  sandbox.fetch = async () => ({ ok: false, json: async () => ({}) });
  await dashboard.loadStatus();
  assert.deepStrictEqual(codes, ["runtime_status_unavailable", "research_data_degraded"]);
  let finishStatus;
  sandbox.EventSource = class { addEventListener() {} close() {} };
  sandbox.fetch = async (url) => url.startsWith("/api/status")
    ? new Promise((resolve) => { finishStatus = resolve; })
    : { ok: false, json: async () => ({}) };
  dashboard.selectProfile("v1");
  const pending = dashboard.loadStatus();
  assert.deepStrictEqual(codes, []);
  assert.strictEqual(elements.runtimeDot.dataset.state, "idle");
  assert.strictEqual(elements.runtimeStatus.textContent, "正在读取状态");
  finishStatus({ ok: true, json: async () => healthy });
  assert.strictEqual(await pending, healthy);
  assert.strictEqual(elements.runtimeDot.dataset.state, "ok");
}

function verifyDetailReturnFocus() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const elements = dashboard.configureHealthTest(() => {});
  const focused = [];
  const rows = ["600001", "600000"].map((code) => ({
    dataset: { code }, focus() { focused.push(code); },
  }));
  elements.tableBody = { querySelectorAll: () => rows };
  dashboard.state.selectedCode = "600000";
  dashboard.closeDrawer(true);
  assert.deepStrictEqual(focused, ["600000"]);
  assert.strictEqual(dashboard.state.selectedCode, "");
  rows.pop();
  dashboard.state.selectedCode = "600000";
  dashboard.closeDrawer(true);
  dashboard.state.selectedCode = "600001";
  dashboard.closeDrawer();
  assert.deepStrictEqual(focused, ["600000"], "no stale focus after removal or navigation");
}

function verifyTodayNavigation() {
  const dashboard = sandbox.window.TraderDashboardTest;
  const ui = dashboard.state;
  const calls = [];
  const elements = {
    dateCalendar: { hidden: false },
    datePickerButton: { disabled: true, setAttribute() {}, focus() { calls.push("calendar-focus"); } },
    dateTodayButton: { setAttribute(name, value) { this[name] = value; }, focus() { calls.push("today-focus"); } },
    datePickerLabel: {},
  };
  dashboard.configureDateTest(elements, (reason) => calls.push(reason));
  ui.date = "2025-02-03";
  ui.strategy = "d25";
  ui.profile = "v5";
  ui.selectedDateAvailability = "missing";
  ui.calendarDatesAvailability = "loading";
  const oldSelection = ui.selectionSequence;
  const oldCalendar = ui.calendarRequestSequence;
  dashboard.selectCurrentDate();
  assert.strictEqual(ui.date, "");
  assert.strictEqual(ui.strategy, "d25");
  assert.strictEqual(ui.profile, "v5");
  assert.strictEqual(ui.selectedDateAvailability, "available");
  assert(ui.selectionSequence > oldSelection, "pending strategy history must be invalidated");
  assert(ui.calendarRequestSequence > oldCalendar, "pending month response must be invalidated");
  assert.strictEqual(elements.dateCalendar.hidden, true);
  assert.strictEqual(elements.datePickerLabel.hidden, true);
  assert.strictEqual(elements.dateTodayButton["aria-pressed"], "true");
  assert.strictEqual(elements.datePickerButton.disabled, false);
  assert.deepStrictEqual(calls, ["today-focus", "date"]);
  dashboard.selectCurrentDate();
  assert.strictEqual(calls.filter((call) => call === "date").length, 1);
  const today = sandbox.window.TraderSelection.shanghaiDate();
  assert.strictEqual(ui.calendarYear, Number(today.slice(0, 4)));
  assert.strictEqual(ui.calendarMonth, Number(today.slice(5, 7)));
  assert.strictEqual(sandbox.window.TraderSelection.shanghaiDate(new Date("2026-11-10T16:01:00Z")), "2026-11-11");
  assert.strictEqual(sandbox.window.TraderSelection.shanghaiDate(new Date("2026-12-31T16:01:00Z")), "2027-01-01");
}

function verifyClosedStreamCannotDeliverOrDisconnectItsReplacement() {
  const streams = [], applied = [], resyncs = [];
  const streamState = { strategy: "tomorrow", profile: "v1", lastEventId: 0 };
  sandbox.EventSource = class {
    constructor() { this.events = {}; streams.push(this); }
    close() {}
    addEventListener(name, callback) { this.events[name] = callback; }
  };
  sandbox.performance = { now: () => 0 };
  sandbox.window.requestAnimationFrame = () => {};
  sandbox.window.setInterval = () => 1;
  sandbox.window.clearInterval = () => {};
  sandbox.window.setTimeout = () => 2;
  sandbox.window.clearTimeout = () => {};
  const controller = sandbox.window.TraderDashboardStream.create({
    state: streamState, dom: { streamStatus: {} }, patches: {},
    diagnostics: { incrementalSseBytes: 0 }, patchToPaintSamples: [],
    formatters: { utf8Bytes: () => 2 }, applyRecommendationBatch: (payload) => applied.push(payload),
    loadStatus: () => Promise.resolve(null), loadRecommendations() {},
    requestRecommendationResync: (reason) => resyncs.push(reason),
    recordBrowserError: () => assert.fail("closed stream cannot report errors"),
  });
  controller.connect();
  controller.connect();
  streams[0].events.batch({ lastEventId: "9", data: "{}" });
  streams[0].onerror();
  assert.strictEqual(streamState.stream, streams[1]);
  assert.strictEqual(streamState.lastEventId, 0);
  assert.strictEqual(applied.length, 0);
  streams[1].onopen();
  assert.strictEqual(resyncs.length, 0);
  streams[1].events.batch({ lastEventId: "1", data: "{}" });
  assert.strictEqual(streamState.lastEventId, 1);
  assert.strictEqual(applied.length, 1);
  streams[1].onerror();
  controller.connect();
  streams[1].onopen();
  assert.strictEqual(resyncs.length, 0);
  streams[2].onopen();
  assert.deepStrictEqual(resyncs, ["stream_reconnected"], "refetch the official batch after reconnecting");
}

verifyAtomicBatchCache().then(verifyLongCurrentQuote).then(verifyHistoricalSettlementRefresh)
  .then(verifyHistoryWatchRelease).then(verifyStatusRecovery).then(verifyCalendarRefresh).then(() => {
    verifyClosedStreamCannotDeliverOrDisconnectItsReplacement();
    verifyDetailReturnFocus();
    verifyTodayNavigation();
    console.log("dashboard state contract passed");
  }).catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
