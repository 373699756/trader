(function () {
  "use strict";

  const STREAM_RETRY_INITIAL_MS = 1000;
  const STREAM_RETRY_MAX_MS = 15000;
  const FALLBACK_POLL_MS = 3000;
  const PATCH_LATENCY_SAMPLE_CAPACITY = 256;

  function create(dependencies) {
    const {
      state, dom, patches, formatters, diagnostics, patchToPaintSamples,
      loadRecommendations, loadStatus, applyRecommendationPatch, applyRecommendationBatch, applyOverlayPatch,
      requestRecommendationResync, recordBrowserError,
    } = dependencies;
    let reconnecting = false;

    function rememberEvent(event) {
      const parsed = Number(event.lastEventId);
      if (Number.isInteger(parsed) && parsed >= 0) state.lastEventId = parsed;
    }

    function eventPayload(event) {
      try {
        return JSON.parse(event.data || "{}");
      } catch (error) {
        recordBrowserError("event_json", error && error.message);
        requestRecommendationResync("event_schema_mismatch");
        return null;
      }
    }

    function eventMatchesCurrent(payload) {
      const deliveryProfile = state.strategy === "long" ? state.longProfile : state.profile;
      if (payload && payload.scoring_profile && payload.scoring_profile !== deliveryProfile) {
        return false;
      }
      const currentDate = state.payload && (state.payload.current_trade_date || state.payload.trade_date);
      return patches.eventMatchesCurrent(payload, state.strategy, currentDate);
    }

    function connect() {
      if (state.stream) state.stream.close();
      if (state.releaseMismatch) {
        state.stream = null;
        dom.streamStatus.textContent = "已阻止";
        return;
      }
      const parameters = new URLSearchParams();
      if (state.lastEventId > 0) parameters.set("cursor", String(state.lastEventId));
      const profile = state.strategy === "long" ? state.longProfile : state.profile;
      if (profile) parameters.set("profile", profile);
      const query = parameters.size ? `?${parameters.toString()}` : "";
      const stream = new EventSource(`/api/events${query}`);
      state.stream = stream;
      dom.streamStatus.textContent = "连接中";
      stream.onopen = () => {
        if (state.stream !== stream) return;
        dom.streamStatus.textContent = "实时";
        stopPolling();
        if (state.streamRetry) window.clearTimeout(state.streamRetry);
        state.streamRetry = null;
        state.streamRetryDelayMs = STREAM_RETRY_INITIAL_MS;
        if (reconnecting) {
          reconnecting = false;
          // The HTTP read at disconnect may precede a formal freeze committed during backoff.
          if (!state.date || state.source === "gpt") requestRecommendationResync("stream_reconnected");
        }
      };
      const refreshFreeze = (event) => {
        if (state.stream !== stream) return;
        const receivedAt = performance.now();
        rememberEvent(event);
        diagnostics.incrementalSseBytes += formatters.utf8Bytes(event.data || "");
        const payload = eventPayload(event);
        if (!state.date && eventMatchesCurrent(payload) && applyRecommendationPatch(payload)) {
          recordPatchPaint(receivedAt);
        }
      };
      const refreshOverlay = (event) => {
        if (state.stream !== stream) return;
        const receivedAt = performance.now();
        rememberEvent(event);
        diagnostics.incrementalSseBytes += formatters.utf8Bytes(event.data || "");
        const payload = eventPayload(event);
        if (!state.date && eventMatchesCurrent(payload) && applyOverlayPatch(payload)) {
          recordPatchPaint(receivedAt);
        }
      };
      const replaceBatch = (event) => {
        if (state.stream !== stream) return;
        const receivedAt = performance.now();
        rememberEvent(event);
        diagnostics.incrementalSseBytes += formatters.utf8Bytes(event.data || "");
        const payload = eventPayload(event);
        if (payload && applyRecommendationBatch(payload)) {
          recordPatchPaint(receivedAt);
        }
      };
      stream.addEventListener("batch", replaceBatch);
      stream.addEventListener("freeze", refreshFreeze);
      stream.addEventListener("overlay", refreshOverlay);
      stream.addEventListener("research", (event) => {
        if (state.stream !== stream) return;
        rememberEvent(event);
        diagnostics.incrementalSseBytes += formatters.utf8Bytes(event.data || "");
        if (state.source === "gpt" || (!state.date && state.strategy !== "long")) {
          dependencies.refreshResearch?.(eventPayload(event));
        }
      });
      stream.addEventListener("resync_required", (event) => {
        if (state.stream !== stream) return;
        rememberEvent(event);
        if (!state.date || state.source === "gpt") requestRecommendationResync("server_resync");
      });
      stream.onerror = () => {
        if (state.stream !== stream) return;
        stream.close();
        reconnecting = true;
        if (state.stream === stream) state.stream = null;
        dom.streamStatus.textContent = "轮询";
        startPolling();
        if ((!state.date || state.source === "gpt") && !state.releaseMismatch) {
          loadStatus().finally(() => {
            if (!state.date && !state.releaseMismatch) loadRecommendations("stream_disconnect");
          });
        }
        if (state.streamRetry) window.clearTimeout(state.streamRetry);
        const retryDelay = state.streamRetryDelayMs;
        state.streamRetryDelayMs = Math.min(STREAM_RETRY_MAX_MS, retryDelay * 2);
        state.streamRetry = window.setTimeout(() => {
          state.streamRetry = null;
          connect();
        }, retryDelay);
      };
    }

    function recordPatchPaint(receivedAt) {
      window.requestAnimationFrame(() => {
        const elapsed = Math.max(0, performance.now() - receivedAt);
        if (patchToPaintSamples.length >= PATCH_LATENCY_SAMPLE_CAPACITY) {
          patchToPaintSamples.shift();
          diagnostics.patchToPaintDroppedSamples += 1;
        }
        patchToPaintSamples.push(elapsed);
      });
    }

    function startPolling() {
      if (state.pollTimer) return;
      state.pollTimer = window.setInterval(() => {
        const selectionId = state.selectionSequence;
        loadStatus().then(() => {
          if (state.pollTimer && selectionId === state.selectionSequence && !state.date && !state.releaseMismatch) {
            loadRecommendations("poll");
          }
        });
      }, FALLBACK_POLL_MS);
    }

    function stopPolling() {
      if (!state.pollTimer) return;
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }

    return Object.freeze({ connect });
  }

  window.TraderDashboardStream = Object.freeze({ create });
})();
