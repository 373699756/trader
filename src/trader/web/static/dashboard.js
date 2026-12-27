(function () {
  "use strict";

  const state = {
    profile: configuredScoringProfile(),
    longProfile: configuredLongProfile(),
    strategy: "tomorrow",
    view: "current",
    date: "",
    calendarYear: Number(window.TraderSelection.shanghaiDate().slice(0, 4)),
    calendarMonth: Number(window.TraderSelection.shanghaiDate().slice(5, 7)),
    calendarDates: [],
    calendarToday: "",
    calendarDatesAvailability: "unknown",
    calendarRequestSequence: 0,
    payload: null,
    payloads: new Map(),
    etags: new Map(),
    inflight: new Map(),
    stream: null,
    streamRetry: null,
    streamRetryDelayMs: 1000,
    pollTimer: null,
    lastEventId: 0,
    projectionVersion: "",
    requestSequence: 0,
    selectionSequence: 0,
    selectedDateAvailability: "available",
    runtimePhase: "",
    statusPayload: null,
    longScope: "chokepoint",
    longGroup: "",
    selectedCode: "",
    releaseMismatch: false,
  };
  const CACHE_MAX_AGE_MS = configuredSnapshotRetentionMs();
  const HISTORY_REFRESH_MS = 3000;
  const HISTORY_RETRY_MS = 250;
  const READ_TIMEOUT_MS = 8000;
  let viewReads;
  let calendarRead;
  let statusRead;
  let statusReadFailure = null;

  function readOptions(controller) {
    const timeout = AbortSignal.timeout(READ_TIMEOUT_MS);
    return { cache: "no-store", signal: controller ? AbortSignal.any([controller.signal, timeout]) : timeout };
  }
  const selection = window.TraderSelection;
  const longGroups = window.TraderLongGroups;
  const formatters = window.TraderDashboardFormatters;
  const statusView = window.TraderStatusView;
  const releaseContractDependencyMissing = !window.TraderReleaseContract;
  const releaseContract = window.TraderReleaseContract || failClosedReleaseContract();
  const patchDependencyMissing = !window.TraderDashboardPatches;
  const patches = window.TraderDashboardPatches || fallbackDashboardPatches();
  const streamDependencyMissing = !window.TraderDashboardStream;
  const patchToPaintSamples = [];
  const dom = {};
  const historyViewer = window.crypto?.randomUUID?.() || `history-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let historyWatchPending = false;
  let historyWatchNeedsRelease = false;
  let historyWatchSequence = 0;

  function updateHistoryWatch() {
    const months = new Map();
    if (state.strategy !== "long" && document.visibilityState !== "hidden") {
      if (dom.dateCalendar && !dom.dateCalendar.hidden) {
        months.set(`${state.calendarYear}-${state.calendarMonth}`, { year: state.calendarYear, month: state.calendarMonth });
      }
      const selected = monthFromDate(state.date);
      if (selected) months.set(`${selected.year}-${selected.month}`, selected);
    }
    const sequence = ++historyWatchSequence;
    if (historyWatchPending) return;
    if (!months.size && !historyWatchNeedsRelease) return;
    // Even a timed-out PUT may have reached the server. Only a confirmed DELETE clears it.
    historyWatchNeedsRelease = true;
    historyWatchPending = true;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), READ_TIMEOUT_MS);
    const url = `/api/freezes/history/watches/${encodeURIComponent(historyViewer)}`;
    fetch(url, months.size ? {
      method: "PUT", signal: controller.signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ months: [...months.values()] }),
    } : { method: "DELETE", signal: controller.signal, keepalive: true }).then((response) => {
      if (!response.ok) throw new Error("历史行情登记失败");
      if (!months.size) historyWatchNeedsRelease = false;
    }).catch(() => {
      if (state.date) stateRenderer.setNotice("历史行情预取暂不可用，稍后自动重试", "warn");
    }).finally(() => {
      historyWatchPending = false;
      window.clearTimeout(timeout);
      if (sequence !== historyWatchSequence) updateHistoryWatch();
    });
  }
  const diagnostics = {
    webSnapshotRetentionMs: CACHE_MAX_AGE_MS,
    recommendationRequests: 0,
    recommendationFullResponses: 0,
    recommendationNotModified: 0,
    recommendationPatchesApplied: 0,
    overlayPatchesApplied: 0,
    resyncRequests: 0,
    fullResponseBytes: 0,
    incrementalSseBytes: 0,
    patchToPaintDroppedSamples: 0,
    resyncReasons: {},
    browserErrors: [],
    runtimeDiagnostics: [],
  };

  function configuredSnapshotRetentionMs() {
    if (typeof document.querySelector !== "function") return 0;
    const meta = document.querySelector('meta[name="trader-web-snapshot-retention-ms"]');
    const milliseconds = Number(meta && meta.content);
    return Number.isFinite(milliseconds) && milliseconds > 0 ? milliseconds : 0;
  }
  function configuredScoringProfile() {
    if (typeof document.querySelector !== "function") return "";
    const meta = document.querySelector('meta[name="trader-default-scoring-profile"]');
    return meta && ["v1", "v2", "v3", "v5"].includes(meta.content) ? meta.content : "";
  }
  function configuredLongProfile() {
    if (typeof document.querySelector !== "function") return "v2";
    const meta = document.querySelector('meta[name="trader-long-scoring-profile"]');
    return meta && ["v1", "v2", "v3", "v5"].includes(meta.content) ? meta.content : "v2";
  }
  function deliveryProfile(strategy) {
    return strategy === "long" ? state.longProfile : state.profile;
  }
  function profileQuery() {
    return state.profile ? `profile=${encodeURIComponent(state.profile)}` : "";
  }
  function freezeProfileQuery(strategy) {
    const profile = deliveryProfile(strategy);
    return profile ? `profile=${encodeURIComponent(profile)}` : "";
  }
  if (patchDependencyMissing) {
    diagnostics.browserErrors.push("dependency_missing:TraderDashboardPatches");
  }
  if (releaseContractDependencyMissing) {
    diagnostics.browserErrors.push("dependency_missing:TraderReleaseContract");
  }
  if (streamDependencyMissing) {
    diagnostics.browserErrors.push("dependency_missing:TraderDashboardStream");
  }
  if (!window.TraderModelQuality) diagnostics.browserErrors.push("dependency_missing:TraderModelQuality");
  const streamController = (window.TraderDashboardStream || fallbackDashboardStream()).create({
    state, dom, patches, formatters, diagnostics, patchToPaintSamples,
    loadRecommendations, loadStatus, applyRecommendationPatch, applyRecommendationBatch, applyOverlayPatch,
    requestRecommendationResync, recordBrowserError,
  });
  window.TraderDashboardDiagnostics = Object.freeze({
    snapshot: () => ({
      ...diagnostics,
      resyncReasons: { ...diagnostics.resyncReasons },
      browserErrors: [...diagnostics.browserErrors],
      runtimeDiagnostics: [...diagnostics.runtimeDiagnostics],
      patchToPaint: formatters.latencySummary(patchToPaintSamples),
    }),
  });
  window.addEventListener("error", (event) => recordBrowserError("error", event.message));
  window.addEventListener("unhandledrejection", (event) => recordBrowserError("unhandledrejection", event.reason));
  let errorDrawer;
  let detailDrawer;
  let stateRenderer;
  document.addEventListener("DOMContentLoaded", init);
  function init() {
    for (const key of [
      "marketPhase", "runtimeDot", "runtimeStatus", "quoteSource", "quoteTime", "quoteAge", "quoteFreshness", "streamStatus",
      "summaryBand", "budgetPanel", "budgetStatus", "budgetMeta", "publicationStatus", "publicationMeta",
      "refreshButton", "dateControl", "dateTodayButton", "datePicker", "datePickerButton", "datePickerLabel", "dateCalendar", "dateCalendarTitle",
      "dateCalendarPrevious", "dateCalendarNext", "dateCalendarGrid", "dateCalendarStatus", "dateCalendarClose",
      "strategyDescription", "inputQualityPanel", "inputQualityStatus", "inputQualityMeta", "inputQualityBlockers", "inputQualityDegradations", "inputQualityStages", "funnelStatus", "funnelStages", "funnelMeta",
      "inputQualityStrategy", "inputQualityScoreTime", "healthBadge", "errorDetailsButton",
      "recommendationTable", "tableColumns", "tableHead", "tableBody", "sixSeatStatus", "sixSeatMeta",
      "listModel", "listModelTitle", "listModelVerdict", "listModelTimes", "modelFacts", "modelTimeFacts",
      "longScopeTabs", "longIndustryTabs", "longStockHeader", "longStockContext",
      "detailDrawer", "drawerBackdrop", "drawerCode", "drawerTitle", "drawerContent", "drawerClose",
      "observationDrawer", "observationErrorContent", "observationDrawerClose", "observationDrawerTitle", "observationErrorCount", "observationStageList",
    ]) {
      const id = key.replace(/[A-Z]/g, letter => "-" + letter.toLowerCase());
      dom[key] = document.getElementById(id);
    }
    Object.assign(dom, { resultLayout: document.getElementById("recommendation-layout"), longSidebar: document.getElementById("long-sidebar"), longTitle: document.getElementById("long-panel-title"), longMeta: document.getElementById("long-panel-meta") });
    stateRenderer = statusView.createDashboardStateRenderer(dom, state, selection, window.TraderRender, renderModelPanel);
    errorDrawer = window.TraderErrorDrawer.createErrorDrawer(dom, closeDrawer, syncDrawerBackdrop);
    detailDrawer = window.TraderDetailDrawer.create(dom.drawerContent);
    document.querySelectorAll(".strategy-tab").forEach((button) => {
      button.addEventListener("click", () => selectStrategy(button.dataset.strategy));
    });
    document.querySelectorAll(".profile-tab").forEach((button) => {
      button.addEventListener("click", () => selectProfile(button.dataset.profile));
    });
    dom.longScopeTabs.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-scope]");
      if (!button || state.longScope === button.dataset.scope) return;
      state.longScope = button.dataset.scope;
      state.longGroup = "";
      if (state.payload) renderPayload(state.payload);
    });
    dom.longIndustryTabs.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-group]");
      if (!button || state.longGroup === button.dataset.group) return;
      state.longGroup = button.dataset.group;
      if (state.payload) renderPayload(state.payload);
    });
    dom.datePickerButton.addEventListener("click", toggleDateCalendar);
    dom.dateCalendarPrevious.addEventListener("click", () => changeCalendarMonth(-1));
    dom.dateCalendarNext.addEventListener("click", () => changeCalendarMonth(1));
    dom.dateCalendarGrid.addEventListener("click", selectCalendarDate);
    dom.dateTodayButton.addEventListener("click", selectCurrentDate);
    dom.dateCalendarClose.addEventListener("click", () => closeDateCalendar(true));
    document.addEventListener("click", (event) => {
      if (!dom.datePicker.contains(event.target)) closeDateCalendar(false);
    });
    dom.refreshButton.addEventListener("click", () => loadRecommendations("manual"));
    dom.tableBody.addEventListener("click", selectRow);
    dom.tableBody.addEventListener("keydown", selectRow);
    dom.observationStageList.addEventListener("click", toggleObservationStage);
    dom.drawerClose.addEventListener("click", () => closeDrawer(true));
    dom.drawerBackdrop.addEventListener("click", () => {
      closeDrawer(true);
      errorDrawer.close(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      closeDateCalendar(true);
      closeDrawer(true);
      errorDrawer.close(true);
    });

    showProfile();
    document.addEventListener("visibilitychange", updateHistoryWatch);
    window.addEventListener("pagehide", () => {
      if (!historyWatchNeedsRelease) return;
      fetch(`/api/freezes/history/watches/${encodeURIComponent(historyViewer)}`, { method: "DELETE", keepalive: true }).catch(() => {});
    });
    window.setInterval(() => {
      updateHistoryWatch();
      if (document.visibilityState !== "hidden" && !dom.dateCalendar.hidden && state.calendarDatesAvailability !== "loading") {
        refreshCalendarDates();
      }
    }, 30000);
    connectStream();
    window.setInterval(loadStatus, 15000);
    window.setInterval(() => statusView.updateQuoteAge(dom), 1000);
    let historyTick = 0;
    window.setInterval(() => {
      if (!state.date || document.visibilityState === "hidden") return;
      if (state.selectedDateAvailability === "available" && !selection.historyRefreshDue(state.payload, ++historyTick)) return;
      loadRecommendations("history_overlay");
    }, HISTORY_REFRESH_MS);
  }

  function toggleObservationStage(event) {
    const button = event.target.closest("button[data-stage-toggle]");
    if (!button || !dom.observationStageList.contains(button)) return;
    const selection = window.getSelection?.();
    if (selection && !selection.isCollapsed
      && button.contains(selection.anchorNode) && button.contains(selection.focusNode)) return;
    const stage = button.closest(".observation-stage");
    const expanded = stage.classList.toggle("is-expanded");
    button.setAttribute("aria-expanded", String(expanded));
  }
  function showProfile() {
    const visible = selectStrategy(state.strategy);
    loadStatus();
    return visible;
  }

  function selectProfile(profile) {
    const available = Array.from(document.querySelectorAll(".profile-tab"), (button) => button.dataset.profile);
    if (!available.includes(profile) || profile === state.profile) return;
    state.profile = profile;
    state.statusPayload = null;
    statusReadFailure = null;
    state.runtimePhase = "";
    dom.runtimeStatus.textContent = "正在读取状态";
    dom.runtimeDot.dataset.state = "idle";
    dom.marketPhase.textContent = "等待运行时";
    document.querySelectorAll(".profile-tab").forEach((button) => {
      const isSelected = button.dataset.profile === profile;
      button.classList.toggle("is-active", isSelected);
      button.setAttribute("aria-selected", isSelected ? "true" : "false");
    });
    state.payload = null;
    state.lastEventId = 0;
    showProfile();
    streamController.connect();
  }

  function resetVisibleSnapshot() {
    calendarRead?.abort();
    viewReads?.abort();
    viewReads = new AbortController();
    // One current batch belongs to all profiles and strategies, including during navigation.
    for (const key of state.inflight.keys()) {
      if (key !== "current_batch") state.inflight.delete(key);
    }
    state.payload = null;
    state.projectionVersion = "";
    dom.refreshButton.classList.remove("is-busy");
    closeDrawer();
    errorDrawer.close(false);
    stateRenderer.renderLoadingState();
    renderHealth();
  }

  async function selectStrategy(strategy) {
    const nextStrategy = strategy || "tomorrow";
    if (!selection.descriptions[nextStrategy] || state.strategy === nextStrategy && state.payload) return;
    closeDateCalendar(false);
    const previousStrategy = state.strategy;
    const selectedDate = state.date;
    const selectionId = ++state.selectionSequence;
    state.requestSequence += 1;
    state.strategy = nextStrategy;
    if (selectedDate) updateHistoryWatch();
    if (nextStrategy !== "long") {
      state.longScope = "chokepoint";
      state.longGroup = "";
    }
    statusView.setObservationTriggerAvailability(dom, nextStrategy);
    dom.datePickerButton.disabled = true;
    dom.dateControl.hidden = nextStrategy === "long";
    dom.strategyDescription.textContent = selection.descriptions[nextStrategy];
    stateRenderer.setLongControls(nextStrategy === "long");
    document.querySelectorAll(".strategy-tab").forEach((button) => {
      const isSelected = button.dataset.strategy === state.strategy;
      button.classList.toggle("is-active", isSelected);
      button.setAttribute("aria-selected", isSelected ? "true" : "false");
    });
    const provisionalDate = selection.resolveStrategyDate(previousStrategy, nextStrategy, selectedDate, null);
    state.date = provisionalDate.date;
    state.selectedDateAvailability = provisionalDate.availability;
    resetVisibleSnapshot();
    const selectedMonth = monthFromDate(provisionalDate.date || selection.shanghaiDate());
    state.calendarYear = selectedMonth.year;
    state.calendarMonth = selectedMonth.month;
    updateDatePickerButton();
    state.calendarDates = [];
    state.calendarDatesAvailability = state.date ? "loading" : "unknown";
    if ((previousStrategy === "long") !== (nextStrategy === "long")) streamController.connect();
    if (!state.date) {
      dom.datePickerButton.disabled = state.strategy === "long";
      return loadRecommendations("strategy");
    }
    const dates = await loadDates(nextStrategy, selectionId, state.calendarYear, state.calendarMonth);
    if (selectionId !== state.selectionSequence) return;
    state.calendarDates = dates || [];
    state.calendarDatesAvailability = dates === null ? "unknown" : "available";
    const resolved = selection.resolveStrategyDate(previousStrategy, nextStrategy, selectedDate, dates);
    state.date = resolved.date;
    state.selectedDateAvailability = resolved.availability;
    renderCalendar();
    updateDatePickerButton();
    dom.datePickerButton.disabled = state.strategy === "long";
    if (resolved.availability === "missing") {
      confirmMissingHistory(nextStrategy, resolved.date);
      return;
    }
    await loadRecommendations("strategy");
  }

  async function loadDates(strategy, selectionId, year, month) {
    if (strategy === "long") return [];
    const requestId = ++state.calendarRequestSequence;
    calendarRead?.abort();
    const controller = new AbortController();
    calendarRead = controller;
    try {
      const query = freezeProfileQuery(strategy);
      const params = new URLSearchParams({ year: String(year), month: String(month).padStart(2, "0") });
      if (query) {
        const profile = new URLSearchParams(query).get("profile");
        if (profile) params.set("profile", profile);
      }
      const endpoint = `/api/freezes/${encodeURIComponent(strategy)}/dates?${params.toString()}`;
      const options = readOptions(controller);
      let response = await fetch(endpoint, options);
      let payload = await response.json();
      if (response.status === 503 && payload.error?.code === "history_dates_pending") {
        await new Promise(resolve => window.setTimeout(resolve, HISTORY_RETRY_MS));
        if (controller.signal.aborted || requestId !== state.calendarRequestSequence) return null;
        response = await fetch(endpoint, options);
        payload = await response.json();
      }
      if (!response.ok) throw new Error("历史日期接口请求失败");
      if (selectionId !== state.selectionSequence || requestId !== state.calendarRequestSequence || strategy !== state.strategy) return null;
      const profile = deliveryProfile(strategy);
      if (payload.strategy !== strategy
        || profile && payload.scoring_profile !== profile || !Array.isArray(payload.dates)) {
        throw new Error("历史日期接口返回格式无效");
      }
      const monthPrefix = `${String(year).padStart(4, "0")}-${String(month).padStart(2, "0")}-`;
      return Array.from(new Set(payload.dates.filter((value) => typeof value === "string" && value.startsWith(monthPrefix))));
    } catch (_error) {
      if (!controller.signal.aborted && selectionId === state.selectionSequence && strategy === state.strategy) {
        stateRenderer.setNotice("历史日期暂不可用", "warn");
      }
      return null;
    }
  }

  function monthFromDate(value) {
    const match = typeof value === "string" && /^(\d{4})-(\d{2})-\d{2}$/.exec(value);
    if (!match) return null;
    return { year: Number(match[1]), month: Number(match[2]) };
  }

  function toggleDateCalendar() {
    if (!dom.dateCalendar.hidden) {
      closeDateCalendar(false);
      return;
    }
    const selectedMonth = monthFromDate(state.date || selection.shanghaiDate());
    if (state.calendarYear !== selectedMonth.year || state.calendarMonth !== selectedMonth.month) {
      state.calendarRequestSequence += 1;
      state.calendarYear = selectedMonth.year;
      state.calendarMonth = selectedMonth.month;
      state.calendarDates = [];
      state.calendarDatesAvailability = "unknown";
    }
    renderCalendar();
    dom.dateCalendar.hidden = false;
    updateHistoryWatch();
    dom.datePickerButton.setAttribute("aria-expanded", "true");
    refreshCalendarDates();
  }

  function closeDateCalendar(restoreFocus) {
    if (!dom.dateCalendar || dom.dateCalendar.hidden) return;
    dom.dateCalendar.hidden = true;
    updateHistoryWatch();
    dom.datePickerButton.setAttribute("aria-expanded", "false");
    if (restoreFocus) dom.datePickerButton.focus();
  }

  async function refreshCalendarDates() {
    const selectionId = state.selectionSequence;
    const wasAvailable = state.calendarDatesAvailability === "available";
    state.calendarDatesAvailability = "loading";
    if (!state.calendarDates.length) renderCalendar();
    const request = loadDates(state.strategy, selectionId, state.calendarYear, state.calendarMonth);
    const requestId = state.calendarRequestSequence;
    const dates = await request;
    if (selectionId !== state.selectionSequence || requestId !== state.calendarRequestSequence) return;
    state.calendarDatesAvailability = dates === null ? "unknown" : "available";
    if (dates?.length && wasAvailable && state.calendarToday === selection.shanghaiDate()
      && state.calendarDates.join() === dates.join()) return;
    if (dates) state.calendarDates = dates;
    renderCalendar();
  }

  async function changeCalendarMonth(delta) {
    let year = state.calendarYear;
    let month = state.calendarMonth + delta;
    if (month < 1) { year -= 1; month = 12; }
    if (month > 12) { year += 1; month = 1; }
    if (year < 1 || year > 9999) return;
    state.calendarYear = year;
    state.calendarMonth = month;
    updateHistoryWatch();
    state.calendarDates = [];
    state.calendarDatesAvailability = "unknown";
    await refreshCalendarDates();
  }

  function renderCalendar() {
    if (!dom.dateCalendarGrid) return;
    const year = state.calendarYear;
    const month = state.calendarMonth;
    dom.dateCalendarTitle.textContent = `${year}年${String(month).padStart(2, "0")}月`;
    dom.dateCalendarPrevious.disabled = year === 1 && month === 1;
    dom.dateCalendarNext.disabled = year === 9999 && month === 12;
    dom.dateCalendarGrid.replaceChildren();
    const dates = state.calendarDates;
    const today = selection.shanghaiDate();
    state.calendarToday = today;
    for (const cell of selection.calendarCells(year, month, dates, state.date)) {
      if (!cell.date) {
        const empty = document.createElement("span");
        empty.setAttribute("aria-hidden", "true");
        dom.dateCalendarGrid.append(empty);
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.className = "date-calendar-day";
      if (cell.hasFreeze) button.classList.add("has-freeze");
      if (cell.selected) button.classList.add("is-selected");
      if (cell.date === today) {
        button.classList.add("is-today");
        button.setAttribute("aria-current", "date");
      }
      button.dataset.tradeDate = cell.date;
      button.textContent = cell.day;
      button.disabled = !cell.hasFreeze;
      const availability = cell.hasFreeze ? "有冻结记录"
        : state.calendarDatesAvailability === "available" ? "无冻结记录" : "冻结记录待查询";
      button.setAttribute("aria-label", `${cell.date}，${availability}`);
      button.setAttribute("aria-pressed", String(cell.selected));
      dom.dateCalendarGrid.append(button);
    }
    if (state.strategy === "long") {
      dom.dateCalendarStatus.textContent = "长期策略没有冻结历史";
    } else if (state.calendarDatesAvailability === "loading") {
      dom.dateCalendarStatus.textContent = "正在读取本月冻结日期…";
    } else if (state.calendarDatesAvailability === "unknown") {
      dom.dateCalendarStatus.textContent = dates.length
        ? "日期刷新失败，仍可选择上次读到的日期" : "日期暂不可用，关闭后重新打开可重试";
    } else if (!state.calendarDates.length) {
      dom.dateCalendarStatus.textContent = "本月没有冻结记录";
    } else {
      dom.dateCalendarStatus.textContent = "红色日期有冻结记录，点击日期查看当天记录";
    }
  }

  function updateDatePickerButton() {
    renderModelPanel();
    if (!dom.datePickerLabel) return;
    dom.datePickerLabel.textContent = state.date;
    dom.datePickerLabel.hidden = !state.date;
    dom.dateTodayButton.setAttribute("aria-pressed", String(!state.date));
    dom.datePickerButton.setAttribute("aria-label", state.date ? `查看历史推荐，已选${state.date}` : "查看历史推荐");
  }

  function selectCalendarDate(event) {
    const button = event.target.closest("button[data-trade-date]");
    if (!button || button.disabled || !dom.dateCalendarGrid.contains(button)) return;
    state.date = button.dataset.tradeDate;
    state.selectedDateAvailability = "available";
    updateDatePickerButton();
    closeDateCalendar(true);
    loadRecommendations("date");
  }

  function selectCurrentDate() {
    closeDateCalendar(false);
    dom.dateTodayButton.focus();
    if (!state.date) return;
    state.date = "";
    state.selectedDateAvailability = "available";
    // Cancel pending strategy/date-directory work before it can restore a historical date.
    state.selectionSequence += 1;
    state.calendarRequestSequence += 1;
    const { year, month } = monthFromDate(selection.shanghaiDate());
    state.calendarYear = year;
    state.calendarMonth = month;
    state.calendarDates = [];
    state.calendarDatesAvailability = "unknown";
    dom.datePickerButton.disabled = state.strategy === "long";
    updateDatePickerButton();
    if (dom.dateControl) updateHistoryWatch();
    loadRecommendations("date");
  }

  function confirmMissingHistory(strategy, selectedDate) {
    const key = recommendationKey(strategy, selectedDate, state.view);
    state.requestSequence += 1;
    state.inflight.delete(key);
    state.payloads.delete(key);
    state.etags.delete(key);
    state.selectedDateAvailability = "missing";
    dom.refreshButton.classList.remove("is-busy");
    if (dom.detailDrawer.contains(document.activeElement)) dom.datePickerButton.focus({ preventScroll: true });
    closeDrawer();
    stateRenderer.renderHistoryState(strategy, selectedDate, state.selectedDateAvailability);
    renderHealth();
  }

  async function loadRecommendations(reason) {
    const background = reason === "history_overlay";
    if (reason === "date") resetVisibleSnapshot();
    else if (!background) renderModelPanel();
    const strategy = state.strategy;
    const selectedDate = state.date;
    const view = state.view;
    const key = recommendationKey(strategy, selectedDate, view);
    if (selectedDate && state.selectedDateAvailability === "missing" && reason !== "manual") return;
    if (background && state.inflight.has(key)) return;
    const requestId = ++state.requestSequence;
    const cached = displayableCachedPayload(key, strategy, selectedDate, view);
    if (!background) dom.refreshButton.classList.add("is-busy");
    if (cached) {
      if (state.payload !== cached) {
        state.payload = cached;
        renderPayload(cached);
      }
    } else if (!background && (!state.payload || reason === "strategy" || reason === "date")) {
      if (strategy === "long" && !selectedDate) {
        const fallback = longGroups.staticFallbackPayload("long_api_pending");
        state.payload = fallback;
        renderPayload(fallback);
      } else {
        stateRenderer.renderTableState("正在读取推荐快照");
      }
    }
    try {
      const payload = await requestRecommendations(strategy, selectedDate, view);
      if (requestId !== state.requestSequence || state.releaseMismatch) return;
      if (selectedDate) {
        state.selectedDateAvailability = "available";
      }
      if (state.payload !== payload) {
        state.payload = payload;
        renderPayload(payload);
      } else if (selectedDate) {
        statusView.renderPublicationStatus(dom, payload, state.statusPayload);
        stateRenderer.setNotice(patches.snapshotNotice(payload).message);
        renderHealth();
      }
    } catch (error) {
      if (requestId !== state.requestSequence || state.releaseMismatch) return;
      if (releaseContract.isMismatchError(error)) {
        renderReleaseMismatch(error.reason);
        return;
      }
      if (selectedDate && selection.isSnapshotNotFound(error)) {
        confirmMissingHistory(strategy, selectedDate);
        return;
      }
      const latest = displayableCachedPayload(key, strategy, selectedDate, view) || cached;
      if (selectedDate) {
        state.selectedDateAvailability = error.code === "history_pending" ? "pending" : "unavailable";
        if (!latest) {
          stateRenderer.renderHistoryState(strategy, selectedDate, state.selectedDateAvailability);
          renderHealth();
          return;
        }
        renderHealth();
        if (error.code === "history_pending") {
          dom.publicationMeta.textContent = "正在读取历史榜单，保留所选日期的上次结果";
          stateRenderer.setNotice("正在读取历史榜单", "idle");
          return;
        }
      }
      if (latest) {
        state.payload = latest;
        if (selectedDate) dom.publicationMeta.textContent = "刷新失败，保留所选日期的上次结果";
        stateRenderer.setNotice("后台刷新失败，显示最近已加载快照", "warn");
      } else if (strategy === "long" && !selectedDate) {
        const fallback = longGroups.staticFallbackPayload("long_api_unavailable");
        state.payload = fallback;
        renderPayload(fallback);
      } else {
        stateRenderer.renderTableState("推荐快照读取失败");
        stateRenderer.setNotice(error instanceof Error ? error.message : "推荐快照读取失败", "error");
      }
    } finally {
      if (requestId === state.requestSequence) dom.refreshButton.classList.remove("is-busy");
      if (selectedDate && !background && requestId === state.requestSequence
        && (state.selectedDateAvailability === "pending" || state.payload?.read_reasons?.includes("settlement_pending"))) {
        window.setTimeout(() => {
          if (requestId === state.requestSequence && !state.releaseMismatch && document.visibilityState !== "hidden") {
            loadRecommendations("history_overlay");
          }
        }, HISTORY_RETRY_MS);
      }
    }
  }

  async function requestRecommendations(strategy, selectedDate, view) {
    const key = recommendationKey(strategy, selectedDate, view);
    if (!selectedDate && strategy !== "long") {
      await requestCurrentBatch();
      const payload = state.payloads.get(key);
      if (!payload) throw new Error("整批推荐快照不可用");
      return payload;
    }
    const pending = state.inflight.get(key);
    if (pending) return pending;
    const cachedAtRequest = state.payloads.get(key);
    const request = (async () => {
      const query = freezeProfileQuery(strategy);
      const endpoint = selectedDate
        ? `/api/freezes/${encodeURIComponent(strategy)}/history?date=${encodeURIComponent(selectedDate)}&include_summary=0${query ? `&${query}` : ""}`
        : `/api/freezes/${encodeURIComponent(strategy)}/current${query ? `?${query}` : ""}`;
      const headers = {};
      if (cachedAtRequest && state.etags.has(key)) headers["If-None-Match"] = state.etags.get(key);
      diagnostics.recommendationRequests += 1;
      const response = await fetch(endpoint, { ...readOptions(viewReads), headers });
      if (response.status === 304) {
        diagnostics.recommendationNotModified += 1;
        const cached = state.payloads.get(key);
        if (cached) return cached;
        throw new Error("推荐快照缓存不可用");
      }
      const rawPayload = await response.json();
      if (state.inflight.get(key) !== request) throw new Error("快照请求已取消");
      if (!response.ok) {
        const error = new Error(rawPayload.error && rawPayload.error.message ? rawPayload.error.message : "接口请求失败");
        error.code = rawPayload.error && rawPayload.error.code ? rawPayload.error.code : "";
        error.httpStatus = response.status;
        throw error;
      }
      const compatibility = releaseContract.freezePayloadCompatibility(rawPayload);
      if (!compatibility.compatible) throw releaseContract.mismatchError(compatibility.reason);
      diagnostics.recommendationFullResponses += 1;
      let payload = normalizeFreezePayload(rawPayload, strategy, selectedDate, view);
      diagnostics.fullResponseBytes += formatters.utf8Bytes(JSON.stringify(payload));
      if (payload.strategy !== strategy) throw new Error("推荐快照策略不匹配");
      if (!cacheIdentityValid(payload, strategy, selectedDate, view)) throw new Error("推荐快照身份不匹配");
      if (selectedDate && payload.status === "not_ready") {
        const error = new Error("历史快照暂不可读");
        if (payload.read_reasons?.includes("formal_freeze_unavailable")) error.code = "snapshot_not_found";
        else if (payload.read_reasons?.includes("history_pending")) error.code = "history_pending";
        throw error;
      }
      const latest = state.payloads.get(key);
      if (!selectedDate && latest && latest !== cachedAtRequest) return latest;
      if (selectedDate) payload = selection.retainPendingSettlements(latest, payload);
      const etag = response.headers.get("ETag");
      if (etag) state.etags.set(key, etag);
      else state.etags.delete(key);
      state.payloads.set(key, payload);
      return payload;
    })();
    state.inflight.set(key, request);
    try {
      return await request;
    } finally {
      if (state.inflight.get(key) === request) state.inflight.delete(key);
    }
  }

  async function requestCurrentBatch() {
    const key = "current_batch";
    const pending = state.inflight.get(key);
    if (pending) return pending;
    const before = new Map(state.payloads);
    const request = (async () => {
      diagnostics.recommendationRequests += 1;
      const response = await fetch("/api/freezes/current", readOptions());
      const raw = await response.json();
      if (!response.ok || !raw.profiles) {
        throw new Error("整批推荐快照读取失败");
      }
      const profiles = Object.entries(raw.profiles);
      if (!completeBatchProfiles(raw.profiles)) throw new Error("整批推荐档位不匹配");
      const replacements = new Map();
      let confirmNotReady = false;
      for (const [profile, pair] of profiles) {
        for (const strategy of ["tomorrow", "d25"]) {
          const value = pair[strategy];
          const compatibility = releaseContract.freezePayloadCompatibility(value);
          if (!compatibility.compatible) throw releaseContract.mismatchError(compatibility.reason);
          if (value.scoring_profile !== profile || value.strategy !== strategy || value.view !== "current") {
            throw new Error("整批推荐快照身份不匹配");
          }
          if (value.freeze_version !== null && (!Number.isSafeInteger(value.publication_sequence)
            || value.publication_sequence < 1)) throw new Error("整批推荐发布序号缺失");
          const cacheKey = `${profile}:${strategy}:current`;
          const next = normalizeFreezePayload(value, strategy, "", "current");
          const current = state.payloads.get(cacheKey);
          const changedInFlight = current !== before.get(cacheKey);
          const decision = patches.currentHeadDecision(current, next, true, changedInFlight);
          if (decision === "identity_mismatch") throw new Error("整批推荐发布身份冲突");
          if (decision === "confirm_current_batch") confirmNotReady = true;
          if (decision !== "apply") continue;
          if (current && changedInFlight) {
            if (next.status === "ready" && next.snapshot_id === current.snapshot_id && next.frozen === current.frozen
              && current.projection_version !== current.snapshot_id && current.projection_version !== next.projection_version) {
              // Retain an overlay delivered in flight while applying HTTP's per-head health.
              replacements.set(cacheKey, { ...current, head_availability: next.head_availability || null });
              continue;
            }
          }
          replacements.set(cacheKey, next);
        }
      }
      if (state.inflight.get(key) !== request) return;
      if (replacements.size) state.payloads = new Map([...state.payloads, ...replacements]);
      for (const cacheKey of replacements.keys()) state.etags.delete(cacheKey);
      diagnostics.recommendationFullResponses += 1;
      diagnostics.fullResponseBytes += formatters.utf8Bytes(JSON.stringify(raw));
      if (confirmNotReady) confirmCurrentBatch("unsequenced_current");
    })();
    state.inflight.set(key, request);
    try {
      return await request;
    } finally {
      if (state.inflight.get(key) === request) state.inflight.delete(key);
    }
  }

  let confirmationPending = null;
  function confirmCurrentBatch(reason) {
    const pending = state.inflight.get("current_batch");
    if (pending) {
      if (pending === confirmationPending) return;
      confirmationPending = pending;
      const retry = () => {
        if (confirmationPending !== pending) return;
        confirmationPending = null;
        confirmCurrentBatch(reason);
      };
      pending.then(retry, retry);
    } else if (!state.releaseMismatch) {
      if (state.date || state.strategy === "long") requestCurrentBatch().catch(() => {});
      else requestRecommendationResync(reason);
    }
  }

  function completeBatchProfiles(profiles) {
    const expected = Array.from(document.querySelectorAll(".profile-tab"), (button) => button.dataset.profile);
    return expected.length > 0 && expected.length === Object.keys(profiles).length
      && expected.every((profile) => Object.hasOwn(profiles, profile));
  }

  function recommendationKey(strategy, selectedDate, view) {
    return `${deliveryProfile(strategy) || "single"}:${strategy}:${selectedDate || view}`;
  }

  function normalizeFreezePayload(raw, strategy, selectedDate, view) {
    const historical = Boolean(selectedDate);
    const coverage = raw.coverage || {};
    const items = Array.isArray(raw.items) ? raw.items.map(normalizeFreezeItem) : [];
    const topScores = Array.isArray(raw.top_scores) ? raw.top_scores.map(normalizeFreezeItem) : [];
    const draft = raw.draft && typeof raw.draft === "object"
      ? {
        ...raw.draft,
        items: Array.isArray(raw.draft.items) ? raw.draft.items.map(normalizeFreezeItem) : [],
        top_scores: Array.isArray(raw.draft.top_scores) ? raw.draft.top_scores.map(normalizeFreezeItem) : [],
      }
      : null;
    return {
      ...raw,
      snapshot_id: raw.publication_id || raw.freeze_version,
      requested_date: historical ? raw.trade_date : null,
      current_trade_date: historical ? null : raw.trade_date,
      historical,
      view: historical ? "history" : (raw.frozen ? "official" : view),
      published_at: raw.observed_at,
      phase: raw.stage || "current",
      stale: raw.status !== "ready",
      selection_diagnostics: raw.selection_diagnostics || (historical ? null : {
        observation_limit: coverage.observation_count || 0,
        executable_limit: coverage.executable_count || 0,
        selected_observation_count: coverage.observation_count || 0,
        selected_executable_count: coverage.executable_count || 0,
      }),
      items,
      top_scores: topScores,
      draft,
    };
  }

  function normalizeFreezeItem(item) {
    const quote = item.quote || {};
    const scores = item.scores || {};
    return {
      rank: item.rank || 0,
      code: item.code,
      name: item.name || "",
      board: item.board || "",
      industry: item.industry || "",
      classified_industry: item.classified_industry || "",
      group: item.group || null,
      selected: item.selected === true,
      tier: item.tier || "avoid",
      selection_rank: item.selection_rank || 0,
      price: quote.price,
      pct_change: quote.pct_change,
      turnover_rate: quote.turnover_rate,
      amount: quote.amount,
      market_cap: quote.market_cap,
      source: quote.source,
      source_time: quote.source_time,
      quote_status: quote.status,
      action: item.action || (item.observation_reason ? "observe" : undefined),
      tomorrow_outcome: item.tomorrow_outcome || null,
      d25_outcome: item.d25_outcome || null,
      actual_return_pct: item.actual_return_pct,
      d25_returns_pct: item.d25_returns_pct,
      performance: item.performance,
      action_reason: item.action_reason || item.observation_reason,
      selection_date: item.selection_anchor && item.selection_anchor.date,
      selection_price: item.selection_anchor && item.selection_anchor.price,
      selection_to_now_pct: item.selection_to_now_pct,
      anchor_price: item.anchor_quote && item.anchor_quote.price,
      anchor_daily_return_pct: item.anchor_quote && item.anchor_quote.pct_change,
      anchor_to_now_pct: item.anchor_to_now_pct,
      anchor_source_time: item.anchor_quote && item.anchor_quote.source_time,
      setup: item.setup || null,
      downside: item.downside || null,
      review_outcome: item.review_outcome || null,
      research_coverage: item.research_coverage || null,
      scores: {
        ledger: scores.ledger,
        candidate_score: scores.candidate,
        local_score: scores.local,
        deepseek_score: scores.deepseek,
        deepseek_risk_penalty: scores.deepseek_risk_penalty,
        final_score: scores.final,
        ...(scores.model_signal_score != null ? {
          model_signal_score: scores.model_signal_score,
          predicted_excess_return_pct: scores.predicted_excess_return_pct,
          estimated_cost_pct: scores.estimated_cost_pct,
          predicted_net_excess_pct: scores.predicted_net_excess_pct,
          model_disagreement_pct: scores.model_disagreement_pct,
        } : {}),
        target_probability: scores.target_probability,
      },
      risks: Array.isArray(item.risk_details) && item.risk_details.length > 0
        ? item.risk_details
        : (item.risk_codes || []).map((risk_code) => ({ risk_code })),
    };
  }
  function displayableCachedPayload(key, strategy, selectedDate, view) {
    const payload = state.payloads.get(key) || null;
    if (!cacheIdentityValid(payload, strategy, selectedDate, view)) return null;
    if (payload.frozen) return payload;
    const publishedAt = new Date(payload.published_at).getTime();
    if (!Number.isFinite(publishedAt) || Date.now() - publishedAt > CACHE_MAX_AGE_MS) return null;
    return payload;
  }

  function cacheIdentityValid(payload, strategy, selectedDate, view) {
    if (!payload || payload.strategy !== strategy) return false;
    const profile = deliveryProfile(strategy);
    if (profile && payload.scoring_profile !== profile) return false;
    if (selectedDate) {
      return payload.historical === true
        && payload.view === "history"
        && payload.requested_date === selectedDate
        && payload.trade_date === selectedDate;
    }
    if (payload.status === "not_ready") return payload.view === view;
    if (payload.historical === true || !payload.current_trade_date) return false;
    const viewMatches = view === "current"
      ? selection.currentViewMatches(strategy, payload.view)
      : payload.view === view;
    return payload.trade_date === payload.current_trade_date && viewMatches;
  }

  function renderModelPanel() {
    window.TraderOutcomeAnalysis?.sync(state, readOptions);
    if (!dom.listModel || state.releaseMismatch) return;
    if (window.TraderModelQuality) {
      window.TraderModelQuality.render(dom, state);
      return;
    }
    dom.listModel.hidden = state.strategy === "long";
    dom.listModelTitle.textContent = "模型说明暂不可读，请刷新页面重试";
    dom.listModel.querySelectorAll("details").forEach((detail) => { detail.hidden = true; });
  }

  function visibleRows(payload) {
    return longGroups.visibleRecommendations(
      payload, selection.visibleRecommendations(payload), state.longScope, state.longGroup,
    );
  }

  function renderPayload(payload) {
    renderModelPanel();
    state.projectionVersion = patches.projectionVersion(payload);
    const items = Array.isArray(payload.items) ? payload.items : [], historical = payload.historical === true;
    const availability = !historical ? payload.head_availability : null;
    stateRenderer.setLongControls(payload.strategy === "long" && !historical);
    stateRenderer.setLongLayout(payload.strategy === "long" && payload.status === "ready" && !historical);
    longGroups.renderBar(dom, state, payload.status === "ready" ? payload : null);
    const recommendations = visibleRows(payload);
    const observationState = selection.observationDisplayState(payload, state.runtimePhase, state.statusPayload);
    statusView.renderSummary(
      dom,
      payload,
      items,
      observationState,
      recommendations,
      selection,
      window.TraderRender,
      state.statusPayload,
    );
    renderSixSeatSummary(payload, recommendations);
    refreshSelectedDetail(payload);
    renderHealth();
    const definition = window.TraderRender.tableDefinition(payload);
    dom.recommendationTable.classList.toggle("is-history", historical);
    dom.recommendationTable.classList.remove("is-anchor-table");
    dom.recommendationTable.classList.toggle("is-long-table", payload.strategy === "long" && !historical);
    dom.tableColumns.innerHTML = definition.columns;
    dom.tableHead.innerHTML = definition.head;
    if (payload.status === "not_ready" && recommendations.length === 0) {
      const readinessStatus = statusView.recommendationReadinessStatus(payload, state.statusPayload);
      const notReady = patches.notReadyMessage(payload, readinessStatus);
      const unavailable = availability && availability.status === "unavailable";
      stateRenderer.renderTableState(unavailable ? "本轮评分暂不可用" : notReady.message, window.TraderRender.tableColumnCount(payload));
      stateRenderer.setNotice(unavailable ? dom.publicationMeta.textContent : notReady.notice);
      return;
    }
    if (recommendations.length === 0) {
      const emptyMessage = availability?.status === "retained"
        ? "本轮评分未完成，上次榜单没有入选股票"
        : payload.strategy === "long"
        ? longGroups.emptyMessage(payload, state.longScope)
        : historical || payload.frozen
          ? patches.frozenEmptyMessage(payload)
          : patches.emptyRecommendationMessage(
            payload,
            0,
            statusView.recommendationReadinessStatus(payload, state.statusPayload),
          );
      stateRenderer.renderTableState(emptyMessage, window.TraderRender.tableColumnCount(payload));
    } else {
      dom.tableBody.innerHTML = window.TraderRender.tableRows(recommendations, payload);
    }
    stateRenderer.setNotice(availability ? dom.publicationMeta.textContent : patches.snapshotNotice(
      payload, statusView.recommendationReadinessStatus(payload, state.statusPayload),
    ).message);
    stampRowIdentities(payload);
  }
  function renderSixSeatSummary(payload, recommendations) {
    if (payload.strategy === "long") {
      dom.sixSeatStatus.textContent = "不适用";
      dom.sixSeatMeta.textContent = "长期观察名单不评分";
      return;
    }
    const counts = { recommend: 0, watch: 0, avoid: 0 };
    for (const item of recommendations) {
      if (Object.hasOwn(counts, item.tier)) counts[item.tier] += 1;
    }
    const presentation = window.TraderRender.scorePresentation(payload);
    const shadow = presentation.shadow;
    dom.sixSeatStatus.textContent = payload.head_availability?.status === "unavailable" ? "本轮不可用"
      : payload.status === "not_ready" && !recommendations.length ? "待评分"
      : recommendations.length ? `${recommendations.length} / 6 只`
      : payload.head_availability?.status === "retained" ? "上次空榜" : "合法空榜";
    const summary = presentation.preview
      ? `测试预览${shadow ? " · Shadow 仅观察" : ""} · 推荐 ${counts.recommend} · 关注 ${counts.watch} · 回避 ${counts.avoid}`
      : shadow
      ? `Shadow 仅观察 · 关注 ${counts.watch} · 回避 ${counts.avoid}`
      : `推荐 ${counts.recommend} · 关注 ${counts.watch} · 回避 ${counts.avoid}`;
    dom.sixSeatMeta.textContent = summary;
  }
  function selectRow(event) {
    if (event.type === "keydown" && event.key !== "Enter" && event.key !== " ") return;
    const row = event.target.closest("tr[data-code]");
    if (!row || !state.payload) return;
    const payload = state.payload;
    const item = selection.detailItem(payload, row.dataset.code);
    if (!item) return;
    if (event.type === "keydown") event.preventDefault();
    errorDrawer.close(false);
    state.selectedCode = item.code;
    dom.drawerCode.textContent = [item.code || "-", item.industry].filter(Boolean).join(" · ");
    dom.drawerTitle.textContent = `${item.name || "股票"} 股票详情`;
    detailDrawer.render(item, payload, deliveryProfile(payload.strategy));
    dom.detailDrawer.classList.add("is-open");
    dom.detailDrawer.inert = false;
    dom.detailDrawer.setAttribute("aria-hidden", "false");
    syncDrawerBackdrop();
    dom.drawerClose.focus();
  }

  function refreshSelectedDetail(payload) {
    if (!state.selectedCode || !dom.detailDrawer.classList.contains("is-open")) return;
    const item = selection.detailItem(payload, state.selectedCode);
    if (!item) {
      closeDrawer();
      return;
    }
    dom.drawerCode.textContent = [item.code, item.industry].filter(Boolean).join(" · ");
    dom.drawerTitle.textContent = `${item.name || "股票"} 股票详情`;
    detailDrawer.render(item, payload, deliveryProfile(payload.strategy));
  }

  function closeDrawer(restoreFocus = false) {
    if (restoreFocus && state.selectedCode) {
      // A refresh can replace the original DOM node while the drawer is open.
      const rows = dom.tableBody.querySelectorAll("tr[data-code]");
      Array.from(rows).find((row) => row.dataset.code === state.selectedCode)?.focus({ preventScroll: true });
    }
    state.selectedCode = "";
    detailDrawer.clear();
    dom.drawerCode.textContent = "-";
    dom.drawerTitle.textContent = "股票详情";
    dom.detailDrawer.classList.remove("is-open");
    dom.detailDrawer.inert = true;
    dom.detailDrawer.setAttribute("aria-hidden", "true");
    syncDrawerBackdrop();
  }

  function syncDrawerBackdrop() {
    const open = dom.detailDrawer.classList.contains("is-open") || errorDrawer && errorDrawer.isOpen();
    dom.drawerBackdrop.hidden = !open;
  }

  function loadStatus() {
    if (statusRead?.profile === state.profile) return statusRead.promise;
    statusRead?.controller.abort();
    const controller = new AbortController();
    const promise = requestStatus(state.profile, controller).finally(() => {
      if (statusRead?.controller === controller) statusRead = null;
    });
    statusRead = { profile: state.profile, controller, promise };
    return promise;
  }

  async function requestStatus(requestedProfile, controller) {
    const snapshot = state.payload;
    try {
      const response = await fetch(`/api/status${profileQuery() ? `?${profileQuery()}` : ""}`, readOptions(controller));
      const payload = await response.json();
      if (controller.signal.aborted || requestedProfile !== state.profile) return null;
      if (!response.ok) throw new Error("运行状态接口暂不可用");
      const compatibility = releaseContract.statusPayloadCompatibility(payload);
      if (!compatibility.compatible) throw releaseContract.mismatchError(compatibility.reason);
      statusReadFailure = null;
      if (compatibility.reason === "runtime_status_unavailable") {
        state.statusPayload = payload;
        renderModelPanel();
        dom.runtimeStatus.textContent = "状态暂不可读";
        renderHealth();
        return null;
      }
      const recoveredFromReleaseMismatch = state.releaseMismatch;
      state.releaseMismatch = false;
      state.statusPayload = payload;
      renderModelPanel();
      const running = Boolean(payload.runtime_started);
      const previousPhase = state.runtimePhase;
      state.runtimePhase = typeof payload.phase === "string" ? payload.phase : "";
      dom.runtimeStatus.textContent = payload.run_mode === "preview" ? "测试预览"
        : running ? "运行中" : payload.status === "not_ready" ? "未就绪" : "已停止";
      dom.marketPhase.textContent = formatters.phaseLabel(payload.phase || "closed");
      renderHealth();
      statusView.renderBudgetSummary(dom, payload.deepseek_budget, state.payload, payload.deepseek);
      // Only the selected date's own read can clear its refresh failure.
      if (!state.date && state.payload && (previousPhase !== state.runtimePhase || state.payload.status === "not_ready")) {
        renderPayload(state.payload);
      } else if (!state.date && state.payload) {
        statusView.renderSummary(
          dom, state.payload, selection.visibleRecommendations(state.payload),
          selection.observationDisplayState(state.payload, state.runtimePhase, state.statusPayload),
          visibleRows(state.payload), selection, window.TraderRender, state.statusPayload,
        );
      }
      if (recoveredFromReleaseMismatch) {
        connectStream();
        if (!state.date) loadRecommendations("release_recovered");
      } else if (snapshot === state.payload) {
        reconcileRecommendationIdentity(payload);
      }
      return payload;
    } catch (error) {
      if (controller.signal.aborted || requestedProfile !== state.profile) return null;
      if (releaseContract.isMismatchError(error)) {
        renderReleaseMismatch(error.reason);
        return null;
      }
      state.statusPayload = null;
      renderModelPanel();
      dom.runtimeStatus.textContent = "状态不可用";
      statusReadFailure = {
        health: { level: "error", issue_count: 1 },
        recent_errors: [{
          code: "runtime_status_unavailable",
          severity: "error",
          strategy: null,
          stage: "runtime",
          count: 1,
          recovery_status: "active",
        }],
      };
      renderHealth();
      return null;
    }
  }

  function renderReleaseMismatch(reason) {
    dom.sixSeatStatus.textContent = "数据结构不一致";
    dom.sixSeatMeta.textContent = "请刷新页面";
    state.releaseMismatch = true;
    state.statusPayload = null;
    renderModelPanel();
    if (dom.listModel) dom.listModel.hidden = true;
    state.runtimePhase = "";
    window.TraderRender.rememberDiagnostic(
      diagnostics.runtimeDiagnostics,
      `release_contract_mismatch:${reason || "unknown"}`,
    );
    dom.runtimeStatus.textContent = "待检查";
    dom.runtimeDot.dataset.state = "error";
    dom.streamStatus.textContent = "已阻止";
    if (state.stream) state.stream.close();
    state.stream = null;
    stateRenderer.renderTableState("服务数据结构不一致，请刷新页面");
    stateRenderer.setNotice("请刷新页面。若提示仍出现，请检查后台服务", "error");
  }
  function renderHealth() {
    // Snapshot updates cannot confirm that the status endpoint has recovered.
    const statusPayload = state.statusPayload || statusReadFailure || {};
    const snapshotReasons = state.payload && Array.isArray(state.payload.degraded_reasons)
      ? state.payload.degraded_reasons
      : [];
    const health = statusView.renderHealth(
      dom,
      statusPayload,
      snapshotReasons,
      state.strategy,
      (code) => window.TraderRender.rememberDiagnostic(diagnostics.runtimeDiagnostics, code),
    );
    const historyRead = state.date && {
      pending: "history_pending", unavailable: "history_unavailable", missing: "formal_freeze_unavailable",
    }[state.selectedDateAvailability];
    errorDrawer.setIssues(health.visibleIssues, health.snapshotContext, {
      snapshot: state.payload,
      readReasons: historyRead ? [historyRead] : state.payload?.read_reasons || [],
      market: state.date || state.payload?.historical ? null : statusPayload.market_data,
    });
    if (state.statusPayload || statusReadFailure) {
      dom.runtimeDot.dataset.state = health.level === "error" ? "error"
        : health.level === "normal" && statusPayload.runtime_started ? "ok" : "warn";
    }
  }

  function reconcileRecommendationIdentity(statusPayload) {
    const current = statusPayload.strategies?.[state.strategy];
    if (state.date || state.releaseMismatch || !current) return;
    if (state.strategy !== "long" && state.inflight.has("current_batch")) return;
    const visible = state.payload;
    if (!visible || current.status !== visible.status || current.trade_date !== visible.trade_date
      || ((current.projection_version || visible.head_availability)
        && current.projection_version !== visible.projection_version)) {
      return loadRecommendations("status_identity");
    }
    if (visible.status === "not_ready" && ["open", "warming"].includes(
      selection.observationDisplayState(visible, state.runtimePhase, statusPayload),
    )) return loadRecommendations("status_not_ready");
  }

  function connectStream() { streamController.connect(); }

  function applyRecommendationBatch(batch) {
    if (!batch || !Number.isInteger(batch.round_sequence)
      || batch.round_sequence < 1 || !batch.profiles || typeof batch.profiles !== "object"
      || !completeBatchProfiles(batch.profiles) || !batch.published_strategies
      || !completeBatchProfiles(batch.published_strategies)) {
      requestRecommendationResync("batch_schema_mismatch");
      return false;
    }
    if (batch.round_head_gaps && Object.keys(batch.round_head_gaps).length > 0) {
      // The complete read carries original identity and availability for retained heads.
      confirmCurrentBatch("round_head_gap");
      return false;
    }
    const replacements = new Map();
    const etags = new Map(state.etags);
    let tradeDate = null;
    let confirmNotReady = false;
    for (const [profile, pair] of Object.entries(batch.profiles)) {
      const strategies = batch.published_strategies[profile];
      if (!pair || typeof pair !== "object" || !Array.isArray(strategies)
          || new Set(strategies).size !== strategies.length || Object.keys(pair).length !== strategies.length) {
        requestRecommendationResync("batch_schema_mismatch");
        return false;
      }
      for (const strategy of strategies) {
        const patch = pair && pair[strategy];
        const key = `${profile}:${strategy}:current`;
        if (!["tomorrow", "d25"].includes(strategy) || !patch || patch.scoring_profile !== profile || patch.replace !== true) {
          requestRecommendationResync("batch_identity_mismatch");
          return false;
        }
        if (tradeDate !== null && patch.trade_date !== tradeDate) {
          requestRecommendationResync("batch_identity_mismatch");
          return false;
        }
        tradeDate = patch.trade_date;
        const cached = state.payloads.get(key);
        const current = cached && cached.trade_date === tradeDate ? cached : null;
        const verdict = patches.recommendationPatchFreeze(
          patch, current, patches.projectionVersion(current), strategy, "current",
        );
        if (!patches.topKValid(patch.upserts, strategy)) {
          requestRecommendationResync("topk_mismatch");
          return false;
        }
        const decision = verdict === "apply" && cached && !current ? patches.currentHeadDecision(cached, patch, false) : verdict;
        if (["ignore_late_draft", "ignore_stale_publication"].includes(decision)) continue;
        if (decision === "confirm_current_batch") {
          confirmNotReady = true;
          continue;
        }
        if (decision !== "apply") {
          requestRecommendationResync(decision);
          return false;
        }
        replacements.set(key, {
          ...patches.replacementPayload(current || {}, patch, patch.upserts),
          round_sequence: batch.round_sequence,
        });
        etags.delete(key);
      }
    }
    // Validate the whole event before replacing any strategy cache or painting.
    if (!replacements.size) {
      if (confirmNotReady) confirmCurrentBatch("unsequenced_current");
      return false;
    }
    state.payloads = new Map([...state.payloads, ...replacements]);
    state.etags = etags;
    diagnostics.recommendationPatchesApplied += replacements.size;
    if (confirmNotReady) confirmCurrentBatch("unsequenced_current");
    const visible = !state.date && replacements.get(recommendationKey(state.strategy, "", state.view));
    if (!visible) return false;
    state.payload = visible;
    state.projectionVersion = patches.projectionVersion(visible);
    dom.refreshButton.classList.remove("is-busy");
    renderPayload(visible);
    return true;
  }

  function applyRecommendationPatch(patch) {
    const currentVersion = state.projectionVersion || patches.projectionVersion(state.payload);
    const freeze = patches.recommendationPatchFreeze(patch, state.payload, currentVersion, state.strategy, state.view);
    if (["ignore_late_draft", "ignore_stale_publication"].includes(freeze)) return false;
    if (freeze === "confirm_current_batch") {
      confirmCurrentBatch("unsequenced_current");
      return false;
    }
    if (freeze !== "apply") {
      requestRecommendationResync(freeze);
      return false;
    }
    const current = state.payload || {};
    const removed = new Set([...patch.removed_codes, ...patch.removals]);
    const merged = patch.replace === true
      ? patch.upserts
      : patches.mergePatchItems(current.items, patch.upserts, removed);
    if (!patches.topKValid(merged, patch.strategy)) {
      requestRecommendationResync("topk_mismatch");
      return false;
    }
    state.payload = patches.replacementPayload(current, patch, merged);
    state.projectionVersion = patches.projectionVersion(state.payload);
    const key = recommendationKey(state.strategy, state.date, state.view);
    state.payloads.set(key, state.payload);
    if (typeof patch.etag === "string" && patch.etag && patch.view === state.view) {
      state.etags.set(key, formatters.quotedEtag(patch.etag));
    }
    diagnostics.recommendationPatchesApplied += 1;
    renderPayload(state.payload);
    return true;
  }

  function applyOverlayPatch(patch) {
    if (state.date) return false;
    const freeze = patches.overlayPatchFreeze(patch, state.payload, state.projectionVersion, state.strategy);
    if (freeze !== "apply") {
      requestRecommendationResync(freeze);
      return false;
    }
    const previous = state.payload;
    const quotes = new Map((patch.quotes || []).map((quote) => [quote.code, quote]));
    const updateQuotedItem = (item) => {
      const quote = quotes.get(item.code);
      if (!quote) return item;
      const anchor = Number(item.anchor_price);
      const current = Number(quote.price);
      const anchorToNow = Number.isFinite(anchor) && anchor > 0 && Number.isFinite(current)
        ? ((current / anchor) - 1) * 100 : null;
      return {
        ...item,
        ...quote,
        quote_status: quote.quote_status || quote.status || item.quote_status,
        anchor_to_now_pct: anchorToNow,
      };
    };
    const nextPayload = {
      ...state.payload,
      projection_version: patch.projection_version,
      items: (state.payload.items || []).map(updateQuotedItem),
      top_scores: (state.payload.top_scores || []).map(updateQuotedItem),
    };
    if (!patchOverlayRows(previous, nextPayload, new Set(quotes.keys()))) {
      requestRecommendationResync("overlay_dom_mismatch");
      return false;
    }
    state.payload = nextPayload;
    state.projectionVersion = patch.projection_version;
    state.payloads.set(recommendationKey(state.strategy, state.date, state.view), state.payload);
    diagnostics.overlayPatchesApplied += 1;
    refreshOverlaySummary(state.payload);
    return true;
  }

  function patchOverlayRows(previous, payload, changedCodes) {
    const before = Array.isArray(previous && previous.items) ? previous.items : [];
    const after = Array.isArray(payload && payload.items) ? payload.items : [];
    if (before.length !== after.length) return false;
    const beforeByCode = new Map(before.map((item) => [item.code, item]));
    const recommendationRows = new Map(
      Array.from(dom.tableBody.querySelectorAll("tr[data-code]")).map((row) => [row.dataset.code, row]),
    );
    for (const item of after) {
      const prior = beforeByCode.get(item.code);
      if (!prior || prior.action !== item.action || prior.selected !== item.selected || prior.rank !== item.rank) return false;
      if (!changedCodes.has(item.code)) continue;
      const currentRow = recommendationRows.get(item.code);
      if (!currentRow) continue;
      const holder = document.createElement("tbody");
      holder.innerHTML = window.TraderRender.tableRows([item], payload);
      if (!holder.firstElementChild) return false;
      holder.firstElementChild.dataset.rowIdentity = rowIdentity(payload, item.code);
      currentRow.replaceWith(holder.firstElementChild);
    }
    return true;
  }

  function refreshOverlaySummary(payload) {
    renderModelPanel();
    const items = Array.isArray(payload.items) ? payload.items : [];
    const recommendations = visibleRows(payload);
    const observationState = selection.observationDisplayState(payload, state.runtimePhase, state.statusPayload);
    statusView.renderSummary(
      dom,
      payload,
      items,
      observationState,
      recommendations,
      selection,
      window.TraderRender,
      state.statusPayload,
    );
  }

  function requestRecommendationResync(reason) {
    if (!state.date && state.strategy !== "long" && state.inflight.has("current_batch")) {
      confirmCurrentBatch(reason);
      return;
    }
    diagnostics.resyncRequests += 1;
    diagnostics.resyncReasons[reason] = (diagnostics.resyncReasons[reason] || 0) + 1;
    loadRecommendations(`resync_${reason}`);
  }

  function recordBrowserError(kind, detail) {
    diagnostics.browserErrors.push(`${kind}:${String(detail || "unknown").slice(0, 300)}`);
    if (diagnostics.browserErrors.length > 20) diagnostics.browserErrors.shift();
  }

  function fallbackDashboardPatches() {
    return Object.freeze({
      currentHeadDecision: () => "apply",
      emptyRecommendationMessage: () => "当前没有达到正式推荐条件的股票",
      frozenEmptyMessage: () => "已正式冻结，没有股票入选",
      mergePatchItems: (items) => items || [],
      notReadyMessage: (payload) => payload && payload.strategy === "long"
        ? { message: "长期策略当前尚无可用数据", notice: "长期策略只展示当前研究快照", level: "idle" }
        : { message: "当前暂无可用荐股数据", notice: "等待策略数据更新", level: "idle" },
      overlayPatchFreeze: () => "dependency_missing",
      eventMatchesCurrent: () => false,
      patchVersionValid: () => false,
      projectionVersion: (payload) => payload && typeof payload.projection_version === "string"
        ? payload.projection_version : "",
      recommendationPatchFreeze: () => "dependency_missing",
      replacementPayload: (payload) => payload || {},
      snapshotNotice: (payload) => ({ message: payload && payload.status === "not_ready" ? "等待策略数据更新" : "快照状态不可用", level: "idle" }),
      topKValid: () => false,
    });
  }

  function failClosedReleaseContract() {
    const mismatch = () => ({ compatible: false, reason: "release_contract_dependency_missing" });
    return Object.freeze({
      freezePayloadCompatibility: mismatch,
      statusPayloadCompatibility: mismatch,
      mismatchError: (reason) => {
        const error = new Error("页面无法验证后台数据结构");
        error.code = "release_contract_mismatch";
        error.reason = reason;
        return error;
      },
      isMismatchError: (error) => Boolean(error && error.code === "release_contract_mismatch"),
    });
  }

  function fallbackDashboardStream() {
    return Object.freeze({
      create: () => Object.freeze({
        connect: () => { dom.streamStatus.textContent = "已阻止"; },
      }),
    });
  }

  function rowIdentity(payload, code) {
    return [payload.strategy, payload.trade_date, payload.view, code].map((value) => String(value || "")).join(":");
  }

  function stampRowIdentities(payload) {
    if (!payload || !Array.isArray(payload.items)) return;
    dom.tableBody.querySelectorAll("tr[data-code]").forEach((row) => {
      row.dataset.rowIdentity = rowIdentity(payload, row.dataset.code);
    });
  }

})();
