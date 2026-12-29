"""Regression checks for the industry offset, same-day AUC and immutable seat comparison."""

from dataclasses import replace
from datetime import date
from math import log
from typing import cast

import numpy as np
import pytest

from scripts.training.models.d25_industry_metrics import (
    IndustryDiagnostics,
    IndustryScores,
    PublishedRankings,
    PublishedSeatDiagnostics,
)


def _scores(day: int, labels: tuple[int, ...]) -> IndustryScores:
    size = len(labels)
    return IndustryScores(
        dates=(date(2025, 1, day),) * size,
        codes=tuple(f"{i:06d}" for i in range(1, size + 1)),
        industries=(("A",) * 5 + ("B",) * 3)[:size],
        boards=(("main",) * 5 + ("chinext",) * 3)[:size],
        probabilities=np.full(size, 0.5),
        labels=np.array(labels, dtype=np.int8),
    )


def test_published_v3_seats_use_raw_rank_but_evaluate_probabilities_only_on_settled_rows() -> None:
    validation = replace(_scores(15, (0, -1, 1, 0, 1)), probabilities=np.array([1.0, 0.875, 0.75, 0.5, 0.25]))
    raw = np.array([-3.0, -2.0, 0.0, 2.0, 8.0])
    ranked = replace(validation, rank_raw=raw)
    raw.fill(0)
    assert ranked.rank_raw is not None and not ranked.rank_raw.flags.writeable
    # Five stocks on one board compete for four seats. The second stock keeps its seat despite a pending label.
    by_probability = PublishedSeatDiagnostics(validation, PublishedRankings(validation))
    assert by_probability["ranking"] == "probability"
    assert by_probability["seats"] == {"count": 4, "hits": 1, "pending": 1, "settled": 3, "expected_hits": 2.25}
    assert PublishedSeatDiagnostics(ranked, PublishedRankings(ranked)) == {
        "ranking": "rank_raw", "days": 1, "rows": 5, "settled": 4,
        "mean_probability": 0.675, "settled_mean_probability": 0.625, "actual_rate": 0.5, "brier": 0.46875,
        "fixed_seats": 6, "vacant": 2,
        "seats": {"count": 4, "hits": 2, "pending": 1, "settled": 3, "expected_hits": 1.5},
        "daily": [{"trade_date": "2025-01-15", "count": 4, "hits": 2, "pending": 1}],
    }
    calibration = _scores(1, (0, 1))
    with pytest.raises(ValueError, match="requires_probability_ranking"):
        IndustryDiagnostics(calibration, ranked)
    with pytest.raises(ValueError, match="requires_probability_ranking"):
        IndustryDiagnostics(replace(calibration, rank_raw=np.array([-1.0, 2.0])), validation)


def test_published_seats_keep_pending_days_and_vacancies_separate_without_inventing_calibration() -> None:
    validation = replace(
        _scores(15, (-1, -1, -1)), dates=(date(2025, 1, 16), date(2025, 1, 15), date(2025, 1, 16)),
    )
    report = PublishedSeatDiagnostics(validation, PublishedRankings(validation))
    assert report["days"] == 2 and report["fixed_seats"] == 12 and report["vacant"] == 9
    assert report["seats"] == {"count": 3, "hits": 0, "pending": 3, "settled": 0, "expected_hits": None}
    assert report["daily"] == [
        {"trade_date": "2025-01-15", "count": 1, "hits": 0, "pending": 1},
        {"trade_date": "2025-01-16", "count": 2, "hits": 0, "pending": 2},
    ]
    assert report["mean_probability"] == 0.5 and report["settled"] == 0
    assert report["settled_mean_probability"] is report["actual_rate"] is report["brier"] is None


def test_selection_respects_code_ties_board_cap_and_pending_seats() -> None:
    calibration = _scores(2, (0, 0, 0, 0, 0, 1, 1, 1))
    validation = _scores(15, (1, 0, -1, 0, 1, 1, 0, 1))
    report = IndustryDiagnostics(calibration, validation)
    control = cast(dict[str, object], report["control"])
    candidate = cast(dict[str, object], report["candidate"])
    # Of the first five codes only four can enter. The third seat remains pending.
    assert control["seats"] == {"count": 6, "hits": 2, "pending": 1}
    assert candidate["seats"] == {"count": 6, "hits": 3, "pending": 1}
    assert control["vacant"] == candidate["vacant"] == 0
    assert control["brier"] == 0.25
    assert control["cross_industry_pairs"] == control["within_industry_pairs"] == 6
    assert control["cross_industry_auc"] == control["within_industry_auc"] == candidate["within_industry_auc"] == 0.5
    assert candidate["cross_industry_auc"] == pytest.approx(4 / 6)
    assert report["changes"] == {
        "entrants": {"count": 1, "hits": 1, "pending": 0},
        "replaced": {"count": 1, "hits": 0, "pending": 0},
        "changed_days": 1,
    }
    industries = cast(list[dict[str, object]], report["industries"])
    prior = 3.5 / 9
    assert report["global_prior"] == prior
    assert report["prior_days"] == 20
    assert industries[0]["calibration_daily_bias"] == 0.5
    assert industries[0]["log_odds_offset"] == pytest.approx(
        log(20 * prior / (1 + 20 * (1 - prior))) - log((0.5 + 20 * prior) / (0.5 + 20 * (1 - prior)))
    )
    assert industries[1]["control_seats"] == 2
    assert industries[1]["candidate_seats"] == 3
    blind = IndustryDiagnostics(calibration, replace(validation, labels=np.full(8, -1, dtype=np.int8)))
    for original, hidden in zip(industries, cast(list[dict[str, object]], blind["industries"]), strict=True):
        for key in ("log_odds_offset", "candidate_seats", "control_seats"):
            assert original[key] == hidden[key]
    hidden_metrics = cast(dict[str, object], blind["candidate"])
    assert hidden_metrics["brier"] is hidden_metrics["cross_industry_auc"] is None
    assert hidden_metrics["seats"] == {"count": 6, "hits": 0, "pending": 6}


def test_pairs_never_span_days_and_unseen_industry_keeps_endpoint_predictions() -> None:
    calibration = _scores(1, (1, -1))
    validation = replace(
        _scores(15, (0, 1, 0, 1)),
        dates=(date(2025, 1, 15), date(2025, 1, 16)) * 2,
        industries=("B",) * 4,
        probabilities=np.array([0.0, 1.0, 0.0, 1.0]),
    )
    report = IndustryDiagnostics(calibration, validation)
    assert report["control"] == report["candidate"]
    metrics = cast(dict[str, object], report["candidate"])
    assert metrics["brier"] == 0
    assert metrics["within_industry_auc"] is metrics["cross_industry_auc"] is None
    assert metrics["vacant"] == 8
    assert cast(dict[str, object], report["changes"])["changed_days"] == 0
    industries = cast(list[dict[str, object]], report["industries"])
    assert industries[1]["calibration_days"] == 0
    assert industries[1]["log_odds_offset"] == 0


def test_shrinkage_gives_each_observed_day_equal_weight_and_skips_unsettled_calibration() -> None:
    calibration = replace(
        _scores(1, (1, -1, 0, 0, 0)),
        dates=(date(2025, 1, 1), date(2025, 1, 2)) + (date(2025, 1, 3),) * 3,
        probabilities=np.array([0.5, 1.0, 0.5, 0.5, 0.5]),
    )
    report = IndustryDiagnostics(calibration, _scores(15, (0, 1)))
    industry = cast(list[dict[str, object]], report["industries"])[0]
    assert industry["calibration_days"] == 2
    assert industry["calibration_daily_bias"] == industry["log_odds_offset"] == 0
    assert report["control"] == report["candidate"]


def test_invalid_partitions_or_scores_are_rejected() -> None:
    baseline = _scores(1, (0, 1))
    with pytest.raises(ValueError, match="partition_overlap"):
        IndustryDiagnostics(baseline, baseline)
    with pytest.raises(ValueError, match="calibration_empty"):
        IndustryDiagnostics(_scores(1, (-1, -1)), _scores(15, (1,)))
    with pytest.raises(ValueError, match="coordinates_invalid"):
        replace(baseline, codes=("000001", "000001"))
    with pytest.raises(ValueError, match="coordinates_invalid"):
        replace(baseline, boards=("unsupported", "main"))
    with pytest.raises(ValueError, match="scores_invalid"):
        replace(baseline, labels=np.array([0, -2], dtype=np.int8))
    for malformed in (np.array([0.5]), np.array([0.1, 1.1]), np.array([np.nan, 0.2])):
        with pytest.raises(ValueError, match="scores_invalid"):
            replace(baseline, probabilities=malformed)
    for malformed in (np.zeros(1), np.zeros((2, 1)), np.zeros(2, dtype=np.float32), np.array([0.5, np.inf])):
        with pytest.raises(ValueError, match="rank_raw_invalid"):
            replace(baseline, rank_raw=malformed)
