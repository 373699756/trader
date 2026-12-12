"""Preregistered date-level inference for the full-population selection study."""

from __future__ import annotations

from dataclasses import dataclass

from trader.training.domain.evaluation.paired_statistics import (
    FixedFamilyHolm,
    PairedMovingBlockStatistics,
    PreregisteredBootstrapPlan,
    PreregisteredBootstrapResult,
    PreregisteredHolmFreeze,
)
from trader.training.domain.evaluation.selection_experiment import (
    PairedSelectionExperimentReport,
    PairedSelectionSpecification,
    SelectionExperimentGrid,
    SelectionExperimentVariant,
)


@dataclass(frozen=True)
class SelectionInference:
    variant_id: str
    cost_bps: int
    statistics: PreregisteredBootstrapResult
    holm: PreregisteredHolmFreeze


def EvaluateSelectionStatistics(
    specification: PairedSelectionSpecification, report: PairedSelectionExperimentReport
) -> tuple[SelectionInference, ...]:
    """Use paired parent dates, including cash days; 100bp remains stress only."""
    if report.specification_hash != specification.content_hash:
        raise ValueError("selection statistics require the exact preregistered specification")
    if report.status != "historical_experiment_completed":
        return ()
    results: list[tuple[str, int, PreregisteredBootstrapResult]] = []
    measured = {item.variant: item for item in report.results}
    controls = {item.variant.target: item for item in report.results if item.variant.arm == "production_control"}
    for variant in SelectionExperimentGrid(
        specification.strategy, specification.profile_id, specification.production_action_threshold,
    ):
        if variant.arm == "production_control":
            continue
        for index, cost_bps in enumerate((20, 50)):
            identity = _variant_id(variant, cost_bps)
            plan = PreregisteredBootstrapPlan(
                specification.content_hash, specification.bootstrap_master_seed, identity,
                specification.bootstrap_block_days, specification.bootstrap_repetitions,
            )
            if variant.requires_removed_return_model:
                # A missing p-value stays in the original Holm denominator and cannot pass.
                results.append((identity, cost_bps, PreregisteredBootstrapResult(
                    block_days=plan.block_days, seed=plan.seed, repetitions=0, sample_count=0,
                    observed_mean=None, confidence_lower=None, confidence_upper=None, p_value=None,
                    extreme_count=None, paired_metric_observed_mean=None, paired_metric_confidence_lower=None,
                    paired_metric_confidence_upper=None, valid=False, invalid_reason="d25_return_model_not_applicable",
                )))
                continue
            result = measured[variant]
            control = controls[variant.target]
            values = tuple(day.six_slot_net_excess_returns[index] for day in result.days)
            increments = tuple(
                day.six_slot_net_excess_returns[index] - baseline.six_slot_net_excess_returns[index]
                for day, baseline in zip(result.days, control.days, strict=True)
            )
            statistics = PairedMovingBlockStatistics(values, paired_metric=increments, plan=plan)
            results.append((identity, cost_bps, statistics))
    freezes = FixedFamilyHolm(
        {identity: statistics.p_value for identity, _cost, statistics in results},
        family=tuple(identity for identity, _cost, _statistics in results),
        alpha=0.05,
    )
    by_identity = {item.challenger_id: item for item in freezes}
    return tuple(SelectionInference(identity, cost, stats, by_identity[identity]) for identity, cost, stats in results)


def _variant_id(variant: SelectionExperimentVariant, cost_bps: int) -> str:
    return "_".join(
        (
            variant.profile_id,
            variant.arm,
            variant.pooled_model_family or "profile",
            variant.selection_mode,
            variant.target,
            f"{cost_bps}bp",
        )
    )


__all__ = ["EvaluateSelectionStatistics", "SelectionInference"]
