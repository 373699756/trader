(function () {
  "use strict";

  function patchVersionValid(patch) {
    return Boolean(
      patch && typeof patch.publication_id === "string" && patch.publication_id
      && patch.publication_id === patch.snapshot_id
    );
  }

  function currentHeadDecision(current, next, fromHttp, changedInFlight = false) {
    if (typeof next.trade_date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(next.trade_date)) return "identity_mismatch";
    if (next.run_mode === "preview" && (!next.input_versions?.preview_run_id
      || typeof next.generated_at !== "string" || !Number.isFinite(Date.parse(next.generated_at)) || next.frozen)) {
      return "identity_mismatch";
    }
    if (!current) return "apply";
    // A weekend preview can refer to Friday's market while being generated on Saturday.
    const day = (value) => value.run_mode === "preview" && value.generated_at
      ? value.generated_at.slice(0, 10) : value.head_availability?.trade_date || value.trade_date;
    if (day(current) !== day(next)) return day(next) < day(current) ? "ignore_stale_publication" : "apply";
    if (current.frozen && (!next.frozen || next.snapshot_id !== current.snapshot_id)) return "ignore_late_draft";
    if (next.frozen && !current.frozen) return "apply";
    if (next.status === "not_ready") {
      return changedInFlight && current.status === "ready" ? "confirm_current_batch" : "apply";
    }
    if (current.status === "not_ready") return fromHttp ? "apply" : "confirm_current_batch";

    if (current.run_mode === "preview" && next.run_mode === "preview") {
      const previousRun = current.input_versions?.preview_run_id;
      const nextRun = next.input_versions?.preview_run_id;
      if (previousRun !== nextRun) {
        const previousTime = Date.parse(current.generated_at), nextTime = Date.parse(next.generated_at);
        if (nextTime === previousTime) return fromHttp ? "apply" : "confirm_current_batch";
        return nextTime > previousTime ? "apply" : "ignore_stale_publication";
      }
    }
    if (Number.isSafeInteger(current.publication_sequence)) {
      if (next.publication_sequence < current.publication_sequence) return "ignore_stale_publication";
      if (next.publication_sequence === current.publication_sequence) {
        if (current.snapshot_id !== next.snapshot_id) return "identity_mismatch";
        // A replay of the same publication carries neither HTTP availability nor later quote overlays.
        if (!fromHttp && (next.replace === true || current.head_availability)) return "ignore_stale_publication";
      }
    }
    return "apply";
  }

  function recommendationPatchFreeze(patch, payload, currentVersion, strategy, view) {
    if (!patchVersionValid(patch) || !Array.isArray(patch.upserts)
      || !Number.isSafeInteger(patch.publication_sequence) || patch.publication_sequence < 1
      || typeof patch.base_projection_version !== "string"
      || !Array.isArray(patch.removed_codes) || !Array.isArray(patch.removals)) return "schema_mismatch";
    if (!patchCoverageValid(patch.coverage) || patch.coverage.selected_count > patch.upserts.length) {
      return "schema_mismatch";
    }
    if (!projectionVersion(patch) || !patch.snapshot_id
      || patch.strategy !== strategy || !["live", "official"].includes(patch.view)
      || patch.view !== (patch.frozen ? "official" : "live")) return "identity_mismatch";
    const expectedDate = payload && (payload.current_trade_date || payload.trade_date);
    if (expectedDate && patch.trade_date !== expectedDate) return "identity_mismatch";
    if (!patchItemsValid(patch.upserts, patch.removed_codes, patch.removals)) return "topk_mismatch";
    const decision = currentHeadDecision(payload, patch, false);
    if (decision !== "apply") return decision;
    const baseVersion = patch.base_projection_version;
    if (baseVersion && baseVersion !== currentVersion) return "base_mismatch";
    if (!baseVersion && patch.replace !== true && payload && payload.status !== "not_ready") return "base_mismatch";
    return "apply";
  }

  function overlayPatchFreeze(patch, payload, currentVersion, strategy) {
    if (!patchVersionValid(patch) || !Array.isArray(patch.quotes)) return "schema_mismatch";
    if (!payload || patch.strategy !== strategy || patch.trade_date !== payload.trade_date) return "identity_mismatch";
    const incomingProjection = projectionVersion(patch);
    if (!incomingProjection || patch.snapshot_id !== payload.snapshot_id
      || incomingProjection === currentVersion) {
      return "overlay_projection_mismatch";
    }
    if (!patch.quotes.every((quote) => quote && typeof quote.code === "string" && quote.code)) {
      return "schema_mismatch";
    }
    return "apply";
  }

  function projectionVersion(payload) {
    return payload && typeof payload.projection_version === "string" ? payload.projection_version : "";
  }

  function replacementPayload(current, patch, items) {
    const coverage = { ...patch.coverage };
    return {
      ...current,
      status: "ready",
      score_status: "scored",
      freeze_version: patch.snapshot_id,
      publication_id: patch.publication_id,
      publication_sequence: patch.publication_sequence,
      content_hash: patch.content_hash,
      snapshot_id: patch.snapshot_id,
      projection_version: patch.projection_version,
      strategy: patch.strategy,
      scoring_profile: patch.scoring_profile,
      trade_date: patch.trade_date,
      requested_date: null,
      current_trade_date: patch.current_trade_date || patch.trade_date,
      historical: false,
      view: patch.view,
      phase: patch.phase,
      stage: patch.phase,
      observed_at: patch.published_at,
      published_at: patch.published_at,
      strategy_version: patch.strategy_version,
      input_versions: patch.input_versions || {},
      prediction_target: patch.prediction_target || null,
      fusion_mode: patch.fusion_mode,
      stale: patch.stale,
      frozen: patch.frozen,
      freeze_kind: patch.freeze_kind || null,
      frozen_at: patch.frozen_at || null,
      run_mode: patch.run_mode,
      market_trade_date: patch.market_trade_date,
      market_as_of: patch.market_as_of,
      generated_at: patch.generated_at,
      model_hash: patch.model_hash || null,
      model_quality: patch.model_quality || null,
      model_adopted_at: patch.model_adopted_at || null,
      quote_as_of: patch.quote_as_of || null,
      prediction_dates: Array.isArray(patch.prediction_dates) ? patch.prediction_dates : [],
      degraded_reasons: patch.degraded_reasons || [],
      read_reasons: patch.read_reasons || [],
      filter_reason_counts: patch.filter_reason_counts || {},
      quality_counts: patch.quality_counts || {},
      head_availability: null,
      coverage,
      selection_diagnostics: patch.selection_diagnostics || {},
      pipeline: patch.pipeline || null,
      readiness_reason: null,
      draft: null,
      long_groups: Array.isArray(patch.long_groups) ? patch.long_groups : current.long_groups || [],
      items,
      top_scores: Array.isArray(patch.top_scores) ? patch.top_scores : current.top_scores || [],
      error: null,
    };
  }

  function eventMatchesCurrent(payload, strategy, tradeDate) {
    if (!payload || payload.strategy !== strategy) return false;
    return !tradeDate || payload.trade_date === tradeDate;
  }

  function emptyRecommendationMessage(payload, observationCount, inputQuality) {
    const observations = Number(observationCount);
    const scoredSummary = scoredEmptySummary(payload, inputQuality);
    if (scoredSummary) return scoredSummary;
    if (Number.isInteger(observations) && observations > 0) {
      return `本轮无正式推荐；${observations}只进入观察池，具体原因见下表`;
    }
    return savedEmptyReason(payload) || "当前没有达到正式推荐条件的股票";
  }

  function savedEmptyReason(payload) {
    const diagnostics = payload && payload.selection_diagnostics || {};
    const maximum = Number(diagnostics.maximum_final_score);
    const floor = Number(diagnostics.observation_floor);
    const threshold = Number(diagnostics.executable_threshold);
    if (diagnostics.empty_reason === "score_below_observation_floor"
      && !window.TraderRender.scorePresentation(payload).localScore) {
      return "本地评分未达到观察线，未产生推荐或观察项";
    }
    if (diagnostics.empty_reason === "score_below_observation_floor" && diagnostics.maximum_final_score != null
      && diagnostics.observation_floor != null && Number.isFinite(maximum) && Number.isFinite(floor)) {
      const formal = diagnostics.executable_threshold != null && Number.isFinite(threshold)
        ? `（正式门槛 ${threshold.toFixed(2)}）`
        : "";
      return `最高评分 ${maximum.toFixed(2)}，低于观察门槛 ${floor.toFixed(2)}${formal}，本轮无正式推荐和观察项`;
    }
    if (diagnostics.empty_reason === "no_scored_candidates") return "本轮没有可评分候选";
    if (diagnostics.empty_reason === "risk_or_execution_blocked") {
      const reasons = reasonCountSummary(diagnostics.blocked_reason_counts);
      return reasons
        ? `达到观察门槛的候选均不可执行：${reasons}`
        : "达到观察门槛的候选均不可执行，但快照未记录具体阻断原因";
    }
    if (diagnostics.empty_reason === "selection_limits") {
      const reasons = selectionLimitSummary(diagnostics.selection_skip_reason_counts);
      return reasons
        ? `候选达到门槛，但均受最终选择限制：${reasons}`
        : "候选达到门槛，但均受最终选择限制；快照未记录具体限制";
    }
    return "";
  }

  function scoredEmptySummary(payload, inputQuality) {
    const diagnostics = payload && payload.selection_diagnostics || {};
    const presentation = window.TraderRender.scorePresentation(payload);
    const action = pipelineStage(inputQuality, "action_gate");
    const maximum = finiteNumber(diagnostics.maximum_final_score);
    const threshold = finiteNumber(diagnostics.executable_threshold);
    const observationCount = pipelineFacetCount(action, "observation_threshold_met");
    const executableCount = pipelineFacetCount(action, "executable_threshold_met");
    if (presentation.modelOrder) {
      if (maximum == null) return diagnostics.empty_reason === "score_below_observation_floor"
        ? "本地评分未达到观察线，未产生推荐或观察项" : "";
      const score = window.TraderRender.number(maximum, 2);
      const maximumSummary = presentation.tomorrowProbability
        ? `最高${presentation.finalLabel} ${score}%`
        : `最高模型排序分 ${score}`;
      const counts = observationCount == null || executableCount == null ? ""
        : `达到观察线 ${observationCount}只、正式线 ${executableCount}只；`;
      const reasons = reasonCountSummary(inputQuality && inputQuality.supply_reason_counts, 3);
      const scale = presentation.tomorrowProbability ? "达标概率" : "排名百分位";
      const blocker = diagnostics.empty_reason === "score_below_observation_floor" ? "本地评分未达到观察线；" : "";
      return `模型排序已完成｜${maximumSummary}；${counts}${blocker}动作资格按本地评分和风险条件判定，${scale}不与本地动作线比较${reasons ? `；主要原因：${reasons}` : ""}`;
    }
    if (!presentation.localScore || maximum == null || threshold == null
      || observationCount == null || executableCount == null) return "";
    const gap = threshold - maximum;
    const position = gap > 0.005
      ? `距离正式线 ${gap.toFixed(2)}`
      : `已达到正式线 ${threshold.toFixed(2)}`;
    const reasons = reasonCountSummary(inputQuality && inputQuality.supply_reason_counts, 3);
    return `评分已完成｜最高分 ${maximum.toFixed(2)}，${position}；达到观察线 ${observationCount}只、正式线 ${executableCount}只${reasons ? `；主要原因：${reasons}` : ""}`;
  }

  function frozenEmptyMessage(payload) {
    if (payload?.status !== "ready" || !payload.frozen) {
      return payload?.historical ? "所选日期没有评分榜单" : "等待当前策略快照";
    }
    if (window.TraderRender.scorePresentation(payload).researchScoreTitle) {
      return "所选日期的研究榜已冻结，没有股票入选。";
    }
    const method = payload.freeze_kind === "close_fallback" ? "经收盘补算后已冻结" : "已正式冻结";
    const summary = payload.selection_diagnostics?.empty_reason === "score_below_observation_floor"
      ? scoredEmptySummary(payload, payload) : "";
    const reason = summary || savedEmptyReason(payload) || "原记录未提供可识别的空榜原因";
    return `${payload.historical ? "所选日期" : "本轮"}${method}，没有股票入选。${reason}`;
  }

  function reasonCountSummary(values, limit) {
    if (!values || typeof values !== "object") return "";
    return Object.entries(values)
      .filter(([reason, count]) => reason && Number.isInteger(count) && count > 0)
      .sort((left, right) => right[1] - left[1] || left[0].localeCompare(right[0]))
      .slice(0, Number.isInteger(limit) && limit > 0 ? limit : 3)
      .map(([reason, count]) => `${reasonLabel(reason)}（${count}只）`)
      .join("、");
  }

  function reasonLabel(reason) {
    const action = window.TraderRender.actionReason(reason);
    return action !== "推荐条件暂未满足" ? action : window.TraderRender.reasonLabel(reason);
  }

  function selectionLimitSummary(values) {
    const labels = {
      top_k_limit: "池容量已满",
      board_fraction_limit: "单板集中度上限",
      competition_group_limit: "竞争组集中度上限",
      industry_limit: "行业集中度上限",
    };
    if (!values || typeof values !== "object") return "";
    return Object.entries(values)
      .filter(([reason, count]) => reason && Number.isInteger(count) && count > 0)
      .sort((left, right) => right[1] - left[1] || left[0].localeCompare(right[0]))
      .slice(0, 3)
      .map(([reason, count]) => `${labels[reason] || "其他选择限制"}（${count}只）`)
      .join("、");
  }

  function notReadyMessage(payload, inputQuality) {
    const strategy = payload && payload.strategy;
    const reason = payload && payload.readiness_reason;
    if (strategy === "long" || reason === "long_snapshot_not_ready") {
      return {
        message: "长期策略当前尚无可用数据",
        notice: "长期策略只展示当前研究快照",
        level: "idle",
      };
    }
    const blocker = inputQuality && inputQuality.primary_blocker;
    const progress = inputQuality && Number.isInteger(inputQuality.total) && inputQuality.total > 0
      ? `（${inputQuality.completed || 0}/${inputQuality.total}）` : "";
    const elapsed = inputQuality && Number.isFinite(inputQuality.elapsed_seconds)
      ? `，耗时 ${Math.floor(inputQuality.elapsed_seconds)} 秒` : "";
    if (blocker === "history_projection_loading") {
      const stages = {
        reading_published_snapshot: "正在加载本地历史数据",
        publishing_history_projection: "正在校验历史投影容量",
        reading_company_inputs: "正在加载公司资料",
        binding_startup_inputs: "正在绑定评分输入",
      };
      return {
        message: `${stages[inputQuality.stage] || "正在加载本地历史数据"}${progress}${elapsed}`,
        notice: "历史加载完成后自动重试评分，请稍候",
        level: "idle",
      };
    }
    if (blocker === "history_projection_failed") {
      return {
        message: `本地历史加载失败，暂不能生成荐股${progress}${elapsed}`,
        notice: `原因：${inputQuality.failure_reason}；处理后重启服务重新加载`,
        level: "warn",
      };
    }
    const historyStage = pipelineStage(inputQuality, "strategy_history");
    const modelStage = pipelineStage(inputQuality, "model_input");
    const refreshStage = pipelineStage(inputQuality, "candidate_refresh");
    const coverageStage = pipelineStage(inputQuality, "input_coverage");
    if (["market_population_stale", "stale_quote"].includes(blocker)) {
      const stale = nonNegativeInteger(
        inputQuality && inputQuality.population_filter_reason_counts
          && inputQuality.population_filter_reason_counts.stale_quote,
      ) || 0;
      const population = nonNegativeInteger(inputQuality && inputQuality.population_count) || stale;
      const message = `暂不可发布｜全市场行情已过期 ${stale} / ${population}，等待本轮行情刷新`;
      return { message, notice: message, level: "warn" };
    }
    if (blocker === "market_liquidity_history_unavailable") {
      const missing = nonNegativeInteger(
        inputQuality && inputQuality.population_filter_reason_counts
          && inputQuality.population_filter_reason_counts.missing_liquidity_history,
      ) || 0;
      const population = nonNegativeInteger(inputQuality && inputQuality.population_count) || missing;
      const message = `暂不可发布｜全市场流动性历史未就绪 ${missing} / ${population}，请手动执行 sync history 后重启`;
      return { message, notice: message, level: "warn" };
    }
    if (blocker === "model_input_unavailable") {
      const historyEligible = nonNegativeInteger(historyStage && historyStage.output_count) || 0;
      const modelEligible = nonNegativeInteger(modelStage && modelStage.output_count) || 0;
      const message = `暂不可发布｜策略历史合格 ${historyEligible} 只，但模型输入合格 ${modelEligible} 只；请核对模型所需行业与特征字段`;
      return { message, notice: message, level: "warn" };
    }
    const requested = nonNegativeInteger(refreshStage && refreshStage.input_count);
    if (["candidate_quotes_pending", "scoring_pending"].includes(blocker) && requested != null) {
      const covered = nonNegativeInteger(refreshStage && refreshStage.output_count) || 0;
      const message = `采集中｜候选行情 ${covered} / ${requested}，评分尚未完成`;
      return { message, notice: message, level: "idle" };
    }
    const blocked = coverageBlockerMessage(
      blocker,
      coverageStage,
      requested,
      nonNegativeInteger(inputQuality && inputQuality.history_required_sessions),
    );
    if (blocked) return { message: blocked, notice: blocked, level: "warn" };
    if (reason === "afternoon_freeze_pending") {
      return {
        message: "15:00 正式快照尚未形成",
        notice: "冻结流程尚未完成；不会展示上一交易日结果",
        level: "warn",
      };
    }
    if (reason === "afternoon_close_recovery_pending") {
      return {
        message: "15:00 正式快照缺失",
        notice: "正在等待允许的收盘恢复；不会展示上一交易日结果",
        level: "warn",
      };
    }
    if (reason === "snapshot_not_published") {
      const label = window.TraderSelection?.strategyLabel(strategy) || "当前";
      return {
        message: `${label}策略当前快照尚未发布`,
        notice: "当前策略快照尚未形成，等待本地评分发布",
        level: "idle",
      };
    }
    return {
      message: "当前暂无可用荐股数据",
      notice: "快照未提供未就绪原因，请检查运行状态",
      level: "idle",
    };
  }

  function coverageBlockerMessage(blocker, coverageStage, requested, historyRequiredSessions) {
    if (requested == null || requested <= 0) return "";
    if (blocker === "candidate_feature_coverage_incomplete") {
      return blockedCoverage("候选行情", pipelineFacetCount(coverageStage, "candidate_features"), requested, requested);
    }
    if (blocker === "security_master_coverage_incomplete") {
      return blockedCoverage("基础资料", pipelineFacetCount(coverageStage, "security_master"), requested, requested);
    }
    if (blocker === "strategy_history_unavailable") {
      const requirement = historyRequiredSessions == null ? "当前策略历史要求" : `至少 ${historyRequiredSessions} 个交易日`;
      return `暂不可发布｜符合${requirement} ${pipelineFacetCount(coverageStage, "history") || 0} / ${requested}，请手动执行 sync history 后重启`;
    }
    return "";
  }

  function blockedCoverage(label, rawCovered, total, required) {
    const covered = nonNegativeInteger(rawCovered);
    if (covered == null) return "";
    const qualifier = required === total ? "要求" : "要求至少";
    return `暂不可发布｜${label} ${covered} / ${total}，${qualifier} ${required} / ${total}`;
  }

  function snapshotNotice(payload, inputQuality) {
    if (!payload || payload.status === "not_ready") {
      const notReady = notReadyMessage(payload || {}, inputQuality);
      return { message: notReady.notice, level: notReady.level };
    }
    const { quality: reasons, context } = window.TraderRender.snapshotReasons(payload.degraded_reasons);
    const reading = window.TraderRender.reasonLabels(payload.read_reasons).join("、");
    if (payload.strategy === "long" && payload.read_reasons?.includes("long_api_pending")) {
      return { level: "warning", message: "正在读取服务名单，暂显示随包长期名单" };
    }
    if (payload.strategy === "long" && payload.read_reasons?.includes("long_api_unavailable")) {
      return { level: "warning", message: "服务名单暂不可用，当前显示随包长期名单" };
    }
    const presentation = window.TraderRender.scorePresentation(payload);
    const degraded = reasons.length ? reasonLabels(reasons, payload.frozen === true, payload) : "";
    if (presentation.researchScoreTitle) {
      const time = payload.frozen_at ? window.TraderRender.formatDateTime(payload.frozen_at) : "未知";
      return {
        level: reading ? "warning" : "ok",
        message: `${payload.scoring_profile.toUpperCase()} 研究榜 · 冻结时间 ${time} · 结果仅供观察，未扣交易成本${reading ? " · " + reading : ""}`,
      };
    }
    if (presentation.preview) {
      return {
        level: degraded ? "warning" : "idle",
        message: `测试预览 · 数据 ${payload.market_trade_date} 收盘 · 计算 ${window.TraderRender.formatDateTime(payload.generated_at)}${presentation.shadow ? " · Shadow 仅观察" : ""} · 不冻结、不计入正式推荐业绩${degraded ? ` · 降级：${degraded}` : ""}`,
      };
    }
    if (presentation.shadow) {
      return {
        level: payload.stale || degraded ? "warning" : "idle",
        message: `Shadow · ${presentation.modelOrder ? "模型排序" : "本地评分"}仅供观察，尚无生产授权，不计入正式推荐业绩${payload.stale ? " · 行情已过期" : ""}${degraded ? ` · 降级：${degraded}` : ""}`,
      };
    }
    const fallback = payload.phase === "close_fallback" || payload.freeze_kind === "close_fallback" || context.includes("close_fallback");
    const method = context.includes("local_only") || payload.phase === "close_fallback"
      ? presentation.modelOrder ? "模型排序，未使用风险复核"
        : presentation.probabilityLabel ? "按本地评分排序，未使用风险复核" : "仅本地评分"
      : presentation.modelOrder ? "模型排序" : "本地评分排序";
    const generation = fallback ? [method, context.includes("official_close") ? "采用正式收盘价" : ""].filter(Boolean).join(" · ")
      : window.TraderRender.reasonLabels(context).join(" · ");
    if (payload.historical === true) {
      const kind = fallback ? `收盘补算结果（${generation}）`
        : `名单与评分为当日冻结结果${generation ? " · " + generation : ""}`;
      return {
        level: degraded || reading ? "warning" : "ok",
        message: `历史快照 · ${kind} · 行情按最新可用报价展示${degraded ? ` · 当日固化时降级：${degraded}` : ""}${reading ? ` · 当前读取状态 · ${reading}` : ""}`,
      };
    }
    if (fallback) {
      return {
        level: degraded ? "warning" : "ok",
        message: `已冻结 · 收盘补算 · ${generation} · ${window.TraderRender.formatTime(payload.published_at)}${degraded ? ` · 固化时降级：${degraded}` : ""}`,
      };
    }
    if (payload.stale) {
      return {
        level: "warning",
        message: `行情已过期，当前结果仅供观察${degraded ? ` · 降级：${degraded}` : ""}`,
      };
    }
    if (payload.frozen) {
      const anchor = ["tomorrow", "d25"].includes(payload.strategy) ? "15:00 已冻结" : "已冻结";
      return {
        level: degraded ? "warning" : "ok",
        message: `${anchor} · 名单与评分不变 · 行情按最新可用报价展示${generation ? " · " + generation : ""}${degraded ? ` · 冻结时降级：${degraded}` : ""}`,
      };
    }
    if (payload.strategy === "long") {
      const retained = payload.items?.some((item) => item.quote_status === "retained");
      const label = retained ? "长期观察 · 含保留行情" : degraded ? "长期观察" : "长期实时数据";
      return {
        level: retained || degraded ? "warning" : "ok",
        message: `${label} · 不评分、不冻结 · 发布于 ${window.TraderRender.formatTime(payload.published_at)}${degraded ? ` · 降级：${degraded}` : ""}`,
      };
    }
    if (payload.view === "live") {
      return {
        level: "warning",
        message: `实时快照 · ${window.TraderRender.formatTime(payload.published_at)} · 未冻结，名单与评分可能变化${degraded ? ` · 降级：${degraded}` : ""}`,
      };
    }
    return {
      level: degraded ? "warning" : "ok",
      message: `快照 ${window.TraderRender.formatTime(payload.published_at)} · ${presentation.modelOrder ? "模型排序" : window.TraderRender.fusionModeLabel(payload.fusion_mode)}${degraded ? ` · 降级：${degraded}` : ""}`,
    };
  }

  function reasonLabels(values, frozen, snapshot) {
    return [...new Set(values.map((value) => frozen ? frozenReasonLabel(value, snapshot) : window.TraderRender.reasonLabel(value)))].join("、");
  }

  function frozenReasonLabel(value, snapshot) {
    const reason = String(value || "");
    if (window.TraderRender.scorePresentation(snapshot).modelOrder
      && ["deepseek_pending", "deepseek_deferred_until_afternoon", "model_unavailable"].includes(reason)) {
      return "风险复核未生效，保留已固定的模型排序与动作";
    }
    if (reason === "deepseek_pending") return "模型复核未在冻结前完成（已按本地评分固化）";
    if (reason === "deepseek_incomplete") return "模型复核未在冻结前全部完成（已按可用结果固化）";
    if (reason === "deepseek_deferred_until_afternoon") {
      return "冻结前未安排模型复核（已按本地评分固化）";
    }
    if (reason === "deepseek_skipped_no_eligible_candidates") return "冻结时无符合模型复核条件的候选";
    if (reason === "model_unavailable") return "冻结时模型服务不可用（已按本地评分固化）";
    const separator = reason.indexOf(":");
    if (separator > 0 && reason.slice(separator + 1) === "board_data_reliability_below_threshold") {
      const board = ({ main: "主板", chinext: "创业板", star: "科创板" })[reason.slice(0, separator)];
      if (board) return `${board}板块数据可靠度不足`;
    }
    return window.TraderRender.reasonLabel(reason);
  }

  function mergePatchItems(existingItems, upserts, removed) {
    const byCode = new Map((existingItems || []).map((item) => [item.code, item]));
    for (const code of removed) byCode.delete(code);
    for (const item of upserts) {
      if (item && item.code) byCode.set(item.code, item);
    }
    return Array.from(byCode.values()).sort((left, right) => {
      const leftRank = Number(left.rank);
      const rightRank = Number(right.rank);
      if (Number.isFinite(leftRank) && Number.isFinite(rightRank) && leftRank !== rightRank) return leftRank - rightRank;
      return String(left.code || "").localeCompare(String(right.code || ""));
    });
  }

  function actionOrder(action) {
    return ({ executable: 0, observe: 1, unavailable: 2 })[String(action || "")] ?? 0;
  }

  function finiteNumber(value) {
    if (value == null || value === "" || typeof value === "boolean") return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function nonNegativeInteger(value) {
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed >= 0 ? parsed : null;
  }

  function pipelineStage(inputQuality, key) {
    const pipeline = inputQuality && inputQuality.pipeline;
    const stages = pipeline && Array.isArray(pipeline.stages) ? pipeline.stages : [];
    return stages.find((stage) => stage && stage.key === key) || null;
  }

  function pipelineFacetCount(stage, key) {
    const facets = stage && Array.isArray(stage.facets) ? stage.facets : [];
    const facet = facets.find((value) => value && value.key === key);
    return nonNegativeInteger(facet && facet.count);
  }

  function patchItemsValid(upserts, removedCodes, removals) {
    const codes = upserts.map((item) => item && item.code);
    const removed = [...removedCodes, ...removals];
    return codes.every((code) => typeof code === "string" && code)
      && removed.every((code) => typeof code === "string" && code)
      && new Set(codes).size === codes.length
      && !codes.some((code) => removed.includes(code));
  }

  function patchCoverageValid(coverage) {
    if (!coverage || typeof coverage !== "object") return false;
    const candidate = nonNegativeInteger(coverage.candidate_count);
    const evaluated = nonNegativeInteger(coverage.evaluated_count);
    const rejected = nonNegativeInteger(coverage.rejected_count);
    const selected = nonNegativeInteger(coverage.selected_count);
    const executable = nonNegativeInteger(coverage.executable_count);
    const observation = nonNegativeInteger(coverage.observation_count);
    const unavailable = nonNegativeInteger(coverage.unavailable_count);
    return [candidate, evaluated, rejected, selected, executable, observation, unavailable].every((value) => value != null)
      && evaluated <= candidate
      && rejected <= candidate
      && selected <= candidate
      && executable + observation + unavailable === selected;
  }

  function topKValid(items, strategy) {
    if (!Array.isArray(items) || (strategy !== "long" && items.length > 6)) return false;
    const codes = items.map((item) => item && item.code);
    const ranks = items.map((item) => Number(item && item.rank));
    const unsupportedAction = items.some(
      (item) => item && item.action && !["executable", "observe", "unavailable"].includes(item.action),
    );
    return codes.every((code) => typeof code === "string" && code)
      && new Set(codes).size === codes.length
      && ranks.every((rank, index) => Number.isInteger(rank) && rank === index + 1)
      && (strategy === "long" || !unsupportedAction);
  }

  window.TraderDashboardPatches = Object.freeze({
    currentHeadDecision,
    emptyRecommendationMessage,
    frozenEmptyMessage,
    mergePatchItems,
    notReadyMessage,
    overlayPatchFreeze,
    eventMatchesCurrent,
    patchVersionValid,
    projectionVersion,
    recommendationPatchFreeze,
    replacementPayload,
    snapshotNotice,
    topKValid,
  });
})();
