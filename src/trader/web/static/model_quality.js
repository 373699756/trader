(function () {
  "use strict";

  const time = (value) => value ? window.TraderRender.formatDateTime(value) : "未记录";
  const escape = (value) => window.TraderRender.escapeHtml(String(value));
  const trainingClock = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });

  function shortDate(iso, referenceDate) {
    if (!iso) return "未记录";
    const [year, month, day] = iso.split("-");
    const prefix = year === referenceDate?.slice(0, 4) ? "" : year + " 年 ";
    return `${prefix}${Number(month)} 月 ${Number(day)} 日`;
  }

  function trainingTime(timestamp, referenceDate) {
    if (!timestamp) return "未记录";
    const date = new Date(timestamp);
    if (!Number.isFinite(date.getTime())) return "未记录";
    const parts = Object.fromEntries(trainingClock.formatToParts(date).map((part) => [part.type, part.value]));
    return `${shortDate([parts.year, parts.month, parts.day].join("-"), referenceDate)} ${parts.hour}:${parts.minute}`;
  }

  function calibrationSummary(calibration) {
    if (!calibration) return "当时没有记录概率是否调过。";
    const adjusted = calibration.method !== "fitted";
    const prefix = adjusted ? "概率调过，请谨慎参考。" : "概率没有调过。";
    if (calibration.constant_scores) return prefix + "校准时，所有股票得分相同，无法区分哪只更容易达标。";
    switch (calibration.method) {
      case "fixed_negative": return prefix + "校准时，高分股票反而更少达标。";
      case "fixed_zero": return prefix + "校准时，分数高低未能区分哪些股票更容易达标。";
      case "fixed_nonfinite": return prefix + "原来的换算结果出现数值异常。";
      case "fitted": return prefix;
      default: return "当时没有记录概率是否调过。";
    }
  }

  function hasComparison(quality) {
    return quality?.coverage_complete && quality.scored_rows > 0
      && Number.isFinite(quality.brier) && Number.isFinite(quality.baseline_brier);
  }

  function validationSummary(quality, strategy) {
    if (!hasComparison(quality)) return "本期验证资料不足，无法比较预测误差。";
    const diagnostic = quality.diagnostic_calibration;
    const subject = strategy === "tomorrow"
      ? (diagnostic && diagnostic.method !== "fitted" ? "单独训练的验证用模型调过概率。" : "") + "在验证用模型的测试中，"
      : "本期验证中，";
    if (quality.brier > quality.baseline_brier) return subject + "给所有股票都用历史平均达标率，预测误差更小。";
    if (quality.brier < quality.baseline_brier) return subject + "模型逐只预测，比只看历史平均达标率更准。";
    return subject + "模型与只看历史平均达标率的预测误差相同。";
  }

  function calibrationFigures(calibration) {
    if (!calibration) return "未记录";
    const coefficient = (n) => Number.isFinite(n) ? String(Number(n.toPrecision(5))) : "数值异常";
    const slopes = `原始斜率 ${coefficient(calibration.raw_slope)}，实际斜率 ${coefficient(calibration.slope)}`;
    if (!calibration.rows) return slopes;
    const rate = (100 * calibration.positive_rows / calibration.rows).toFixed(2);
    const observed = `校准期 ${calibration.rows.toLocaleString("zh-CN")} 条样本中有 ${calibration.positive_rows.toLocaleString("zh-CN")} 条达标（${rate}%）`;
    return `${slopes}。${observed}。` + (calibration.method === "fitted" ? "" : "调整时重算了截距，让平均预测概率与这个达标率一致。");
  }

  function qualityFacts(quality, strategy, profile) {
    if (!quality) return [["验证依据", "没有可展示的校准和验证记录。"]];
    const facts = [["概率校准", calibrationFigures(quality.calibration)]];
    if (quality.diagnostic_calibration) {
      facts.push(["验证用模型校准", calibrationSummary(quality.diagnostic_calibration) + calibrationFigures(quality.diagnostic_calibration)]);
    }
    facts.push(["独立验证日期", `${quality.validation_start} 至 ${quality.validation_end}`],
      ["可评分样本", `${quality.scored_rows.toLocaleString("zh-CN")} 条${quality.coverage_complete ? "" : "，日期覆盖不完整"}`],
      [strategy === "tomorrow" ? "验证用模型预测误差" : "模型预测误差",
        Number.isFinite(quality.brier) && Number.isFinite(quality.baseline_brier)
          ? `模型 ${quality.brier.toFixed(5)}，历史平均达标率基准 ${quality.baseline_brier.toFixed(5)}（Brier，越小越准）`
          : "缺少同一批样本的对照数据"]);
    if (strategy === "tomorrow" && Number.isInteger(quality.seats) && Number.isInteger(quality.unsettled)
      && Number.isInteger(quality.hits)) {
      const settled = quality.seats - quality.unsettled;
      const rate = settled ? `（${(100 * quality.hits / settled).toFixed(1)}%）` : "";
      facts.push(["验证用模型选席", `${settled} 个已结算席位中 ${quality.hits} 个达标${rate}，${quality.unsettled} 席待结算`]);
    } else if (strategy === "tomorrow" && profile === "v1"
      && quality.seats === null && quality.hits === null && quality.unsettled === null) {
      facts.push(["验证用模型选席", "不适用。验证样本缺少选席所需的本地评分，无法统计席位命中率。"]);
    }
    return facts;
  }

  function predictions(payload) {
    const days = payload.prediction_dates;
    const tomorrow = payload.strategy === "tomorrow";
    if (!Array.isArray(days) || days.length !== (tomorrow ? 1 : 4)) return "没有完整交易日记录";
    const threshold = payload.prediction_target?.threshold_bps;
    const target = Number.isFinite(threshold) ? `至少上涨 ${threshold / 100}%` : "是否达标";
    return tomorrow ? `${days[0]} 收盘，相对榜单日收盘${target}`
      : `${days.join("、")}，四日各自相对榜单日收盘的涨幅取平均，${target}`;
  }

  function attemptLabel(attempt) {
    if (!attempt) return "未记录";
    const status = { trained: "训练完成", reused: "复用已有模型", failed: "训练失败", cancelled: "训练取消" }[attempt.status];
    return `${time(attempt.finished_at)} · ${status} · 资料截至 ${attempt.source_cutoff || "未记录"}`
      + (attempt.reason ? `（${attempt.reason}）` : "");
  }

  function timeFacts(quality, snapshot, row, sameModel) {
    const facts = [["训练完成（北京时间）", time(quality?.trained_at)], ["训练资料截至", quality?.source_cutoff || "未记录"],
      ["已知达标结果截至", quality?.label_cutoff || "未记录"]];
    if (sameModel) facts.push(["训练时应有行情截至", row.training_expected_cutoff || "待核"]);
    if (snapshot) {
      facts.push(["生成本榜的服务首次采用", time(snapshot.model_adopted_at)], ["本榜生成", time(snapshot.generated_at)],
        ["评分所用行情最晚", time(snapshot.quote_as_of)], ["预测交易日", predictions(snapshot)]);
    }
    if (row) facts.push(["本地最新行情", row.local_history_cutoff || "待核"], ["当前应有行情截至", row.expected_history_cutoff || "待核"],
      ["本档最新训练记录", attemptLabel(row.latest_attempt)]);
    return facts;
  }

  function writeFacts(element, facts) {
    const html = facts.map(([name, value]) => `<div><dt>${escape(name)}</dt><dd>${escape(value)}</dd></div>`).join("");
    if (element.innerHTML !== html) element.innerHTML = html;
  }

  // Current loaders validate the algorithm for each profile. An older freeze
  // may have used another model under the same profile name.
  function loadedModelName(row) {
    switch (row.profile_id) {
      case "v1": return "全市场多项逻辑回归（L2 正则，三分类）";
      case "v2": return row.strategy === "d25" ? "分行业 LightGBM 三分类" : "全市场 LightGBM 三分类";
      case "v3": return "全市场 LightGBM LambdaRank 排序（按交易日分组）";
      case "v5": return (row.strategy === "d25" ? "分行业" : "全市场") + " LSTM + TRA（三分类）";
      default: return "";
    }
  }

  function render(dom, state) {
    if (state.source === "gpt") {
      dom.listModel.hidden = false;
      dom.listModelTitle.textContent = "GPT 独立选股 · 当日原榜不提供本地模型概率";
      return;
    }
    const historical = Boolean(state.date);
    const profile = state.profile;
    const row = !historical && state.statusPayload?.model_overview?.find((item) =>
      item.profile_id === profile && item.strategy === state.strategy);
    const payload = state.payload;
    const payloadProfile = payload?.scoring_profile || payload?.input_versions?.scoring_profile;
    const matches = payload && payload.strategy === state.strategy && (!payloadProfile || payloadProfile === profile)
      && (historical ? payload.historical && payload.trade_date === state.date : !payload.historical);
    let snapshot = null;
    if (matches) {
      if (!historical && payload.status === "not_ready" && payload.draft?.freeze_version) {
        snapshot = { ...payload.draft, strategy: payload.strategy, prediction_target: payload.prediction_target };
      } else if (payload.freeze_version || payload.model_hash || payload.model_quality || payload.status === "ready") {
        snapshot = payload;
      }
    }
    dom.listModel.hidden = state.strategy === "long" || (!snapshot && (historical || !profile));
    if (dom.listModel.hidden) return;

    const quality = snapshot ? snapshot.model_quality : row?.loaded?.quality;
    const sameModel = Boolean(row?.loaded?.model_hash && (!snapshot || row.loaded.model_hash === snapshot.model_hash));
    const retained = snapshot?.head_availability?.status === "retained";
    const identified = snapshot ? (!historical || snapshot.model_hash) && payloadProfile : profile;
    const name = (state.strategy === "d25" ? "D25" : "Tomorrow") + (identified ? ` · ${identified.toUpperCase()}` : "");
    const role = historical ? "冻结时使用的模型" : retained ? "上次有效榜使用的模型"
      : snapshot && snapshot !== payload ? "本轮观察草稿使用的模型" : snapshot ? "本榜使用的模型"
        : row?.loaded ? "当前加载的模型" : "模型状态";
    const algorithm = sameModel ? loadedModelName(row) : "";
    dom.listModelTitle.textContent = [name, algorithm, role].filter(Boolean).join("｜");

    dom.listModelVerdict.textContent = quality ? calibrationSummary(quality.calibration) + validationSummary(quality, state.strategy)
      : historical ? "这条历史冻结没有记录模型质量。" : snapshot ? "本榜没有记录模型质量。"
        : row?.loaded ? "当前模型没有记录校准和验证依据。" : row ? "本档尚未加载模型。" : "暂未取得本档模型状态。";
    dom.listModelVerdict.classList.toggle("model-warn", !quality || quality.calibration?.method !== "fitted"
      || !hasComparison(quality) || quality.brier >= quality.baseline_brier);
    writeFacts(dom.modelFacts, qualityFacts(quality, state.strategy, identified));

    const reference = row?.expected_history_cutoff;
    let summary = `训练完成：${trainingTime(quality?.trained_at, reference)}　｜　训练资料截至：${shortDate(quality?.source_cutoff, reference)}`;
    const trainingLag = sameModel ? row.training_lag_sessions : null;
    if (trainingLag > 0) summary += `，比当时应有行情落后 ${trainingLag} 个交易日`;
    const notes = [];
    if (sameModel && row.lag_sessions > 0) notes.push(`比本地最新行情早 ${row.lag_sessions} 个交易日`);
    if (row?.local_history_cutoff && row.expected_history_cutoff > row.local_history_cutoff
      && !(trainingLag > 0 && row.training_expected_cutoff === row.expected_history_cutoff && quality?.source_cutoff === row.local_history_cutoff)) {
      notes.push("本地行情尚未更新到应有日期");
    }
    if (row?.restart_required) notes.push("已有新模型或磁盘状态已变，待重启核实");
    if (row?.latest_attempt?.status === "failed") notes.push("本档最近训练失败");
    if (row?.latest_attempt?.status === "cancelled") notes.push("本档最近训练已取消");
    dom.listModelTimes.textContent = summary + "。" + (notes.length ? notes.join("；") + "。" : "");
    dom.listModelTimes.classList.toggle("model-warn", trainingLag > 0 || notes.length > 0);
    writeFacts(dom.modelTimeFacts, timeFacts(quality, snapshot, row, sameModel));
  }

  window.TraderModelQuality = Object.freeze({ render });
})();
