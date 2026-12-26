"""Public fields for offline company replay diagnostics."""

from __future__ import annotations

from trader.training.application.company_replay import CompanyReplayReport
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
