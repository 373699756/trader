"""Public fields for offline company replay diagnostics."""

from __future__ import annotations

from trader.training.application.company_replay import CompanyReplayReport
from trader.training.application.freeze_selection_audit import FrozenCandidateReview, FrozenSelectionReview
from trader.training.domain.evaluation.company_replay import CompanyReplaySeatMetrics
from trader.training.domain.evaluation.selection_experiment import SELECTION_COST_BPS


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
        "input_audits": [
            {
                "trade_date": audit.trade_date.isoformat(),
                "profile": audit.profile,
                "strategy": audit.strategy.value,
                "failure_reasons": audit.failure_reasons,
                "commit_kind": audit.commit_kind,
                "committed_at": audit.committed_at.isoformat() if audit.committed_at else None,
                "freeze_hash": audit.freeze_hash,
                "record_hash": audit.record_hash,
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


def _selection(selection: FrozenSelectionReview) -> dict[str, object]:
    return {
        "stage_counts": dict(selection.stage_counts),
        "rejection_reasons": dict(selection.rejection_reasons),
        "unscored_reasons": dict(selection.unscored_reasons),
        "action_counts": dict(selection.action_counts),
        "missing_pledge": selection.missing_pledge,
        "missing_unlock": selection.missing_unlock,
        "received_after_close": selection.received_after_close,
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


__all__ = ["ProjectCompanyReplayReport"]
