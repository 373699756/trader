(function () {
  "use strict";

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
      long_review: item.long_review || null,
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
        downside_probability: scores.downside_probability,
        neutral_probability: scores.neutral_probability,
      },
      risks: Array.isArray(item.risk_details) && item.risk_details.length > 0
        ? item.risk_details
        : (item.risk_codes || []).map((risk_code) => ({ risk_code })),
    };
  }

  function applyLiveQuote(item, quote) {
    if (!quote) return item;
    const anchor = Number(item.anchor_price);
    const current = Number(quote.price);
    const anchorToNow = Number.isFinite(anchor) && anchor > 0 && Number.isFinite(current)
      ? ((current / anchor) - 1) * 100 : null;
    return {
      ...item,
      ...quote,
      ...(quote.at_upper_limit ? { action: "observe", tier: "watch", action_reason: "upper_price_limit" } : {}),
      quote_status: quote.quote_status || quote.status || item.quote_status,
      anchor_to_now_pct: anchorToNow,
    };
  }

  window.TraderFreezePayload = Object.freeze({ normalizeFreezePayload, applyLiveQuote });
})();
