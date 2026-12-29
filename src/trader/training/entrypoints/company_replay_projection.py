"""Public fields for offline company replay diagnostics."""

from __future__ import annotations

from collections import Counter

from trader.training.application.company_replay import (
    BlindReplayDay,
    CompanyReplayReport,
    FallbackPredictionReview,
    FallbackVerification,
    SettlementAudit,
)
from trader.training.application.freeze_selection_audit import FrozenCandidateReview, FrozenSelectionReview, QuoteTiming
from trader.training.domain.evaluation.company_replay import (
    CompanyReplaySeatMetrics,
    ReplayRankBand,
    ReplayStageCase,
    ReplayStageMetrics,
)
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS


def ProjectSettlementAudit(report: SettlementAudit) -> dict[str, object]:
    counts = Counter(item.reason for item in report.seats)
    return {
        "status": "settlement_audit_completed" if report.complete else "settlement_audit_partial",
        "production_authority": False,
        "quality_accepted": False,
        "terminal_holdout_opened": False,
        "source_identity": report.source_identity,
        "data_cutoff": report.data_cutoff.isoformat(),
        "checked_freezes": report.checked_freezes,
        "rejected": [
            {"profile": profile, "strategy": strategy.value, "trade_date": day.isoformat(), "reason": reason}
            for profile, strategy, day, reason in report.rejected
        ],
        "seat_count": len(report.seats),
        "pending": len(report.seats) - counts["settled"],
        "reason_counts": dict(counts),
        "seats": [
            {
                "profile": seat.profile,
                "strategy": seat.strategy.value,
                "trade_date": seat.trade_date.isoformat(),
                "code": seat.code,
                "prediction_dates": [day.isoformat() for day in seat.prediction_dates],
                "maturity_date": seat.maturity_date.isoformat() if seat.maturity_date else None,
                "calendar_dates": [day.isoformat() for day in seat.calendar_dates],
                "frozen_price": seat.frozen_price,
                "raw_close": seat.raw_close,
                "reason": seat.reason,
                "rank": seat.rank,
                "board": seat.board,
                "industry": seat.industry,
                "local_score": seat.local_score,
                "target_probability": seat.target_probability,
                "action": seat.action.value,
                "risk_codes": seat.risk_codes,
                "hit": seat.hit,
                "close_return_pct": seat.close_return_pct,
            }
            for seat in report.seats
        ],
    }


def ProjectCompanyReplayReport(report: CompanyReplayReport) -> dict[str, object]:
    metrics = report.metrics
    return {
        "status": report.status,
        "evidence_kind": report.evidence_kind,
        "profile": report.profile,
        "strategy": report.strategy.value if report.strategy is not None else None,
        "target_bps": report.target_bps,
        "failure_reasons": report.failure_reasons,
        "production_authority": False,
        "quality_accepted": False,
        "terminal_holdout_opened": False,
        "replays_sha256": report.replays_sha256,
        **({"plan_sha256": report.plan_sha256, "qualification_sha256": report.qualification_sha256}
           if report.plan_sha256 else {}),
        **({"outcomes_sha256": report.outcomes_sha256} if report.outcomes_sha256 else {}),
        "blind_days": [_blind_day(day) for day in report.blind_days],
        "input_audits": [
            {
                "trade_date": audit.trade_date.isoformat(),
                "profile": audit.profile,
                "strategy": audit.strategy.value,
                "failure_reasons": audit.failure_reasons,
                "commit_kind": audit.commit_kind,
                "prediction_dates": None if audit.prediction_dates is None else [day.isoformat() for day in audit.prediction_dates],
                "strict_close_gaps": audit.strict_close_gaps,
                "live_market_collection": (
                    "unverified" if audit.replay_quotes is None else
                    "blocked_by_provisional_quotes" if audit.replay_quotes.provisional_market_features else
                    "no_provisional_quotes"
                ),
                "committed_at": audit.committed_at.isoformat() if audit.committed_at else None,
                "freeze_hash": audit.freeze_hash,
                "record_hash": audit.record_hash,
                "replay_digest": audit.replay_digest,
                "replay_issue": audit.replay_issue,
                **({"fallback_check": _fallback(audit.fallback_check)} if audit.fallback_check else {}),
                "replay_quotes": None if audit.replay_quotes is None else {
                    "discovery_at": audit.replay_quotes.discovery_at.isoformat(),
                    "market": _timing(audit.replay_quotes.market),
                    "directed": _timing(audit.replay_quotes.directed),
                    "provisional_market_features": audit.replay_quotes.provisional_market_features,
                },
                "local_event_hash": audit.local_event_hash,
                "benchmark_sha256": audit.benchmark_sha256,
                "model_hash": audit.model_hash,
                "model_trained_at": audit.model_trained_at.isoformat() if audit.model_trained_at else None,
                "model_source_cutoff": audit.model_source_cutoff.isoformat() if audit.model_source_cutoff else None,
                "model_adopted_at": audit.model_adopted_at.isoformat() if audit.model_adopted_at else None,
                "model_generated_at": audit.model_generated_at.isoformat() if audit.model_generated_at else None,
                "model_quote_as_of": audit.model_quote_as_of.isoformat() if audit.model_quote_as_of else None,
                "missing_probabilities": audit.missing_probabilities,
                "model_evidence_gaps": audit.model_evidence_gaps,
                "observed_at": audit.observed_at.isoformat() if audit.observed_at is not None else None,
                "seats": audit.seats,
                "input_observed_at": audit.input_observed_at.isoformat() if audit.input_observed_at is not None else None,
                "population_count": audit.population_count,
                "rejected_count": audit.rejected_count,
                "population_hash": audit.population_hash,
                "features_after_close": audit.features_after_close,
                "quotes_after_close": audit.quotes_after_close,
                "selection": _selection(audit.selection) if audit.selection is not None else None,
            }
            for audit in report.input_audits
        ],
        "diagnostics": None if metrics is None else {
            "dates": tuple(day.isoformat() for day in metrics.trade_dates),
            "cost_scenarios_bps": SELECTION_COST_BPS,
            "baseline_rank_bands": [
                _rank_band(band) for band in metrics.baseline_rank_bands
            ] if report.evidence_kind == "point_in_time" and metrics.baseline_rank_bands else None,
            "baseline_stages": [
                {
                    "trade_date": stage.trade_date.isoformat(),
                    "stage": stage.stage,
                    "detail": stage.detail,
                    "count": stage.count,
                    "hits": stage.hits,
                    "unknown_targets": stage.unknown_targets,
                    "losses_at_least_five_percent": stage.losses_at_least_five_percent,
                    "unknown_close_returns": stage.unknown_close_returns,
                }
                for stage in metrics.baseline_stages
            ] if metrics.baseline_stages else None,
            "baseline_cases": [
                _baseline_case(stage, case) for stage in metrics.baseline_stages for case in stage.cases
            ] if report.evidence_kind == "point_in_time" and metrics.baseline_stages else None,
            "seats": [_seat_metrics(item) for item in metrics.seats],
            "paired_effects": [
                {
                    "comparison": item.comparison,
                    "seat_group": item.seat_group,
                    "paired_days": item.paired_days,
                    "mean_six_slot_net_excess_delta": item.mean_six_slot_net_excess_delta,
                    "selected_paired_days": item.selected_paired_days,
                    "mean_selected_net_excess_delta": item.mean_selected_net_excess_delta,
                }
                for item in metrics.effects
            ],
            "risk_gate_effects": [
                {
                    "comparison": item.comparison,
                    "newly_rejected_seats": item.newly_rejected_seats,
                    "known_profit_outcomes": item.known_profit_outcomes,
                    "profitable_at_20bp": item.profitable_at_20bp,
                    "known_risk_outcomes": item.known_risk_outcomes,
                    "severe_losses": item.severe_losses,
                    "reason_counts": dict(item.reason_counts),
                }
                for item in metrics.risk_effects
            ],
        },
    }


def _fallback(check: FallbackVerification) -> dict[str, object]:
    return {
        "status": "decisions_reproduced" if check.failure_reason is None else "unavailable",
        "failure_reason": check.failure_reason,
        "settlement_eligible": False,
        "current_company": check.current_company,
        "candidate_company": check.candidate_company,
        "prediction_dates": [day.isoformat() for day in check.prediction_dates] or None,
        **({"prediction_review": _predictions(check, check.prediction_review)} if check.prediction_review else {}),
        **_comparison(check),
    }


def _predictions(check: FallbackVerification, review: FallbackPredictionReview) -> dict[str, object]:
    result: dict[str, object] = {
        "locked_at": review.locked_at.isoformat(),
        "lock_sha256": review.lock_sha256,
        "source_identity": review.source_identity,
    }
    if review.source_identity is None:
        return result
    by_code = {row.code: row for row in review.predictions}
    groups = []
    for selection in check.selections:
        rows = [by_code[code] for code in selection.fixed]
        groups.append({
            "arm": selection.arm,
            "fixed_count": len(rows),
            "hits": sum(row.hit is True for row in rows),
            "unknown_hits": sum(row.hit is None for row in rows),
            "down_five": sum(row.down_five is True for row in rows),
            "unknown_changes": sum(row.close_return_pct is None for row in rows),
            "seats": [
                {"code": row.code, "rank": rank, "hit": row.hit, "close_return_pct": row.close_return_pct,
                 "down_five": row.down_five}
                for rank, row in enumerate(rows, 1)
            ],
        })
    result["groups"] = groups
    return result


def _blind_day(day: BlindReplayDay) -> dict[str, object]:
    return {
        "trade_date": day.trade_date.isoformat(),
        "signal_identity": day.signal_identity,
        "config_identity": day.config_identity,
        "model_identity": day.model_identity,
        "current_company": day.current_company,
        "current_published_at": day.current_published_at.isoformat(),
        "candidate_company": day.candidate_company,
        "candidate_published_at": day.candidate_published_at.isoformat(),
        "benchmark_count": day.benchmark_count,
        "benchmark_sha256": day.benchmark_sha256,
        **_comparison(day),
    }


def _comparison(day: BlindReplayDay | FallbackVerification) -> dict[str, object]:
    return {
        "selections": [
            {
                "arm": selection.arm,
                "fixed": selection.fixed,
                "executable": selection.executable,
                "rejections": [
                    {"code": item.code, "reasons": item.reasons} for item in selection.rejections
                ],
            }
            for selection in day.selections
        ],
        "changes": [
            {
                "arm": item.arm,
                "code": item.code,
                "before_rank": item.before_rank,
                "after_rank": item.after_rank,
                "before_action": item.before_action,
                "after_action": item.after_action,
                "before_reasons": item.before_reasons,
                "after_reasons": item.after_reasons,
            }
            for item in day.changes
        ],
    }


def _timing(timing: QuoteTiming) -> dict[str, object]:
    return {
        "source_before_close": timing.source_before_close,
        "source_at_close": timing.source_at_close,
        "source_after_close": timing.source_after_close,
        "receipt_unknown": timing.receipt_unknown,
        "received_after_close": timing.received_after_close,
        "close_source_received_late": timing.close_source_received_late,
        "received_before_source": timing.received_before_source,
        "received_after_input": timing.received_after_input,
        "first_receipt": timing.first_receipt.isoformat() if timing.first_receipt else None,
        "last_receipt": timing.last_receipt.isoformat() if timing.last_receipt else None,
    }


def _selection(selection: FrozenSelectionReview) -> dict[str, object]:
    return {
        "stage_counts": dict(selection.stage_counts),
        "rejection_reasons": dict(selection.rejection_reasons),
        "unscored_reasons": dict(selection.unscored_reasons),
        "action_counts": dict(selection.action_counts),
        "missing_pledge": selection.missing_pledge,
        "missing_unlock": selection.missing_unlock,
        "received_after_close": selection.received_after_close,
        "selected_quotes": _timing(selection.selected_quotes),
        "unselected_quotes": _timing(selection.unselected_quotes),
        "rankable": selection.rankable,
        "distinct_ranking_values": selection.distinct_ranking_values,
        "tied_outside": selection.tied_outside,
        "issues": selection.issues,
        **({"rows": [_candidate(row) for row in selection.rows]} if selection.rows else {}),
    }


def _candidate(row: FrozenCandidateReview) -> dict[str, object]:
    item, candidate, seat = row.observation, row.candidate, row.seat
    decision = item.decision
    risks = dict(item.structured_risk_values)
    return {
        "code": item.code,
        "board": item.board,
        "industry": item.industry,
        "stage": row.stage,
        "tied_for_seat": row.tied_for_seat,
        "disposition": item.disposition,
        "requested_for_refresh": item.requested_for_refresh,
        "filter_reasons": item.filter_reasons,
        "preselection_status": candidate.preselection_status if candidate else None,
        "full_population_scored": candidate.full_population_scored if candidate else None,
        "feature_observed_at": item.feature_observed_at.isoformat(),
        "quote_source": item.quote_source,
        "quote_source_time": item.quote_source_time.isoformat(),
        "data_version": item.data_version,
        "received_at": decision.received_at.isoformat() if decision else None,
        "price": decision.price if decision else None,
        "amount": decision.amount if decision else None,
        "local_score": decision.local_score if decision else None,
        "ranking_score": decision.ranking_score if decision else None,
        "target_probability": decision.target_probability if decision else None,
        "execution_gate": decision.execution_gate if decision else None,
        "skip_reason": decision.skip_reason if decision else None,
        "pledge_risk": risks["pledge_risk"],
        "unlock_risk": risks["unlock_risk"],
        "rank": seat.rank if seat else None,
        "action": seat.action.value if seat else None,
        "action_reason": seat.reason if seat else None,
    }


def _rank_band(band: ReplayRankBand) -> dict[str, object]:
    return {
        "trade_date": band.trade_date.isoformat(),
        "group": band.group,
        "count": band.count,
        "fixed": band.fixed,
        "executable": band.executable,
        "known_targets": band.known_targets,
        "hits": band.hits,
        "expected_hits": band.expected_hits,
        "known_closes": band.known_closes,
        "losses_at_least_five_percent": band.losses_at_least_five_percent,
        "mean_close_return_pct": band.mean_close_return_pct,
        "known_entries": band.known_entries,
        "untradable_entries": band.untradable_entries,
        "known_mae": band.known_mae,
        "worst_known_mae_pct": band.worst_known_mae_pct,
        "known_risk_outcomes": band.known_risk_outcomes,
        "severe_losses": band.severe_losses,
        "mean_net_excess_returns": band.mean_net_excess_returns,
    }


def _baseline_case(stage: ReplayStageMetrics, case: ReplayStageCase) -> dict[str, object]:
    signal = case.signal
    return {
        "trade_date": stage.trade_date.isoformat(),
        "code": signal.code,
        "kind": "selected_close_loss" if signal.stage == "fixed" else "missed_hit",
        "stage": signal.stage,
        "detail": signal.detail,
        "filter_reasons": signal.filter_reasons,
        "skip_reason": signal.skip_reason,
        "action_reason": signal.action_reason,
        "board": signal.board,
        "industry": signal.industry,
        "rank_before_board": signal.rank_before_board,
        "rank": signal.rank,
        "tied_for_seat": signal.tied_for_seat,
        "local_score": signal.local_score,
        "ranking_score": signal.ranking_score,
        "target_probability": signal.target_probability,
        "hit": case.hit,
        "close_return_pct": case.close_return_pct,
        "entry_tradable": case.entry_tradable,
    }


def _seat_metrics(item: CompanyReplaySeatMetrics) -> dict[str, object]:
    return {
        "arm": item.arm,
        "seat_group": item.seat_group,
        "seats": item.seats,
        "empty_slots": item.empty_slots,
        "empty_days": item.empty_days,
        "known_targets": item.known_targets,
        "hits": item.hits,
        "known_risk_outcomes": item.known_risk_outcomes,
        "severe_losses": item.severe_losses,
        "known_entries": item.known_entries,
        "untradable_entries": item.untradable_entries,
        "known_exits": item.known_exits,
        "untradable_exits": item.untradable_exits,
        "known_return_days": item.known_return_days,
        "unknown_return_days": item.unknown_return_days,
        "selected_return_count": item.selected_return_count,
        "mean_six_slot_net_excess_returns": item.mean_six_slot_net_excess_returns,
        "mean_selected_net_excess_returns": item.mean_selected_net_excess_returns,
        "maximum_drawdowns": item.maximum_drawdowns,
        "turnover_pairs": item.turnover_pairs,
        "turnover": item.turnover,
    }


__all__ = ["ProjectCompanyReplayReport", "ProjectSettlementAudit"]
