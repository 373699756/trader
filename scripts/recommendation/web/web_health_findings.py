"""Check individual samples, consecutive observations and freeze consistency without I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from scripts.recommendation.web.web_health_contract import (
    InputQualitySnapshot,
    PipelineSnapshot,
    ProjectionSnapshot,
    WebSample,
)

SHORT_STRATEGIES = ("tomorrow", "d25")
_SCORING_PHASES = frozenset({"before_close"})
_MONITORED_PIPELINE_COUNTS = (
    "issuer_eligible_population",
    "input_ready_population",
    "dynamic_filter_eligible",
    "strategy_history_eligible",
    "model_input_eligible",
    "scoring_input_eligible",
    "scoring_input_count",
    "requested_candidates",
    "candidate_features",
    "candidate_quote_eligible",
    "security_master",
    "history",
    "full_scored",
)
_QUOTE_MAX_AGE_SECONDS = 30.0
_EvidenceValue = str | int | float | bool | None


@dataclass(frozen=True)
class Finding:
    severity: Literal["warning", "error"]
    code: str
    strategy: str | None
    first_sample: int
    last_sample: int
    occurrences: int
    message: str
    evidence: Mapping[str, _EvidenceValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "evidence", MappingProxyType(dict(self.evidence)))


def AnalyzeSamples(
    samples: Sequence[WebSample],
    *,
    strategies: tuple[str, ...] = SHORT_STRATEGIES,
    consecutive_zero_threshold: int = 3,
) -> tuple[Finding, ...]:
    if consecutive_zero_threshold < 1:
        raise ValueError("consecutive zero threshold must be positive")
    findings: list[Finding] = []
    for sample in samples:
        findings.extend(_sample_findings(sample, strategies))
    findings.extend(_regression_findings(samples, strategies))
    findings.extend(_persistent_zero_findings(samples, strategies, consecutive_zero_threshold))
    return _coalesce_findings(findings)


def _sample_findings(sample: WebSample, strategies: tuple[str, ...]) -> list[Finding]:
    findings = [
        _finding(
            "error",
            "http_fetch_failed",
            sample,
            None,
            "Web diagnostic endpoint could not be read",
            {"endpoint": issue.endpoint, "error_code": issue.error_code},
        )
        for issue in sample.fetch_issues
    ]
    status = sample.status
    if status is None:
        return findings
    long_current = sample.freezes.get("long")
    if long_current is not None and long_current.status != "ready":
        findings.append(
            _finding(
                "warning",
                "long_projection_unavailable",
                sample,
                "long",
                "Long current projection is unavailable independently of short-strategy model readiness",
                {"status": long_current.status, "item_count": long_current.item_count},
            )
        )
    if not status.runtime_started or status.runtime_status != "running":
        findings.append(_finding("error", "runtime_not_running", sample, None, "runtime is not reported as running"))
    findings.extend(_observer_findings(sample, status.degraded_reasons))
    findings.extend(_input_findings(sample, status.degraded_reasons))
    if not status.runtime_version:
        findings.append(
            _finding("error", "runtime_identity_missing", sample, None, "status runtime identity is missing")
        )
    if status.phase in _SCORING_PHASES and (
        status.market_feature_rows is None or status.candidate_quote_entries is None
    ):
        findings.append(
            _finding(
                "error",
                "market_telemetry_missing",
                sample,
                None,
                "status lacks recommendation market-cache telemetry during a scoring phase",
            )
        )
    if status.phase in _SCORING_PHASES and (status.candidate_quote_entries or 0) > 0:
        candidate_age = status.candidate_quote_age
        age_limit = _QUOTE_MAX_AGE_SECONDS
        if candidate_age.p95_seconds is None:
            findings.append(
                _finding(
                    "error",
                    "candidate_quote_age_missing",
                    sample,
                    None,
                    "candidate quote cache is populated but its age telemetry is missing",
                )
            )
        elif candidate_age.p95_seconds > age_limit:
            findings.append(
                _finding(
                    "error",
                    "candidate_quotes_stale",
                    sample,
                    None,
                    "most candidate quotes exceeded the scoring-phase freshness limit",
                    {
                        "p50_seconds": candidate_age.p50_seconds,
                        "p95_seconds": candidate_age.p95_seconds,
                        "maximum_seconds": candidate_age.maximum_seconds,
                        "sample_count": candidate_age.sample_count,
                        "limit_seconds": age_limit,
                    },
                )
            )
    if status.company_research.state is None:
        findings.append(
            _finding(
                "error",
                "company_research_telemetry_missing",
                sample,
                None,
                "status lacks the bounded company-research runtime projection",
            )
        )
    findings.extend(_scoring_starvation_findings(sample, strategies))
    for strategy in strategies:
        strategy_status = status.strategies.get(strategy)
        freeze = sample.freezes.get(strategy)
        if freeze is not None:
            findings.extend(
                _freeze_contract_findings(
                    sample,
                    strategy,
                    strategy_status,
                    freeze,
                )
            )
            if freeze.pipeline is not None:
                audit = freeze.pipeline.committed_audit
                if audit.invalid_fields:
                    findings.append(
                        _finding(
                            "error",
                            "committed_pipeline_audit_invalid",
                            sample,
                            strategy,
                            "committed stage audit violates order, population or batch continuity",
                            {"fields": ",".join(audit.invalid_fields)},
                        )
                    )
        quality = status.input_quality.get(strategy)
        if quality is not None:
            if quality.status is None or quality.trade_date is None or quality.primary_blocker is None:
                findings.append(
                    _finding(
                        "error",
                        "input_quality_shape_invalid",
                        sample,
                        strategy,
                        "input quality lacks status, trade date, or primary blocker",
                    )
                )
            findings.extend(_pipeline_consistency_findings(sample, strategy, quality.pipeline))
            findings.extend(_history_gate_findings(sample, strategy, quality))
            findings.extend(_market_population_findings(sample, strategy, quality))
            findings.extend(_market_liquidity_history_findings(sample, strategy, quality))
            findings.extend(_model_input_findings(sample, strategy, quality))
            findings.extend(_model_industry_reference_findings(sample, strategy, quality))
            findings.extend(_scoring_output_findings(sample, strategy, quality, freeze))
        elif freeze is not None and freeze.pipeline is not None:
            findings.extend(_pipeline_consistency_findings(sample, strategy, freeze.pipeline))
    return findings


def _input_findings(sample: WebSample, degraded_reasons: tuple[str, ...]) -> list[Finding]:
    codes = frozenset({
        "market_health_unavailable", "history_inputs_unavailable", "reference_inputs_unavailable",
        "company_exclusions_unavailable", "company_not_loaded", "company_population_unavailable",
        "company_preload_cancelled", "company_preload_deadline", "company_preload_capacity",
        "company_publication_changed", "company_snapshot_unavailable",
        "history_publication_observation_failed", "reference_publication_observation_failed",
        "company_publication_observation_failed",
    })
    return [
        _finding(
            "warning" if reason == "company_not_loaded" else "error",
            f"local_inputs_unavailable:{reason}", sample, None,
            "local recommendation inputs or their publication checks are unavailable", {"error_code": reason},
        )
        for reason in degraded_reasons
        if reason in codes or reason.startswith("company_snapshot:")
    ]


def _observer_findings(sample: WebSample, degraded_reasons: tuple[str, ...]) -> list[Finding]:
    return [
        _finding(
            "error",
            "research_observer_failed",
            sample,
            None,
            "the committed-freeze research observer failed",
            {"error_code": reason.partition(":")[2]},
        )
        for reason in degraded_reasons
        if reason.startswith("observer:") and reason.partition(":")[2]
    ]


def _market_population_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
) -> list[Finding]:
    stale_count = quality.population_filter_reason_counts.get("stale_quote", 0)
    if quality.primary_blocker != "market_population_stale" or stale_count <= 0:
        return []
    return [
        _finding(
            "error",
            "market_population_stale",
            sample,
            strategy,
            "stale full-market quotes blocked candidate discovery before model scoring",
            {
                "population_count": quality.population_count,
                "stale_quote_count": stale_count,
            },
        )
    ]


def _market_liquidity_history_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
) -> list[Finding]:
    missing_count = quality.population_filter_reason_counts.get("missing_liquidity_history", 0)
    if quality.primary_blocker != "market_liquidity_history_unavailable" or missing_count <= 0:
        return []
    return [
        _finding(
            "error",
            "market_liquidity_history_unavailable",
            sample,
            strategy,
            "full-market liquidity history was unavailable before candidate discovery",
            {
                "population_count": quality.population_count,
                "missing_liquidity_history_count": missing_count,
            },
        )
    ]


def _model_input_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
) -> list[Finding]:
    history_eligible = quality.pipeline.count("strategy_history_eligible") or 0
    model_eligible = quality.pipeline.count("model_input_eligible")
    if history_eligible <= 0 or model_eligible != 0:
        return []
    model_stage = quality.pipeline.stage("model_filter")
    if (
        model_stage is not None
        and model_stage.input_count == 0
        and quality.primary_blocker
        not in {
            "model_input_unavailable",
            "production_model_features_missing",
        }
    ):
        return []  # Upstream quote/history preparation did not hand any rows to the model.
    return [
        _finding(
            "error",
            "model_input_unavailable",
            sample,
            strategy,
            "strategy-history-qualified rows did not satisfy the active model input contract",
            {
                "strategy_history_eligible": history_eligible,
                "model_input_eligible": model_eligible,
            },
        )
    ]


def _model_industry_reference_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
) -> list[Finding]:
    status = sample.status
    if status is None:
        return []
    source = status.model_industry_source
    history_eligible = quality.pipeline.count("strategy_history_eligible") or 0
    if (
        quality.primary_blocker != "model_input_unavailable"
        or history_eligible <= 0
        or quality.pipeline.count("model_input_eligible") != 0
        or source.snapshot_rows != 0
    ):
        return []
    return [
        _finding(
            "error",
            "model_industry_reference_unavailable",
            sample,
            strategy,
            "the current CSRC industry reference is empty, so industry-aware model inputs cannot be built",
            {
                "snapshot_rows": source.snapshot_rows,
                "error_count": source.error_count,
                "timeout_count": source.timeout_count,
                "last_error_code": source.last_error_code,
            },
        )
    ]


def _scoring_output_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
    freeze: ProjectionSnapshot | None,
) -> list[Finding]:
    candidate_features = quality.pipeline.count("candidate_features") or 0
    full_scored = quality.pipeline.count("full_scored")
    if quality.status == "ready" and (quality.pipeline.count("model_passed") or 0) > 0 and full_scored == 0:
        return [
            _finding(
                "error",
                "scored_candidates_missing",
                sample,
                strategy,
                "strategy reported ready without any scored candidate despite populated candidate features",
                {"candidate_features": candidate_features, "full_scored": full_scored},
            )
        ]
    if full_scored is None or full_scored <= 0:
        return []
    findings: list[Finding] = []
    if quality.highest_final_score is None:
        findings.append(
            _finding(
                "error",
                "highest_final_score_missing",
                sample,
                strategy,
                "input quality omitted the highest final score despite scored candidates",
                {"field": "input_quality", "full_scored": full_scored},
            )
        )
    if freeze is not None and freeze.status == "ready" and freeze.maximum_final_score is None:
        findings.append(
            _finding(
                "error",
                "highest_final_score_missing",
                sample,
                strategy,
                "ready freeze omitted the maximum final score despite scored candidates",
                {"field": "current", "full_scored": full_scored},
            )
        )
    score_values = tuple(
        score
        for score in (
            quality.highest_final_score,
            freeze.maximum_final_score if freeze is not None else None,
            freeze.highest_top_score if freeze is not None else None,
        )
        if score is not None
    )
    if score_values and min(score_values) <= 0.0:
        findings.append(
            _finding(
                "error",
                "highest_final_score_non_positive",
                sample,
                strategy,
                "scored candidates exist but a published highest final score is not positive",
                {
                    "highest_final_score": quality.highest_final_score,
                    "freeze_maximum_final_score": freeze.maximum_final_score if freeze is not None else None,
                    "top_score": freeze.highest_top_score if freeze is not None else None,
                    "full_scored": full_scored,
                },
            )
        )
    if freeze is not None and freeze.status == "ready":
        if not freeze.top_score_count:
            findings.append(
                _finding(
                    "error",
                    "scored_top_scores_missing",
                    sample,
                    strategy,
                    "ready freeze omitted top score rows despite scored candidates",
                    {"full_scored": full_scored, "evaluated_count": freeze.coverage.evaluated_count},
                )
            )
        elif freeze.top_score_count is not None and freeze.highest_top_score is None:
            findings.append(
                _finding(
                    "error",
                    "top_score_value_invalid",
                    sample,
                    strategy,
                    "ready freeze top score rows lack a valid final score",
                    {"top_score_count": freeze.top_score_count},
                )
            )
    return findings


def _scoring_starvation_findings(sample: WebSample, strategies: tuple[str, ...]) -> list[Finding]:
    status = sample.status
    if status is None:
        return []
    supersession_counts: dict[str, int] = {}
    checkpoint_miss_counts: dict[str, int] = {}
    for issue in status.recent_errors:
        if issue.strategy not in strategies or issue.count is None:
            continue
        if issue.code in {"refresh:input_superseded", "freeze:input_superseded"}:
            supersession_counts[issue.strategy] = supersession_counts.get(issue.strategy, 0) + issue.count
        elif issue.code == "checkpoint:no_eligible_freeze":
            checkpoint_miss_counts[issue.strategy] = checkpoint_miss_counts.get(issue.strategy, 0) + issue.count
    return [
        _finding(
            "error",
            "scoring_input_supersession_starvation",
            sample,
            strategy,
            "repeated input supersession prevented a scored current before its checkpoint",
            {
                "supersession_count": supersession_count,
                "checkpoint_miss_count": checkpoint_miss_counts[strategy],
            },
        )
        for strategy, supersession_count in supersession_counts.items()
        if supersession_count >= 3 and checkpoint_miss_counts.get(strategy, 0) > 0
    ]


def _history_gate_findings(
    sample: WebSample,
    strategy: str,
    quality: InputQualitySnapshot,
) -> list[Finding]:
    if quality.primary_blocker != "history_coverage_incomplete" or (quality.pipeline.count("full_scored") or 0) == 0:
        return []
    return [
        _finding(
            "error",
            "global_history_gate_blocked_eligible_candidates",
            sample,
            strategy,
            "a legacy batch history gate blocked candidates that already had valid scores",
            {
                "full_scored": quality.pipeline.count("full_scored"),
                "history": quality.pipeline.count("history"),
                "requested": quality.pipeline.count("requested_candidates"),
            },
        )
    ]


def _freeze_contract_findings(
    sample: WebSample,
    strategy: str,
    strategy_status: ProjectionSnapshot | None,
    freeze: ProjectionSnapshot,
) -> list[Finding]:
    findings: list[Finding] = []
    comparisons = (
        ()
        if strategy_status is None
        else (
            ("status", "status", strategy_status.status, freeze.status),
            ("trade_date", "trade_date", strategy_status.trade_date, freeze.trade_date),
            (
                "projection",
                "projection_version",
                strategy_status.projection_version,
                freeze.projection_version,
            ),
            (
                "candidate_count",
                "candidate_count",
                strategy_status.coverage.candidate_count,
                freeze.coverage.candidate_count,
            ),
            (
                "evaluated_count",
                "evaluated_count",
                strategy_status.coverage.evaluated_count,
                freeze.coverage.evaluated_count,
            ),
            (
                "selected_count",
                "selected_count",
                strategy_status.coverage.selected_count,
                freeze.coverage.selected_count,
            ),
        )
    )
    for code_field, evidence_field, status_value, freeze_value in comparisons:
        if (
            code_field == "projection" and strategy_status is not None
            and _private_draft_projection(strategy_status, freeze)
        ):
            continue
        if status_value != freeze_value:
            findings.append(
                _finding(
                    "warning" if code_field == "projection" else "error",
                    f"status_current_{code_field}_mismatch",
                    sample,
                    strategy,
                    "status and current freeze identities disagree",
                    {"field": evidence_field},
                )
            )
    if strategy_status is None:
        findings.append(
            _finding(
                "error",
                "status_strategy_missing",
                sample,
                strategy,
                "status lacks the requested strategy projection",
            )
        )
    if freeze.strategy != strategy:
        findings.append(
            _finding("error", "current_strategy_mismatch", sample, strategy, "current freeze strategy is incorrect")
        )
    selected_count = freeze.coverage.selected_count
    if selected_count is None or freeze.item_count is None or freeze.selected_item_count is None:
        findings.append(
            _finding(
                "error",
                "current_projection_shape_invalid",
                sample,
                strategy,
                "current freeze coverage or item collection is invalid",
            )
        )
    if (
        selected_count is not None
        and freeze.selected_item_count is not None
        and selected_count != freeze.selected_item_count
    ):
        findings.append(
            _finding(
                "error",
                "coverage_item_count_mismatch",
                sample,
                strategy,
                "current freeze selected count does not match selected display rows",
                {
                    "selected_count": selected_count,
                    "item_count": freeze.item_count,
                    "selected_item_count": freeze.selected_item_count,
                },
            )
        )
    if freeze.status == "ready" and selected_count == 0 and freeze.frozen is not True and not freeze.empty_reason:
        findings.append(
            _finding(
                "error",
                "legal_empty_diagnostics_missing",
                sample,
                strategy,
                "ready freeze with zero selected items lacks a legal-empty explanation",
            )
        )
    if freeze.empty_reason == "no_positive_net_utility" and freeze.coverage.evaluated_count == 0:
        findings.append(
            _finding(
                "warning" if freeze.frozen is True else "error",
                "no_positive_net_utility_without_scored_candidates",
                sample,
                strategy,
                (
                    "formal freeze retains a non-positive-utility claim without any scored candidate"
                    if freeze.frozen is True
                    else "freeze claims non-positive model utility without any scored candidate"
                ),
                {"evaluated_count": freeze.coverage.evaluated_count, "frozen": freeze.frozen},
            )
        )
    if freeze.degraded_reasons:
        findings.append(
            _finding(
                "warning",
                "snapshot_quality_degraded",
                sample,
                strategy,
                "current freeze retains controlled snapshot-quality degradation",
                {"reason_count": len(freeze.degraded_reasons), "frozen": freeze.frozen},
            )
        )
    return findings


def _pipeline_consistency_findings(
    sample: WebSample,
    strategy: str,
    pipeline: PipelineSnapshot,
) -> list[Finding]:
    if pipeline.invalid_fields:
        return [
            _finding(
                "error",
                "pipeline_count_invalid",
                sample,
                strategy,
                "recommendation pipeline contains non-integer or negative counts",
                {"fields": ",".join(pipeline.invalid_fields)},
            )
        ]
    requested = pipeline.count("requested_candidates") or 0
    candidates = pipeline.count("candidate_features") or 0
    full_scored = pipeline.count("full_scored") or 0
    selected = (pipeline.count("selected_executable") or 0) + (pipeline.count("selected_observe") or 0)
    filtered = (
        (pipeline.count("filter_pass") or 0)
        + (pipeline.count("filter_observe") or 0)
        + (pipeline.count("filter_reject") or 0)
    )
    dynamic_filter = pipeline.stage("dynamic_filter")
    inconsistent = {
        "candidate_features": candidates > requested,
        "security_master": (pipeline.count("security_master") or 0) > requested,
        "history": (pipeline.count("history") or 0) > requested,
        "filter_total": filtered > (dynamic_filter.input_count or 0) if dynamic_filter else False,
        "full_scored": full_scored > candidates,
        "selected_total": selected > full_scored,
    }
    fields = tuple(name for name, failed in inconsistent.items() if failed)
    if not fields:
        return []
    return [
        _finding(
            "error",
            "pipeline_count_inconsistent",
            sample,
            strategy,
            "recommendation pipeline stages violate their count bounds",
            {"fields": ",".join(fields)},
        )
    ]


def _regression_findings(samples: Sequence[WebSample], strategies: tuple[str, ...]) -> list[Finding]:
    findings: list[Finding] = []
    for previous, current in zip(samples, samples[1:], strict=False):
        if _runtime_restarted(previous, current):
            findings.append(
                _finding(
                    "warning",
                    "runtime_restart_observed",
                    current,
                    None,
                    "event sequence regressed; cross-sample funnel comparisons were reset",
                )
            )
            continue
        previous_status = previous.status
        current_status = current.status
        if previous_status is not None and current_status is not None:
            before = previous_status.history_health.error_count
            after = current_status.history_health.error_count
            if before is not None and after is not None and after > before:
                findings.append(
                    _finding(
                        "warning",
                        "history_archive_errors_increased",
                        current,
                        None,
                        "published history archive error counter increased while sampling",
                        {"previous": before, "current": after, "delta": after - before},
                    )
                )
        for strategy in strategies:
            previous_quality = previous.strategy_quality(strategy)
            current_quality = current.strategy_quality(strategy)
            if (
                previous_quality is not None
                and current_quality is None
                and _strategy_expected_to_score(current, strategy)
            ):
                findings.append(
                    _finding(
                        "error",
                        "input_quality_disappeared",
                        current,
                        strategy,
                        "strategy input quality disappeared without a runtime restart",
                    )
                )
                continue
            if current_quality is None or previous_quality is None:
                continue
            if not _strategy_expected_to_score(current, strategy):
                continue
            if previous_quality.trade_date != current_quality.trade_date:
                continue
            previous_counts = dict(previous_quality.pipeline.monitored_counts())
            for name, after in current_quality.pipeline.monitored_counts():
                before = previous_counts[name]
                if before is not None and before > 0 and after == 0:
                    findings.append(
                        _finding(
                            "error",
                            "pipeline_regressed_to_zero",
                            current,
                            strategy,
                            "a populated recommendation-pipeline stage regressed to zero",
                            {"field": name, "previous": before},
                        )
                    )
    return findings


def _persistent_zero_findings(
    samples: Sequence[WebSample],
    strategies: tuple[str, ...],
    threshold: int,
) -> list[Finding]:
    findings: list[Finding] = []
    for strategy in strategies:
        missing_quality = [
            sample
            for sample in samples
            if _strategy_expected_to_score(sample, strategy)
            and _candidate_quote_entries(sample) > 0
            and sample.strategy_quality(strategy) is None
        ]
        run = _longest_consecutive_run(missing_quality)
        if len(run) >= threshold:
            findings.append(
                _run_finding(
                    "input_quality_persistently_missing",
                    strategy,
                    run,
                    "strategy input quality stayed missing while candidate quotes were available",
                )
            )
        for field_name in _MONITORED_PIPELINE_COUNTS:
            zero_samples = [sample for sample in samples if _eligible_zero(sample, strategy, field_name)]
            run = _longest_consecutive_run(zero_samples)
            if len(run) < threshold:
                continue
            findings.append(
                _run_finding(
                    f"pipeline_{field_name}_persistently_zero",
                    strategy,
                    run,
                    "recommendation-pipeline stage stayed zero despite populated upstream inputs",
                    {"field": field_name},
                )
            )
    return findings


def _eligible_zero(sample: WebSample, strategy: str, field_name: str) -> bool:
    quality = sample.strategy_quality(strategy)
    if not _strategy_expected_to_score(sample, strategy) or quality is None:
        return False
    pipeline = quality.pipeline
    counts = dict(pipeline.monitored_counts())
    if counts[field_name] != 0 or (field_name == "full_scored" and quality.status == "business_empty"):
        return False
    upstream_fields = {
        "input_ready_population": "issuer_eligible_population",
        "dynamic_filter_eligible": "input_ready_population",
        "strategy_history_eligible": "dynamic_filter_eligible",
        "model_input_eligible": "strategy_history_eligible",
        "scoring_input_eligible": "model_input_eligible",
        "scoring_input_count": "scoring_input_eligible",
        "requested_candidates": "scoring_input_count",
        "candidate_quote_eligible": "candidate_features",
    }
    if field_name == "issuer_eligible_population":
        return _market_feature_rows(sample) > 0
    if upstream_field := upstream_fields.get(field_name):
        return (counts.get(upstream_field) or 0) > 0
    if field_name == "full_scored":
        return (pipeline.count("model_passed") or 0) > 0
    requested = pipeline.count("requested_candidates") or 0
    candidate_features = pipeline.count("candidate_features") or 0
    if field_name == "candidate_features":
        return requested > 0 and _candidate_quote_entries(sample) > 0
    return candidate_features > 0


def _strategy_expected_to_score(sample: WebSample, strategy: str) -> bool:
    status = sample.status
    if status is None or not status.runtime_started:
        return False
    phase = status.phase
    if phase not in _SCORING_PHASES:
        return False
    return strategy in SHORT_STRATEGIES


def _candidate_quote_entries(sample: WebSample) -> int:
    if sample.status is None:
        return 0
    return sample.status.candidate_quote_entries or 0


def _market_feature_rows(sample: WebSample) -> int:
    if sample.status is None:
        return 0
    return sample.status.market_feature_rows or 0


def _runtime_restarted(previous: WebSample, current: WebSample) -> bool:
    previous_sequence = previous.status.event_sequence if previous.status is not None else None
    current_sequence = current.status.event_sequence if current.status is not None else None
    return previous_sequence is not None and current_sequence is not None and current_sequence < previous_sequence


def _longest_consecutive_run(samples: Sequence[WebSample]) -> tuple[WebSample, ...]:
    best: tuple[WebSample, ...] = ()
    current: list[WebSample] = []
    for sample in samples:
        if current and (
            sample.sample_number != current[-1].sample_number + 1 or _runtime_restarted(current[-1], sample)
        ):
            if len(current) > len(best):
                best = tuple(current)
            current = []
        current.append(sample)
    if len(current) > len(best):
        best = tuple(current)
    return best


def _finding(
    severity: Literal["warning", "error"],
    code: str,
    sample: WebSample,
    strategy: str | None,
    message: str,
    evidence: Mapping[str, _EvidenceValue] | None = None,
) -> Finding:
    return Finding(severity, code, strategy, sample.sample_number, sample.sample_number, 1, message, evidence or {})


def _run_finding(
    code: str,
    strategy: str,
    run: Sequence[WebSample],
    message: str,
    evidence: Mapping[str, _EvidenceValue] | None = None,
) -> Finding:
    return Finding(
        "error",
        code,
        strategy,
        run[0].sample_number,
        run[-1].sample_number,
        len(run),
        message,
        evidence or {},
    )


def _coalesce_findings(findings: Sequence[Finding]) -> tuple[Finding, ...]:
    grouped: dict[tuple[str, str | None, str], Finding] = {}
    for finding in findings:
        discriminator = _text(finding.evidence.get("field")) or _text(finding.evidence.get("endpoint")) or ""
        key = finding.code, finding.strategy, discriminator
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = finding
            continue
        grouped[key] = Finding(
            "error" if "error" in {existing.severity, finding.severity} else "warning",
            finding.code,
            finding.strategy,
            min(existing.first_sample, finding.first_sample),
            max(existing.last_sample, finding.last_sample),
            existing.occurrences + finding.occurrences,
            finding.message,
            finding.evidence,
        )
    return tuple(
        sorted(
            grouped.values(),
            key=lambda item: (
                0 if item.severity == "error" else 1,
                item.strategy or "",
                item.code,
                item.first_sample,
            ),
        )
    )


def _private_draft_projection(status: ProjectionSnapshot, current: ProjectionSnapshot) -> bool:
    if not (
        status.status == current.status == "not_ready"
        and status.freeze_identity_known and current.freeze_identity_known
        and status.freeze_version is None and current.freeze_version is None
        and status.projection_version is None
        and status.frozen is False and current.frozen is False
        and current.item_count == 0
    ):
        return False
    projection = current.projection_version
    draft = current.draft_version
    if projection is None or draft is None:
        return False
    if projection == draft:
        return True
    prefix = f"{draft}+industry:"
    suffix = projection[len(prefix):]
    return projection.startswith(prefix) and len(suffix) == 16 and all(char in "0123456789abcdef" for char in suffix)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
