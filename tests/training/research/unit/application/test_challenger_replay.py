from __future__ import annotations

from dataclasses import replace

import pytest

from tests.helpers.training.research.application.historical_extraction import (
    HistoricalEvaluator,
    HistoricalExtractionPort,
)
from tests.helpers.training.research.application.historical_ports import BuildHistoricalSummary
from trader.infra.serialization.canonical_codec import EncodeCanonicalValue
from trader.training.application.baseline_replay_report import BaselineReplaySelection
from trader.training.application.challenger_replay_report import ChallengerCandidateOverride, ChallengerReplaySelection
from trader.training.application.challengers import ChallengerReplayer
from trader.training.application.extraction import HistoricalExtractor
from trader.training.application.replay import HistoricalBaselineReplayer


def test_candidate_override_uses_candidate_field_in_output_and_identity() -> None:
    override = ChallengerCandidateOverride("600001", None, "not_enabled", None, True, True, False, ())

    assert override.candidate_set_expanded is True
    assert override.content_hash == "c918d0aea53199264f41f03d8dbb74329a2c8e41b0278e6840df1daf581eef63"
    encoded = EncodeCanonicalValue((override,), include_derived=True)
    assert isinstance(encoded, list) and isinstance(encoded[0], dict)
    assert encoded[0]["candidate_set_expanded"] is True
    assert "active_set_expanded" not in encoded[0]


class _ChallengerEvaluator:
    def replay(self, day, specification, overrides):  # noqa: ANN001
        summary = {item.code: item for item in day.summary.candidates}
        baseline = tuple(item for item in day.evaluated if summary[item.code].production_top120)[:2]
        baseline_ranks = {item.code: rank for rank, item in enumerate(baseline, start=1)}
        selectable = tuple(
            item
            for item, override in zip(day.evaluated, overrides, strict=True)
            if override.selection_eligible and not override.force_observe_only
        )
        local_ranks = {item.code: rank for rank, item in enumerate(selectable[:2], start=1)}
        return tuple(
            ChallengerReplaySelection(
                item.code,
                baseline_ranks.get(item.code),
                local_ranks.get(item.code),
                local_ranks.get(item.code),
                item.local_score,
                item.local_score if summary[item.code].recorded_deepseek_score is None else 70.0,
                "control_copy" if summary[item.code].recorded_deepseek_score is None else "existing_facts",
            )
            for item in day.evaluated
        )


class _R4BaselineEvaluator:
    def replay(self, day):  # noqa: ANN001
        summary = {item.code: item for item in day.summary.candidates}
        production = tuple(item for item in day.evaluated if summary[item.code].production_top120)[:2]
        ranks = {item.code: rank for rank, item in enumerate(production, start=1)}
        return tuple(
            BaselineReplaySelection(item.code, ranks.get(item.code), ranks.get(item.code)) for item in day.evaluated
        )


def _inputs():
    summary = BuildHistoricalSummary()
    candidates = tuple(
        replace(
            item,
            production_top120=item.code != "600001",
            recorded_deepseek_score=65.0 if item.code == "300001" else None,
        )
        for item in summary.candidates
    )
    extraction = HistoricalExtractor(HistoricalExtractionPort(replace(summary, candidates=candidates)), HistoricalEvaluator()).extract()
    baseline = HistoricalBaselineReplayer(_R4BaselineEvaluator()).replay(extraction)
    return extraction, baseline


def test_r4_replays_all_five_variants_as_same_day_same_stock_pairs() -> None:
    extraction, baseline = _inputs()

    report = ChallengerReplayer(_ChallengerEvaluator()).replay(extraction, baseline)

    assert report.status == "exploratory"
    assert tuple(item.variant_id for item in report.variants) == (
        "continuous_entry",
        "coverage_shrink",
        "candidate_upper_bound",
        "heat_weak_structure",
        "combined",
    )
    assert report.deepseek_http_request_delta == 0
    assert len(report.parameter_manifest_hash) == 64
    for variant in report.variants:
        day = variant.days[0]
        assert tuple(item.code for item in day.pairs) == ("300001", "600001", "688001")
        assert all(item.settlement.freeze_date == day.trade_date for item in day.pairs)
        assert sum(item.production_weight for item in day.pairs) == pytest.approx(1.0)
        assert sum(item.local_weight for item in day.pairs) in (pytest.approx(0.0), pytest.approx(1.0))
        assert sum(item.hybrid_weight for item in day.pairs) in (pytest.approx(0.0), pytest.approx(1.0))
    assert report.content_hash == ChallengerReplayer(_ChallengerEvaluator()).replay(extraction, baseline).content_hash


def test_candidate_upper_bound_alone_can_select_a_loaded_non_top120_candidate() -> None:
    extraction, baseline = _inputs()

    report = ChallengerReplayer(_ChallengerEvaluator()).replay(extraction, baseline)

    by_id = {item.variant_id: item for item in report.variants}
    ordinary = {item.code: item for item in by_id["coverage_shrink"].days[0].overrides}
    expanded = {item.code: item for item in by_id["candidate_upper_bound"].days[0].overrides}
    assert ordinary["600001"].selection_eligible is False
    assert expanded["600001"].candidate_set_expanded is True
    assert expanded["600001"].selection_eligible is True


class _ManufacturedFactsEvaluator(_ChallengerEvaluator):
    def replay(self, day, specification, overrides):  # noqa: ANN001
        rows = super().replay(day, specification, overrides)
        return (rows[0], replace(rows[1], hybrid_source="existing_facts"), *rows[2:])


def test_r4_rejects_hybrid_facts_that_were_not_recorded_in_r2() -> None:
    extraction, baseline = _inputs()

    with pytest.raises(ValueError, match="existing facts"):
        ChallengerReplayer(_ManufacturedFactsEvaluator()).replay(extraction, baseline)
