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
  const els = {};
  const historyViewer = window.crypto?.randomUUID?.() || `history-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  let historyWatchPending = false;
  let historyWatchSequence = 0;

  function updateHistoryWatch() {
    const months = new Map();
    if (state.strategy !== "long" && document.visibilityState !== "hidden") {
      if (els.dateCalendar && !els.dateCalendar.hidden) {
        months.set(`${state.calendarYear}-${state.calendarMonth}`, { year: state.calendarYear, month: state.calendarMonth });
      }
      const selected = monthFromDate(state.date);
      if (selected) months.set(`${selected.year}-${selected.month}`, selected);
    }
    const sequence = ++historyWatchSequence;
    if (historyWatchPending) return;
    historyWatchPending = true;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    const url = `/api/freezes/history/watches/${encodeURIComponent(historyViewer)}`;
    fetch(url, months.size ? {
      method: "PUT", signal: controller.signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ months: [...months.values()] }),
    } : { method: "DELETE", signal: controller.signal, keepalive: true }).then((response) => {
      if (!response.ok && months.size) throw new Error("历史行情登记失败");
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
    state, els, patches, formatters, diagnostics, patchToPaintSamples,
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
    for (const id of [
      "marketPhase", "runtimeDot", "runtimeStatus", "quoteSource", "quoteTime", "quoteAge", "quoteFreshness", "streamStatus",
      "summaryBand", "budgetPanel", "budgetStatus", "budgetMeta", "publicationStatus", "publicationMeta",
      "refreshButton", "dateControl", "dateTodayButton", "datePicker", "datePickerButton", "datePickerLabel", "dateCalendar", "dateCalendarTitle",
      "dateCalendarPrevious", "dateCalendarNext", "dateCalendarGrid", "dateCalendarStatus", "dateCalendarClose",
      "strategyDescription", "inputQualityPanel", "inputQualityStatus", "inputQualityMeta", "inputQualityBlockers", "inputQualityDegradations", "inputQualityStages", "funnelStatus", "funnelStages", "funnelMeta",
      "inputQualityStrategy", "inputQualityScoreTime", "healthBadge", "errorDetailsButton",
      "recommendationTable", "tableColumns", "tableHead", "tableBody", "outcomeSummary", "sixSeatStatus", "sixSeatMeta",
      "modelDialog", "modelOverviewButton", "modelHistoryDate", "modelRows", "listModel", "listModelTitle",
      "listModelVerdict", "listModelTimes", "modelEvidence", "modelFacts",
      "longScopeTabs", "longIndustryTabs", "longStockHeader", "longStockContext",
      "detailDrawer", "drawerBackdrop", "drawerCode", "drawerTitle", "drawerContent", "drawerClose",
      "observationDrawer", "observationErrorContent", "observationDrawerClose", "observationDrawerTitle", "observationErrorCount", "observationStageList",
    ]) els[id] = document.getElementById(id);
    Object.assign(els, { resultLayout: document.getElementById("recommendation-layout"), longSidebar: document.getElementById("long-sidebar"), longTitle: document.getElementById("long-panel-title"), longMeta: document.getElementById("long-panel-meta") });
    stateRenderer = statusView.createDashboardStateRenderer(els, state, selection, window.TraderRender, renderModelPanel);
    errorDrawer = window.TraderErrorDrawer.createErrorDrawer(els, closeDrawer, syncDrawerBackdrop);
    detailDrawer = window.TraderDetailDrawer.create(els.drawerContent);
    document.querySelectorAll(".strategy-tab").forEach((button) => {
      button.addEventListener("click", () => selectStrategy(button.dataset.strategy));
    });
    document.querySelectorAll(".profile-tab").forEach((button) => {
      button.addEventListener("click", () => selectProfile(button.dataset.profile));
    });
    els.longScopeTabs.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-scope]");
      if (!button || state.longScope === button.dataset.scope) return;
      state.longScope = button.dataset.scope;
      state.longGroup = "";
      if (state.payload) renderPayload(state.payload);
    });
    els.longIndustryTabs.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-group]");
      if (!button || state.longGroup === button.dataset.group) return;
      state.longGroup = button.dataset.group;
      if (state.payload) renderPayload(state.payload);
    });
    els.datePickerButton.addEventListener("click", toggleDateCalendar);
    els.dateCalendarPrevious.addEventListener("click", () => changeCalendarMonth(-1));
    els.dateCalendarNext.addEventListener("click", () => changeCalendarMonth(1));
    els.dateCalendarGrid.addEventListener("click", selectCalendarDate);
    els.dateTodayButton.addEventListener("click", selectCurrentDate);
    els.dateCalendarClose.addEventListener("click", () => closeDateCalendar(true));
    document.addEventListener("click", (event) => {
      if (!els.datePicker.contains(event.target)) closeDateCalendar(false);
    });
    els.refreshButton.addEventListener("click", () => loadRecommendations("manual"));
    els.modelOverviewButton.addEventListener("click", () => els.modelDialog.showModal());
    [els.tableBody].forEach((body) => {
      body.addEventListener("click", selectRow);
      body.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") selectRow(event);
      });
    });
    els.observationStageList.addEventListener("click", toggleObservationStage);
    els.drawerClose.addEventListener("click", closeDrawer);
    els.drawerBackdrop.addEventListener("click", () => {
      closeDrawer();
      errorDrawer.close(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || els.modelDialog.open) return;
      closeDateCalendar(true);
      closeDrawer();
      errorDrawer.close(true);
    });

    initializeStrategy();
    document.addEventListener("visibilitychange", updateHistoryWatch);
    window.addEventListener("pagehide", () => {
      fetch(`/api/freezes/history/watches/${encodeURIComponent(historyViewer)}`, { method: "DELETE", keepalive: true }).catch(() => {});
    });
    window.setInterval(updateHistoryWatch, 30000);
    prefetchStrategies();
    connectStream();
    window.setInterval(loadStatus, 15000);
    window.setInterval(updateQuoteAge, 1000);
    window.setInterval(() => {
      if (state.date && document.visibilityState !== "hidden") loadRecommendations("history_overlay");
    }, HISTORY_REFRESH_MS);
  }

  function toggleObservationStage(event) {
    const button = event.target.closest("button[data-stage-toggle]");
    if (!button || !els.observationStageList.contains(button)) return;
    const selection = window.getSelection?.();
    if (selection && !selection.isCollapsed
      && button.contains(selection.anchorNode) && button.contains(selection.focusNode)) return;
    const stage = button.closest(".observation-stage");
    const expanded = stage.classList.toggle("is-expanded");
    button.setAttribute("aria-expanded", String(expanded));
  }
  async function initializeStrategy() {
    const selectionId = state.selectionSequence;
    await loadStatus();
    if (selectionId !== state.selectionSequence) return;
    await selectStrategy("tomorrow");
  }

  async function selectProfile(profile) {
    const available = Array.from(document.querySelectorAll(".profile-tab"), (button) => button.dataset.profile);
    if (!available.includes(profile) || profile === state.profile) return;
    const strategy = state.strategy;
    closeDrawer();
    state.profile = profile;
    state.statusPayload = null;
    document.querySelectorAll(".profile-tab").forEach((button) => {
      const isSelected = button.dataset.profile === profile;
      button.classList.toggle("is-active", isSelected);
      button.setAttribute("aria-selected", isSelected ? "true" : "false");
    });
    state.payload = null;
    state.inflight.clear();
    state.lastEventId = 0;
    state.projectionVersion = "";
    state.selectionSequence += 1;
    state.requestSequence += 1;
    const selectionId = state.selectionSequence;
    stateRenderer.renderLoadingState();
    streamController.connect();
    await loadStatus();
    if (state.profile === profile && state.selectionSequence === selectionId) await selectStrategy(strategy);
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
    updateHistoryWatch();
    state.payload = null;
    state.projectionVersion = "";
    if (nextStrategy !== "long") {
      state.longScope = "chokepoint";
      state.longGroup = "";
    }
    closeDrawer();
    errorDrawer.close(false);
    statusView.setObservationTriggerAvailability(els, nextStrategy);
    els.datePickerButton.disabled = true;
    els.dateControl.hidden = nextStrategy === "long";
    els.strategyDescription.textContent = selection.descriptions[nextStrategy];
    stateRenderer.setLongControls(nextStrategy === "long");
    document.querySelectorAll(".strategy-tab").forEach((button) => {
      const isSelected = button.dataset.strategy === state.strategy;
      button.classList.toggle("is-active", isSelected);
      button.setAttribute("aria-selected", isSelected ? "true" : "false");
    });
    stateRenderer.renderLoadingState();
    const provisionalDate = selection.resolveStrategyDate(previousStrategy, nextStrategy, selectedDate, null);
    state.date = provisionalDate.date;
    state.selectedDateAvailability = provisionalDate.availability;
    const selectedMonth = monthFromDate(provisionalDate.date || selection.shanghaiDate());
    state.calendarYear = selectedMonth.year;
    state.calendarMonth = selectedMonth.month;
    updateDatePickerButton();
    state.calendarDatesAvailability = "loading";
    renderCalendar();
    if ((previousStrategy === "long") !== (nextStrategy === "long")) streamController.connect();
    const dates = await loadDates(nextStrategy, selectionId, state.calendarYear, state.calendarMonth);
    if (selectionId !== state.selectionSequence) return;
    state.calendarDates = dates || [];
    state.calendarDatesAvailability = dates === null ? "unknown" : "available";
    const resolved = selection.resolveStrategyDate(previousStrategy, nextStrategy, selectedDate, dates);
    state.date = resolved.date;
    state.selectedDateAvailability = resolved.availability;
    renderCalendar();
    updateDatePickerButton();
    els.datePickerButton.disabled = state.strategy === "long";
    if (resolved.availability === "missing") {
      stateRenderer.renderMissingHistoricalDate(nextStrategy, resolved.date);
      return;
    }
    const key = recommendationKey(state.strategy, state.date, state.view);
    state.payload = displayableCachedPayload(key, state.strategy, state.date, state.view);
    if (state.payload) renderPayload(state.payload);
    await loadRecommendations("strategy");
  }

  async function loadDates(strategy, selectionId, year, month) {
    if (strategy === "long") return [];
    const requestId = ++state.calendarRequestSequence;
    try {
      const query = freezeProfileQuery(strategy);
      const params = new URLSearchParams({ year: String(year), month: String(month).padStart(2, "0") });
      if (query) {
        const profile = new URLSearchParams(query).get("profile");
        if (profile) params.set("profile", profile);
      }
      const response = await fetch(`/api/freezes/${encodeURIComponent(strategy)}/dates?${params.toString()}`, { cache: "no-store" });
      const payload = await response.json();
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
      if (selectionId === state.selectionSequence && strategy === state.strategy) {
        stateRenderer.setNotice("历史日期暂不可用，正在直接读取所选日期", "warn");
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
    if (!els.dateCalendar.hidden) {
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
    els.dateCalendar.hidden = false;
    updateHistoryWatch();
    els.datePickerButton.setAttribute("aria-expanded", "true");
    if (state.calendarDatesAvailability === "unknown") refreshCalendarDates();
  }

  function closeDateCalendar(restoreFocus) {
    if (!els.dateCalendar || els.dateCalendar.hidden) return;
    els.dateCalendar.hidden = true;
    updateHistoryWatch();
    els.datePickerButton.setAttribute("aria-expanded", "false");
    if (restoreFocus) els.datePickerButton.focus();
  }

  async function refreshCalendarDates() {
    const selectionId = state.selectionSequence;
    state.calendarDatesAvailability = "loading";
    renderCalendar();
    const request = loadDates(state.strategy, selectionId, state.calendarYear, state.calendarMonth);
    const requestId = state.calendarRequestSequence;
    const dates = await request;
    if (selectionId !== state.selectionSequence || requestId !== state.calendarRequestSequence) return;
    state.calendarDates = dates || [];
    state.calendarDatesAvailability = dates === null ? "unknown" : "available";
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
    state.calendarDatesAvailability = "loading";
    renderCalendar();
    const selectionId = state.selectionSequence;
    const request = loadDates(state.strategy, selectionId, year, month);
    const requestId = state.calendarRequestSequence;
    const dates = await request;
    if (selectionId !== state.selectionSequence || requestId !== state.calendarRequestSequence
      || year !== state.calendarYear || month !== state.calendarMonth) return;
    state.calendarDates = dates || [];
    state.calendarDatesAvailability = dates === null ? "unknown" : "available";
    renderCalendar();
  }

  function renderCalendar() {
    if (!els.dateCalendarGrid) return;
    const year = state.calendarYear;
    const month = state.calendarMonth;
    els.dateCalendarTitle.textContent = `${year}年${String(month).padStart(2, "0")}月`;
    els.dateCalendarPrevious.disabled = year === 1 && month === 1;
    els.dateCalendarNext.disabled = year === 9999 && month === 12;
    els.dateCalendarGrid.replaceChildren();
    const dates = state.calendarDatesAvailability === "available" ? state.calendarDates : [];
    const today = selection.shanghaiDate();
    for (const cell of selection.calendarCells(year, month, dates, state.date)) {
      if (!cell.date) {
        const empty = document.createElement("span");
        empty.setAttribute("aria-hidden", "true");
        els.dateCalendarGrid.append(empty);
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
      button.disabled = !cell.hasFreeze || state.calendarDatesAvailability !== "available";
      button.setAttribute("aria-label", cell.hasFreeze ? `${cell.date}，有冻结记录` : `${cell.date}，无冻结记录`);
      button.setAttribute("aria-pressed", String(cell.selected));
      els.dateCalendarGrid.append(button);
    }
    if (state.strategy === "long") {
      els.dateCalendarStatus.textContent = "长期策略没有冻结历史";
    } else if (state.calendarDatesAvailability === "loading") {
      els.dateCalendarStatus.textContent = "正在读取本月冻结日期…";
    } else if (state.calendarDatesAvailability === "unknown") {
      els.dateCalendarStatus.textContent = "日期暂不可用；关闭后重新打开可重试";
    } else if (!state.calendarDates.length) {
      els.dateCalendarStatus.textContent = "本月没有冻结记录";
    } else {
      els.dateCalendarStatus.textContent = "红色日期有冻结记录，点击日期查看当天记录";
    }
  }

  function updateDatePickerButton() {
    renderModelPanel();
    if (!els.datePickerLabel) return;
    els.datePickerLabel.textContent = state.date;
    els.datePickerLabel.hidden = !state.date;
    els.dateTodayButton.setAttribute("aria-pressed", String(!state.date));
    els.datePickerButton.setAttribute("aria-label", state.date ? `查看历史推荐，已选${state.date}` : "查看历史推荐");
  }

  function selectCalendarDate(event) {
    const button = event.target.closest("button[data-trade-date]");
    if (!button || button.disabled || !els.dateCalendarGrid.contains(button)) return;
    state.date = button.dataset.tradeDate;
    state.selectedDateAvailability = "available";
    updateDatePickerButton();
    closeDateCalendar(true);
    loadRecommendations("date");
  }

  function selectCurrentDate() {
    closeDateCalendar(false);
    els.dateTodayButton.focus();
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
    els.datePickerButton.disabled = state.strategy === "long";
    updateDatePickerButton();
    if (els.dateControl) updateHistoryWatch();
    loadRecommendations("date");
  }

  async function loadRecommendations(reason) {
    renderModelPanel();
    const requestId = ++state.requestSequence;
    const strategy = state.strategy;
    const selectedDate = state.date;
    const view = state.view;
    if (
      selectedDate
      && state.selectedDateAvailability === "missing"
      && reason !== "manual"
    ) {
      stateRenderer.renderMissingHistoricalDate(strategy, selectedDate);
      return;
    }
    const key = recommendationKey(strategy, selectedDate, view);
    const cached = displayableCachedPayload(key, strategy, selectedDate, view);
    els.refreshButton.classList.add("is-busy");
    if (cached) {
      if (state.payload !== cached) {
        state.payload = cached;
        renderPayload(cached);
      }
    } else if (!state.payload || reason === "strategy" || reason === "date") {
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
      if (requestId !== state.requestSequence) return;
      if (selectedDate) {
        state.selectedDateAvailability = "available";
      }
      if (state.payload !== payload) {
        const previous = state.payload;
        state.payload = payload;
        state.projectionVersion = patches.projectionVersion(payload);
        if (["overlay", "history_overlay"].includes(reason) && patchLiveRows(previous, payload)) {
          renderModelPanel();
          renderOutcomeSummary(payload);
          statusView.renderSummary(
            els,
            payload,
            payload.items || [],
            selection.observationDisplayState(payload, state.runtimePhase, state.statusPayload),
            payload.items && payload.items[0],
            selection,
            window.TraderRender,
            state.statusPayload,
          );
          updateQuoteAge();
        } else {
          renderPayload(payload);
        }
      }
    } catch (error) {
      if (requestId !== state.requestSequence) return;
      if (releaseContract.isMismatchError(error)) {
        renderReleaseMismatch(error.reason);
        return;
      }
      if (selectedDate && selection.isSnapshotNotFound(error)) {
        state.selectedDateAvailability = "missing";
        stateRenderer.renderMissingHistoricalDate(strategy, selectedDate);
        return;
      }
      const latest = displayableCachedPayload(key, strategy, selectedDate, view) || cached;
      if (latest) {
        state.payload = latest;
        stateRenderer.setNotice("后台刷新失败，显示最近已加载快照", "warn");
      } else if (strategy === "long" && !selectedDate) {
        const fallback = longGroups.staticFallbackPayload("long_api_unavailable");
        state.payload = fallback;
        renderPayload(fallback);
        stateRenderer.setNotice("实时行情暂不可用，固定长期名单仍可查看", "warn");
      } else {
        stateRenderer.renderTableState("推荐快照读取失败");
        stateRenderer.setNotice(error instanceof Error ? error.message : "推荐快照读取失败", "error");
      }
    } finally {
      if (requestId === state.requestSequence) els.refreshButton.classList.remove("is-busy");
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
        ? `/api/freezes/${encodeURIComponent(strategy)}/history?date=${encodeURIComponent(selectedDate)}${query ? `&${query}` : ""}`
        : `/api/freezes/${encodeURIComponent(strategy)}/current${query ? `?${query}` : ""}`;
      const headers = {};
      if (!selectedDate && state.etags.has(key)) headers["If-None-Match"] = state.etags.get(key);
      diagnostics.recommendationRequests += 1;
      const response = await fetch(endpoint, {
        headers,
        cache: "no-store",
      });
      if (response.status === 304) {
        diagnostics.recommendationNotModified += 1;
        const cached = state.payloads.get(key);
        if (cached) return cached;
        throw new Error("推荐快照缓存不可用");
      }
      const rawPayload = await response.json();
      if (!response.ok) {
        const error = new Error(rawPayload.error && rawPayload.error.message ? rawPayload.error.message : "接口请求失败");
        error.code = rawPayload.error && rawPayload.error.code ? rawPayload.error.code : "";
        error.httpStatus = response.status;
        throw error;
      }
      const compatibility = releaseContract.freezePayloadCompatibility(rawPayload);
      if (!compatibility.compatible) throw releaseContract.mismatchError(compatibility.reason);
      diagnostics.recommendationFullResponses += 1;
      const payload = normalizeFreezePayload(rawPayload, strategy, selectedDate, view);
      diagnostics.fullResponseBytes += formatters.utf8Bytes(JSON.stringify(payload));
      if (payload.strategy !== strategy) throw new Error("推荐快照策略不匹配");
      if (!cacheIdentityValid(payload, strategy, selectedDate, view)) throw new Error("推荐快照身份不匹配");
      const latest = state.payloads.get(key);
      if (!selectedDate && latest && latest !== cachedAtRequest) return latest;
      const etag = response.headers.get("ETag");
      if (etag) state.etags.set(key, etag);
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
      const response = await fetch("/api/freezes/current", { cache: "no-store" });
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
          const decision = patches.currentHeadDecision(current, next, true);
          if (decision === "identity_mismatch") throw new Error("整批推荐发布身份冲突");
          if (decision !== "apply") continue;
          if (current && current !== before.get(cacheKey)) {
            if (next.status === "not_ready" && current.status === "ready") confirmNotReady = true;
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
      snapshot_id: raw.freeze_version,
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
      action: item.action,
      tomorrow_outcome: item.tomorrow_outcome || null,
      d25_outcome: item.d25_outcome || null,
      actual_return_pct: item.actual_return_pct,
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
        model_signal_score: scores.model_signal_score,
        predicted_excess_return_pct: scores.predicted_excess_return_pct,
        estimated_cost_pct: scores.estimated_cost_pct,
        predicted_net_excess_pct: scores.predicted_net_excess_pct,
        model_disagreement_pct: scores.model_disagreement_pct,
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

  function prefetchStrategies() {
    for (const strategy of ["tomorrow", "d25"]) {
      requestRecommendations(strategy, "", state.view).catch(() => {});
    }
  }

  function renderModelPanel() {
    if (!els.listModel) return;
    if (window.TraderModelQuality) {
      window.TraderModelQuality.render(els, state);
      return;
    }
    els.modelOverviewButton.hidden = true;
    if (els.modelDialog.open) els.modelDialog.close();
    els.listModel.hidden = state.strategy === "long";
    els.listModelTitle.textContent = "模型状态暂不可读";
    els.listModelVerdict.textContent = "模型说明页面加载失败。可刷新页面重试。";
    els.modelEvidence.hidden = true;
  }

  function renderPayload(payload) {
    renderModelPanel();
    payload = longGroups.displayPayload(payload);
    state.projectionVersion = patches.projectionVersion(payload);
    const items = Array.isArray(payload.items) ? payload.items : [], historical = payload.historical === true;
    const availability = !historical ? payload.head_availability : null;
    stateRenderer.setLongControls(payload.strategy === "long" && !historical);
    stateRenderer.setLongLayout(payload.strategy === "long" && payload.status === "ready" && !historical);
    longGroups.renderBar(els, state, payload.status === "ready" ? payload : null);
    const recommendations = longGroups.visibleRecommendations(
      payload,
      selection.visibleRecommendations(payload),
      state.longScope,
      state.longGroup,
    );
    const observationState = selection.observationDisplayState(payload, state.runtimePhase, state.statusPayload);
    const firstVisible = recommendations[0] || items[0];
    statusView.renderSummary(
      els,
      payload,
      items,
      observationState,
      firstVisible,
      selection,
      window.TraderRender,
      state.statusPayload,
    );
    renderSixSeatSummary(payload, recommendations);
    renderOutcomeSummary(payload);
    refreshSelectedDetail(payload);
    renderHealth(state.statusPayload || {});
    const definition = window.TraderRender.tableDefinition(payload);
    els.recommendationTable.classList.toggle("is-history", historical);
    els.recommendationTable.classList.remove("is-anchor-table");
    els.recommendationTable.classList.toggle("is-long-table", payload.strategy === "long" && !historical);
    els.tableColumns.innerHTML = definition.columns;
    els.tableHead.innerHTML = definition.head;
    if (payload.status === "not_ready" && recommendations.length === 0) {
      const readinessStatus = statusView.recommendationReadinessStatus(payload, state.statusPayload);
      const notReady = patches.notReadyMessage(payload, readinessStatus);
      const unavailable = availability && availability.status === "unavailable";
      stateRenderer.renderTableState(unavailable ? "本轮评分暂不可用" : notReady.message, window.TraderRender.tableColumnCount(payload));
      stateRenderer.setNotice(
        unavailable ? window.TraderRender.reasonLabels([availability.reason]).join("、") : notReady.notice,
        unavailable ? "warn" : notReady.level,
      );
      updateQuoteAge();
      return;
    }
    if (recommendations.length === 0) {
      const emptyMessage = historical
        ? "所选日期没有评分榜单"
        : payload.strategy === "long"
          ? longGroups.emptyMessage(payload, state.longScope)
          : payload.frozen
            ? patches.frozenEmptyMessage(payload)
            : patches.emptyRecommendationMessage(
              payload,
              0,
              statusView.recommendationReadinessStatus(payload, state.statusPayload),
            );
      stateRenderer.renderTableState(emptyMessage, window.TraderRender.tableColumnCount(payload));
    } else {
      els.tableBody.innerHTML = window.TraderRender.tableRows(recommendations, payload);
    }
    const notice = patches.snapshotNotice(
      payload,
      statusView.recommendationReadinessStatus(payload, state.statusPayload),
    );
    if (availability && availability.status === "retained") {
      const reason = window.TraderRender.reasonLabels([availability.reason]).join("、");
      stateRenderer.setNotice(`本轮评分未完成，保留上一份结果。${reason}`, "warn");
    } else {
      stateRenderer.setNotice(notice.message, notice.level);
    }
    stampRowIdentities(payload);
    updateQuoteAge();
  }
  function renderSixSeatSummary(payload, recommendations) {
    if (payload.strategy === "long") {
      els.sixSeatStatus.textContent = "不适用";
      els.sixSeatMeta.textContent = "长期观察名单不评分";
      return;
    }
    const counts = { recommend: 0, watch: 0, avoid: 0 };
    for (const item of recommendations) {
      if (Object.hasOwn(counts, item.tier)) counts[item.tier] += 1;
    }
    const presentation = window.TraderRender.scorePresentation(payload);
    const shadow = presentation.shadow;
    els.sixSeatStatus.textContent = payload.status === "not_ready" && recommendations.length === 0
      ? "待评分" : recommendations.length ? `${recommendations.length} / 6 只` : "合法空榜";
    const summary = presentation.preview
      ? `测试预览${shadow ? " · Shadow 仅观察" : ""} · 推荐 ${counts.recommend} · 关注 ${counts.watch} · 回避 ${counts.avoid}`
      : shadow
      ? `Shadow 仅观察 · 关注 ${counts.watch} · 回避 ${counts.avoid}`
      : `推荐 ${counts.recommend} · 关注 ${counts.watch} · 回避 ${counts.avoid}`;
    els.sixSeatMeta.textContent = summary;
  }
  function renderOutcomeSummary(payload) {
    if (!els.outcomeSummary) return;
    const historical = payload && payload.historical === true && payload.strategy !== "long"
      && !window.TraderRender.scorePresentation(payload).shadow;
    els.outcomeSummary.hidden = !historical;
    if (!historical) return;
    const summaries = Array.isArray(payload.outcome_summaries) ? payload.outcome_summaries : [];
    const targetIdentity = payload.prediction_target?.identity;
    const lines = summaries.filter((item) => !item.target || item.target.identity === targetIdentity).map((item) => {
      const label = item.tier === "recommend" ? "推荐" : item.tier === "selected" ? "全部入席" : "关注";
      const complete = Number(item.complete_count) || 0;
      const total = Number(item.sample_count) || 0;
      if (item.target) {
        const hits = Number(item.hit_count) || 0;
        const rate = complete ? `${(hits / complete * 100).toFixed(1)}%` : "—";
        return `${label}：已结算 ${complete}/${total} · 命中 ${hits} · 命中率 ${rate}`;
      }
      const positive = Number(item.positive_count) || 0;
      const average = item.average_net_excess_pct;
      const mean = average == null || !Number.isFinite(Number(average))
        ? "—" : `${Number(average).toFixed(2)}%`;
      const winRate = complete ? `${(positive / complete * 100).toFixed(1)}%` : "—";
      return `${label} T+${item.horizon}：已结算 ${complete}/${total} · 平均净超额 ${mean} · 胜率 ${winRate}`;
    });
    const unavailable = Array.isArray(payload.degraded_reasons)
      && payload.degraded_reasons.includes("outcome_summary_unavailable");
    els.outcomeSummary.textContent = unavailable
      ? "推荐与关注的后续统计暂不可用"
      : `近 31 个冻结交易日 · 推荐与关注分别统计\n${lines.join("\n") || "暂无可统计样本"}`;
  }
  function patchLiveRows(previous, payload) {
    if (!previous || !payload || previous.snapshot_id !== payload.snapshot_id) return false;
    if (previous.historical !== payload.historical) return false;
    if (payload.historical !== true) return false;
    const before = Array.isArray(previous.items) ? previous.items : [];
    const after = Array.isArray(payload.items) ? payload.items : [];
    if (before.length !== after.length) return false;
    const existingRows = new Map(
      Array.from(els.tableBody.querySelectorAll("tr[data-code]")).map((row) => [row.dataset.code, row]),
    );
    if (existingRows.size !== after.length) return false;
    const beforeByCode = new Map(before.map((item) => [item.code, item]));
    for (const item of after) {
      const prior = beforeByCode.get(item.code);
      const currentRow = existingRows.get(item.code);
      if (!prior || !currentRow) return false;
      if (
        prior.price === item.price
        && prior.pct_change === item.pct_change
        && prior.source_time === item.source_time
        && prior.quote_data_version === item.quote_data_version
      ) continue;
      const holder = document.createElement("tbody");
      holder.innerHTML = window.TraderRender.row(item, payload.historical === true);
      if (!holder.firstElementChild) return false;
      holder.firstElementChild.dataset.rowIdentity = rowIdentity(payload, item.code);
      currentRow.replaceWith(holder.firstElementChild);
    }
    return true;
  }
  function selectRow(event) {
    const row = event.target.closest("tr[data-code]");
    if (!row || !state.payload) return;
    const payload = longGroups.displayPayload(state.payload);
    const item = selection.detailItem(payload, row.dataset.code);
    if (!item) return;
    showDetail(item, payload);
  }

  function showDetail(item, payload) {
    errorDrawer.close(false);
    state.selectedCode = item.code;
    els.drawerCode.textContent = [item.code || "-", item.industry].filter(Boolean).join(" · ");
    els.drawerTitle.textContent = `${item.name || "股票"} 股票详情`;
    detailDrawer.render(item, payload, deliveryProfile(payload.strategy));
    els.detailDrawer.classList.add("is-open");
    els.detailDrawer.setAttribute("aria-hidden", "false");
    syncDrawerBackdrop();
    els.drawerClose.focus();
  }

  function refreshSelectedDetail(payload) {
    if (!state.selectedCode || !els.detailDrawer.classList.contains("is-open")) return;
    const item = selection.detailItem(payload, state.selectedCode);
    if (!item) {
      closeDrawer();
      return;
    }
    els.drawerCode.textContent = [item.code, item.industry].filter(Boolean).join(" · ");
    els.drawerTitle.textContent = `${item.name || "股票"} 股票详情`;
    detailDrawer.render(item, payload, deliveryProfile(payload.strategy));
  }

  function closeDrawer() {
    state.selectedCode = "";
    detailDrawer.clear();
    els.detailDrawer.classList.remove("is-open");
    els.detailDrawer.setAttribute("aria-hidden", "true");
    syncDrawerBackdrop();
  }

  function syncDrawerBackdrop() {
    const open = els.detailDrawer.classList.contains("is-open") || errorDrawer && errorDrawer.isOpen();
    els.drawerBackdrop.hidden = !open;
  }

  async function loadStatus() {
    const requestedProfile = state.profile;
    try {
      const response = await fetch(`/api/status${profileQuery() ? `?${profileQuery()}` : ""}`, { cache: "no-store" });
      const payload = await response.json();
      if (requestedProfile !== state.profile) return null;
      if (!response.ok) throw new Error("运行状态接口暂不可用");
      const compatibility = releaseContract.statusPayloadCompatibility(payload);
      if (!compatibility.compatible) throw releaseContract.mismatchError(compatibility.reason);
      if (compatibility.reason === "runtime_status_unavailable") {
        state.statusPayload = payload;
        renderModelPanel();
        els.runtimeStatus.textContent = "状态暂不可读";
        els.runtimeDot.dataset.state = "warn";
        renderHealth(payload);
        return null;
      }
      const recoveredFromReleaseMismatch = state.releaseMismatch;
      state.releaseMismatch = false;
      state.statusPayload = payload;
      renderModelPanel();
      const running = Boolean(payload.runtime_started);
      const previousPhase = state.runtimePhase;
      state.runtimePhase = typeof payload.phase === "string" ? payload.phase : "";
      els.runtimeStatus.textContent = payload.run_mode === "preview" ? "测试预览"
        : running ? "运行中" : payload.status === "not_ready" ? "未就绪" : "已停止";
      els.marketPhase.textContent = formatters.phaseLabel(payload.phase || "closed");
      const health = renderHealth(payload);
      els.runtimeDot.dataset.state = health.level === "normal" ? running ? "ok" : "warn" : health.level === "error" ? "error" : "warn";
      statusView.renderBudgetSummary(els, payload.deepseek_budget, state.payload, payload.deepseek);
      reconcileRecommendationIdentity(payload);
      if (state.payload && (previousPhase !== state.runtimePhase || state.payload.status === "not_ready")) {
        renderPayload(state.payload);
      } else if (state.payload) {
        statusView.renderSummary(
          els, state.payload, selection.visibleRecommendations(state.payload),
          selection.observationDisplayState(state.payload, state.runtimePhase, state.statusPayload),
          selection.visibleRecommendations(state.payload)[0], selection, window.TraderRender, state.statusPayload,
        );
      }
      const observationState = selection.observationDisplayState(state.payload, state.runtimePhase, state.statusPayload);
      if (
        state.payload
        && state.payload.status === "not_ready"
        && !state.date
        && ["open", "warming"].includes(observationState)
      ) {
        loadRecommendations("status_not_ready");
      }
      updateQuoteAge();
      if (recoveredFromReleaseMismatch) {
        connectStream();
        if (!state.date) loadRecommendations("release_recovered");
      }
      return payload;
    } catch (error) {
      if (requestedProfile !== state.profile) return null;
      if (releaseContract.isMismatchError(error)) {
        renderReleaseMismatch(error.reason);
        return null;
      }
      state.statusPayload = null;
      renderModelPanel();
      els.runtimeStatus.textContent = "状态不可用";
      els.runtimeDot.dataset.state = "error";
      renderHealth({
        health: { level: "error", issue_count: 1 },
        recent_errors: [{
          code: "runtime_status_unavailable",
          severity: "error",
          strategy: null,
          stage: "runtime",
          count: 1,
          recovery_status: "active",
        }],
      });
      return null;
    }
  }

  function renderReleaseMismatch(reason) {
    if (els.outcomeSummary) els.outcomeSummary.hidden = true;
    els.sixSeatStatus.textContent = "数据结构不一致";
    els.sixSeatMeta.textContent = "请刷新页面";
    state.releaseMismatch = true;
    state.statusPayload = null;
    if (els.listModel) {
      els.listModel.hidden = true;
      els.modelOverviewButton.hidden = true;
      if (els.modelDialog.open) els.modelDialog.close();
    }
    state.runtimePhase = "";
    window.TraderRender.rememberDiagnostic(
      diagnostics.runtimeDiagnostics,
      `release_contract_mismatch:${reason || "unknown"}`,
    );
    els.runtimeStatus.textContent = "待检查";
    els.runtimeDot.dataset.state = "error";
    els.streamStatus.textContent = "已阻止";
    if (state.stream) state.stream.close();
    state.stream = null;
    stateRenderer.renderTableState("服务数据结构不一致，请刷新页面");
    stateRenderer.setNotice("请刷新页面。若提示仍出现，请检查后台服务", "error");
  }

  function renderHealth(statusPayload) {
    const snapshotReasons = state.payload && Array.isArray(state.payload.degraded_reasons)
      ? state.payload.degraded_reasons
      : [];
    const health = statusView.renderHealth(
      els,
      statusPayload,
      snapshotReasons,
      state.strategy,
      (code) => window.TraderRender.rememberDiagnostic(diagnostics.runtimeDiagnostics, code),
    );
    const company = state.date || state.payload?.historical ? null : statusPayload.market_data?.sources?.company_evidence;
    errorDrawer.setIssues(health.visibleIssues, health.snapshotContext, company);
    return health;
  }

  function reconcileRecommendationIdentity(statusPayload) {
    if (state.date || !state.payload || !statusPayload || !statusPayload.strategies) return;
    const current = statusPayload.strategies[state.strategy];
    if (!current || !current.projection_version
      || current.projection_version === state.payload.projection_version) return;
    loadRecommendations("status_identity");
  }

  function updateQuoteAge() {
    statusView.updateQuoteAge(els, state.payload, window.TraderRender, state.statusPayload);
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
    els.refreshButton.classList.remove("is-busy");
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
      Array.from(els.tableBody.querySelectorAll("tr[data-code]")).map((row) => [row.dataset.code, row]),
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
    const recommendations = selection.visibleRecommendations(payload);
    const observationState = selection.observationDisplayState(payload, state.runtimePhase, state.statusPayload);
    const observations = selection.observationRecommendations(payload, state.runtimePhase, state.statusPayload);
    statusView.renderSummary(
      els,
      payload,
      items,
      observationState,
      recommendations[0] || observations[0] || items[0],
      selection,
      window.TraderRender,
      state.statusPayload,
    );
    updateQuoteAge();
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
      frozenEmptyMessage: () => "正式冻结结果为空；观察池已关闭且未保存",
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
        connect: () => { els.streamStatus.textContent = "已阻止"; },
      }),
    });
  }

  function rowIdentity(payload, code) {
    return [payload.strategy, payload.trade_date, payload.view, code].map((value) => String(value || "")).join(":");
  }

  function stampRowIdentities(payload) {
    if (!payload || !Array.isArray(payload.items)) return;
    els.tableBody.querySelectorAll("tr[data-code]").forEach((row) => {
      row.dataset.rowIdentity = rowIdentity(payload, row.dataset.code);
    });
  }

})();
