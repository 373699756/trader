(function () {
  "use strict";

  const profiles = ["v1", "v2", "v3", "v5"];
  const strategies = ["tomorrow", "d25"];
  const noRows = [];
  const renderedOverviews = new WeakMap();
  const time = (value) => value ? window.TraderRender.formatDateTime(value) : "未记录";
  const escape = (value) => window.TraderRender.escapeHtml(String(value));
  const label = (strategy, profile) => `${strategy === "d25" ? "D25" : "Tomorrow"} · ${profile.toUpperCase()}`;
  const methods = {
    fitted: "没有调过",
    fixed_negative: "调过 · 原斜率为负",
    fixed_zero: "调过 · 原斜率为零",
    fixed_nonfinite: "调过 · 原斜率计算异常",
  };

  function validation(quality) {
    if (!quality?.coverage_complete || !Number.isInteger(quality.scored_rows) || quality.scored_rows < 1
      || !Number.isFinite(quality.brier) || !Number.isFinite(quality.baseline_brier)) return "资料不足";
    if (quality.brier < quality.baseline_brier) return "比只看历史达标率更准";
    if (quality.brier > quality.baseline_brier) return "不如只看历史达标率准";
    return "与只看历史达标率一样准";
  }

  function seats(quality) {
    if (!quality || !Number.isInteger(quality.hits) || !Number.isInteger(quality.seats)
      || !Number.isInteger(quality.unsettled) || quality.seats <= quality.unsettled) return "";
    const settled = quality.seats - quality.unsettled;
    return `${settled} 个已结算席位中 ${quality.hits} 个达标（${(100 * quality.hits / settled).toFixed(1)}%）`
      + (quality.unsettled ? `，另有 ${quality.unsettled} 席待结算` : "");
  }

  function sourceAge(row) {
    if (Number.isInteger(row?.lag_sessions) && row.lag_sessions > 0) return `早 ${row.lag_sessions} 个交易日`;
    return row?.lag_sessions === 0 ? "" : "新旧待核";
  }

  function attemptLabel(attempt) {
    if (!attempt) return "未记录";
    const status = { trained: "训练完成", reused: "复用已有模型", failed: "训练失败", cancelled: "训练取消" }[attempt.status];
    return `${time(attempt.finished_at)} · ${status || "状态未记录"} · 资料截至 ${attempt.source_cutoff || "未记录"}`
      + (attempt.reason ? `（${attempt.reason}）` : "");
  }

  function overviewRows(rows, selectedStrategy, selectedProfile) {
    return strategies.flatMap((strategy) => profiles.map((profile) => {
      const row = rows.find((item) => item.strategy === strategy && item.profile_id === profile);
      const quality = row?.loaded?.quality;
      const age = sourceAge(row);
      const method = methods[quality?.calibration?.method];
      const diagnostic = quality?.diagnostic_calibration?.method;
      const diagnosticNote = diagnostic && diagnostic !== "fitted" ? `验证用模型${methods[diagnostic]}` : "";
      const performance = quality ? `${strategy === "tomorrow" ? "验证用模型" : ""}预测${validation(quality)}` : "验证资料不足";
      const seatSummary = strategy === "tomorrow" ? seats(quality) : "";
      const selected = selectedStrategy === strategy && selectedProfile === profile ? " is-selected" : "";
      const warning = method && quality.calibration.method !== "fitted" ? " model-warn" : "";
      const attempt = row?.latest_attempt;
      const notes = [
        row?.restart_required ? "磁盘模型已变，待重启" : "",
        attempt?.status === "failed" ? `${attempt.source_cutoff || "最近"}资料训练失败` : "",
        attempt?.status === "cancelled" ? "最近训练已取消" : "",
      ].filter(Boolean);
      return `<details class="model-entry" data-head="${strategy}-${profile}"><summary><span class="model-row${selected}" role="row">
        <strong role="rowheader">${escape(label(strategy, profile))}</strong>
        <span role="cell" class="${warning}">${escape(method || (row?.loaded ? "未记录" : row ? "未加载" : "尚无状态"))}${diagnosticNote ? `<small class="model-warn model-diagnostic">${escape(diagnosticNote)}</small>` : ""}</span>
        <span role="cell">${escape(performance)}${seatSummary ? `<small class="model-seats">${escape(seatSummary)}</small>` : ""}</span>
        <span role="cell">${escape(quality?.source_cutoff || "未记录")}${quality && age ? ` <small class="model-warn">${escape(age)}</small>` : ""}</span>
        <span role="cell">${escape(time(quality?.trained_at))}${notes.map((note) => `<small class="model-warn model-note">${escape(note)}</small>`).join("")}</span>
      </span></summary><dl class="model-facts">${evidence(quality, strategy, row)}</dl></details>`;
    })).join("");
  }

  function describeCalibration(calibration) {
    if (!calibration) return "校准方式未记录";
    if (calibration.constant_scores) return `${methods[calibration.method] || "校准方式未记录"}。校准时所有股票原始分相同，无法区分哪只更可能达标`;
    if (calibration.method === "fixed_negative") return "训练后调过概率。校准时高分股票更少达标，看这档的概率请谨慎";
    if (calibration.method === "fixed_zero") return "训练后调过概率。校准时，分数高低未能区分哪些股票更容易达标";
    if (calibration.method === "fixed_nonfinite") return "训练后调过概率。原校准结果出现数值异常，程序已重新估算";
    return methods[calibration.method] ? "概率沿用原训练结果" : "校准方式未记录";
  }

  function calibrationFigures(calibration) {
    if (!calibration) return "未记录";
    const coefficient = (value) => Number.isFinite(value) ? String(Number(value.toPrecision(5))) : "非有限值";
    const slopes = `原始斜率 ${coefficient(calibration.raw_slope)}，实际斜率 ${coefficient(calibration.slope)}`;
    if (calibration.method === "fitted" || !Number.isInteger(calibration.rows) || !calibration.rows) return slopes;
    const rate = 100 * calibration.positive_rows / calibration.rows;
    return `${slopes}。校准期 ${calibration.rows.toLocaleString("zh-CN")} 条样本中 ${calibration.positive_rows.toLocaleString("zh-CN")} 条达标，调整后的平均预测概率与这个达标率一致（${rate.toFixed(2)}%）`;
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

  function evidence(quality, strategy, row, payload) {
    const diagnostic = quality?.diagnostic_calibration;
    const method = quality?.calibration;
    const facts = [
      ["资料截至", quality?.source_cutoff || "未记录"], ["已知达标结果截至", quality?.label_cutoff || "未记录"],
      ["训练完成", time(quality?.trained_at)],
      [payload ? "本榜模型校准" : "当前加载的模型校准", calibrationFigures(method)],
      ["独立验证日期", quality ? `${quality.validation_start} 至 ${quality.validation_end}` : "未记录"],
      ["可评分样本", Number.isInteger(quality?.scored_rows) ? `${quality.scored_rows.toLocaleString("zh-CN")} 条${quality.coverage_complete ? "" : "，日期覆盖不完整"}` : "未记录"],
    ];
    if (payload) facts.push(["生成本榜的服务首次采用", time(payload.model_adopted_at)]);
    if (diagnostic) facts.push(["验证用模型校准", calibrationFigures(diagnostic)]);
    facts.push([
      diagnostic ? "验证用模型预测误差" : "模型预测误差",
      Number.isFinite(quality?.brier) && Number.isFinite(quality?.baseline_brier)
        ? `模型 ${quality.brier.toFixed(5)}，给所有股票同一个历史达标率 ${quality.baseline_brier.toFixed(5)}（Brier，越小越准）`
        : "缺少同一批样本的对照数据",
    ]);
    if (strategy === "tomorrow") facts.push(["验证用模型选席", seats(quality) || "未记录"]);
    if (row) facts.push(["本档最新训练记录", attemptLabel(row.latest_attempt)]);
    return facts.map(([name, value]) => `<div><dt>${escape(name)}</dt><dd>${escape(value)}</dd></div>`).join("");
  }

  function render(els, state) {
    const historical = Boolean(state.date);
    els.modelOverviewButton.hidden = historical || state.strategy === "long";
    if (els.modelOverviewButton.hidden && els.modelDialog.open) els.modelDialog.close();
    if (state.strategy === "long") {
      els.listModel.hidden = true;
      return;
    }
    const rows = Array.isArray(state.statusPayload?.model_overview) ? state.statusPayload.model_overview : noRows;
    if (!historical) {
      const previous = renderedOverviews.get(els.modelRows);
      if (previous?.rows !== rows || previous.strategy !== state.strategy || previous.profile !== state.profile) {
        const html = overviewRows(rows, state.strategy, state.profile);
        if (html !== previous?.html) {
          const opened = new Set(Array.from(els.modelRows.querySelectorAll("details[open]"), (item) => item.dataset.head));
          els.modelRows.innerHTML = html;
          els.modelRows.querySelectorAll("details").forEach((item) => { item.open = opened.has(item.dataset.head); });
        }
        renderedOverviews.set(els.modelRows, { rows, strategy: state.strategy, profile: state.profile, html });
      }
      const dated = rows.find((row) => row.local_history_cutoff || row.expected_history_cutoff);
      const local = dated?.local_history_cutoff, expected = dated?.expected_history_cutoff;
      els.modelHistoryDate.textContent = local && expected
        ? `本地行情截至 ${local} · 应有资料截至 ${expected}${local < expected ? " · 行情资料落后" : ""}`
        : `本地行情截至 ${local || "待核"} · 应有资料截至 ${expected || "待核"}`;
    }
    const payload = state.payload;
    const profile = payload?.scoring_profile || payload?.input_versions?.scoring_profile;
    els.listModel.hidden = !payload || state.strategy !== payload.strategy || (profile && state.profile && profile !== state.profile)
      || (historical ? !payload.historical || payload.trade_date !== state.date : payload.historical === true);
    if (els.listModel.hidden) return;
    const quality = payload.model_quality;
    const retained = payload.head_availability?.status === "retained";
    const identifiedProfile = historical && !payload.model_hash ? null : profile;
    els.listModelTitle.textContent = `${identifiedProfile ? label(payload.strategy, identifiedProfile) : payload.strategy === "d25" ? "D25" : "Tomorrow"} · ${historical ? "冻结时使用的模型" : retained ? "上次有效榜使用的模型" : "本榜使用的模型"}`;
    const row = !historical && rows.find((item) => item.profile_id === profile && item.strategy === payload.strategy);
    const sameModel = row?.loaded?.model_hash && row.loaded.model_hash === payload.model_hash;
    const adjusted = quality?.calibration && quality.calibration.method !== "fitted";
    els.listModelVerdict.classList.toggle("model-warn", Boolean(adjusted || retained || (quality
      && (!quality.coverage_complete || !Number.isFinite(quality.brier) || !Number.isFinite(quality.baseline_brier)
        || quality.brier >= quality.baseline_brier))));
    els.listModelVerdict.textContent = quality
      ? `${describeCalibration(quality.calibration)}。${payload.strategy === "tomorrow" ? "验证用模型" : "本期"}概率预测${validation(quality)}。训练资料截至 ${quality.source_cutoff}。`
      : historical ? "这条历史冻结没有记录模型质量。" : payload.status === "not_ready" ? "等待本轮有效榜单。" : "本榜没有记录模型质量。";
    if (sameModel && row.lag_sessions > 0) {
      els.listModelVerdict.textContent += `比本地最新资料早 ${row.lag_sessions} 个交易日。`;
    }
    if (row?.latest_attempt?.status === "failed") {
      els.listModelVerdict.textContent += `本档最近训练失败（资料截至 ${row.latest_attempt.source_cutoff || "未记录"}）。`;
    }
    els.listModelTimes.textContent = `${retained ? "上次有效榜" : "本榜"}生成 ${time(payload.generated_at)} · 评分所用行情最晚 ${time(payload.quote_as_of)} · 预测 ${predictions(payload)}`;
    const facts = evidence(quality, payload.strategy, row, payload);
    if (els.modelFacts.innerHTML !== facts) els.modelFacts.innerHTML = facts;
  }

  window.TraderModelQuality = Object.freeze({ render });
})();
