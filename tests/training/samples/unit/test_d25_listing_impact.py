"""Check sealed D25 cross-sections before and after the extra listing day."""

from collections.abc import Callable, Iterator
from datetime import date, timedelta
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from scripts.training.models.d25_industry import _replay
from scripts.training.samples.d25_history_coverage import HistoryCoverageError
from scripts.training.samples.d25_listing_impact import ListingEvidenceError, ListingImpact
from scripts.training.samples.v5_samples import V5_SAMPLE_LAYOUT
from tests.helpers.shared.configuration import RuntimeSettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.download.domain.security_master import ListingBoard
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.infra.d25.contracts import StandardD25Profile
from trader.training.infra.sample_schema import D25_CLASS_COLUMN, TrainingSampleSchema

_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=i + 2 * (i // 5)) for i in range(270))
_T = _CALENDAR[251]
_CODES = ("600000", "600001", "600002", "600003")
_INDUSTRIES = ("A", "A", "A", "B")
_LABELS = (2, 0, None, 2)


def _measure(
    tmp_path: Path,
    profile: ScoringProfileId,
    fault: str = "",
    *,
    retained_only: bool = False,
) -> dict[str, object]:
    contract = StandardD25Profile(profile)
    names = contract.heads[0].feature_manifest.names
    layout = V5_SAMPLE_LAYOUT if profile == "v5" else None
    codes = _CODES[:2] if retained_only else _CODES
    if fault == "changed_member":
        codes = (codes[0], "600009")
    labels: tuple[int | None, ...] = (0, 2) if fault == "changed_labels" else _LABELS
    if fault == "pending_industry":
        labels = (2, 0, 2, None)
    market = profile == "v3"
    model = Mock(profile=profile, features=names, industry_models=(("" if market else "A", object()),))
    model.assessment = Mock(
        validation_dates=(_T,),
        scored_dates=(_T,),
        unavailable_reason=None,
        sample_rows=len(codes),
        labeled_rows=2 if retained_only else 3,
        scored_rows=3 if market and not retained_only else 2,
        positive_rows=2 if market and not retained_only else 1,
    )
    if fault == "denominator":
        model.assessment.labeled_rows += 1
    if fault == "dates":
        model.assessment.scored_dates = ()

    history = Mock()
    snapshot = history.snapshot
    snapshot.calendar.open_dates = _CALENDAR
    boundary = 251 - contract.history_sessions
    first_short = boundary + (2 if fault == "late" else 1)
    cross_board = fault == "other_industry"
    boards: tuple[ListingBoard, ...] = ("main", "chinext", "main", "chinext") if cross_board else ("main",) * 4
    kept = 3 if cross_board else 2
    # The oldest suspended anchor must be limited by the seed budget, not by listing age.
    first_listing = 0 if fault in ("seed_limit", "over_limit", "overlapping_windows") else boundary
    snapshot.listing_intervals = tuple(
        (code, _CALENDAR[first_listing if i < kept else first_short], None) for i, code in enumerate(codes)
    )
    snapshot.industry_snapshot.members = tuple(
        Mock(code=code, reference=Mock(industry_id=_INDUSTRIES[i])) for i, code in enumerate(codes)
    )

    suspended = {
        "short_gap": (0, 60, 60),
        "separate_runs": (2, 40, 40),
        "broken_seed": (2, 40, 40),
        "missing_prefix_day": (2, 40, 40),
        "seed_limit": (0, 60, 79),
        "over_limit": (0, 60, 80),
        "overlapping_windows": (0, 40, 62),
    }.get(fault)

    def prices(dates: frozenset[date], progress: Callable[[int], None] | None = None) -> Iterator[HistoryTrainingRow]:
        for day in sorted(dates):
            lag = 251 - _CALENDAR.index(day)
            if (fault == "market_day" and lag == 40) or (fault == "missing_prefix_day" and lag == 41):
                continue
            for i, code in enumerate(codes):
                close = 8.0 if lag == contract.momentum_horizons[-1] else (8.0, 8.0, 11.0, 11.0 if cross_board else 9.0)[i]
                if fault == "broken_seed" and i == 2 and lag == 41:
                    close = 0.0
                point = HistoryTrainingPoint(day, close, 100.0)
                if suspended and i == suspended[0] and suspended[1] <= lag <= suspended[2]:
                    yield HistoryTrainingRow(code, day, boards[i], _INDUSTRIES[i], None, "supplier_marked_suspended")
                elif fault == "anchor" and lag == 60 and i == 2:
                    yield HistoryTrainingRow(code, day, boards[i], _INDUSTRIES[i], None, "qfq_missing")
                else:
                    yield HistoryTrainingRow(code, day, boards[i], _INDUSTRIES[i], point, "complete")
            if progress is not None:
                progress(len(codes))

    history.iter_training_rows.side_effect = prices
    path = tmp_path / (f"retained-{fault}.sqlite3" if retained_only else "original.sqlite3")
    with SQLiteSession(path) as connection, SQLiteTransaction(connection):
        for statement in TrainingSampleSchema(names, layout).statements:
            connection.run(statement)
        connection.run("INSERT INTO sample_split_dates VALUES (?, 'validation')", (EncodeDate(_T),))
        for i, code in enumerate(codes):
            # At the longest lag the raw momenta are 0, 0, 3/8, 1/8.
            # A's pending member also contributes to the original cross-section.
            residual = 0.0 if retained_only else (-0.125, -0.125, 0.25, 0.0)[i]
            values: tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, residual)
            if profile == "v2":
                market_mean = 0.1875 if cross_board else 0.125
                values = (0.0, 0.0, 0.0, residual, 0.0, 0.0 if retained_only else market_mean)
            if fault == "features" and i == 2:
                values = (*values[:4], 0.125, *values[5:])
            if layout is not None:
                values += (0,)
            row = (EncodeDate(_T), code, boards[i], _INDUSTRIES[i], 100.0, *values, labels[i])
            connection.run(f"INSERT INTO samples VALUES ({','.join('?' for _ in row)})", row)
        connection.run(
            "INSERT INTO sample_statistics SELECT trade_date,industry,'rows',COUNT(*) "
            "FROM samples GROUP BY trade_date,industry"
        )
        connection.run(
            f"INSERT INTO sample_statistics SELECT trade_date,industry,?,COUNT({D25_CLASS_COLUMN}) "
            f"FROM samples GROUP BY trade_date,industry HAVING COUNT({D25_CLASS_COLUMN})>0", (D25_CLASS_COLUMN,),
        )
        if fault == "statistics":
            # Move one known outcome from B to A in the summary, keeping the full-day count at three.
            connection.run("DELETE FROM sample_statistics WHERE industry='B' AND target=?", (D25_CLASS_COLUMN,))
            connection.run("UPDATE sample_statistics SET sample_count=3 WHERE target=?", (D25_CLASS_COLUMN,))
        elif fault == "missing_industry":
            connection.run("DELETE FROM sample_statistics WHERE industry='B'")
        elif fault == "extra_industry":
            connection.run("INSERT INTO sample_statistics VALUES (?, 'C', 'rows', 1)", (EncodeDate(_T),))
        report = ListingImpact(connection, history, model, lambda: None)
    if retained_only:
        history.iter_training_rows.assert_not_called()
    else:
        assert report["anchor_dates"] == (3 if profile == "v2" else 4)
    if suspended:
        assert report["initial_gaps"] == {"supplier_marked_suspended": 1}
        assert report["prefix_dates"] == (20 if fault == "seed_limit" else 2)
    (day,) = cast(list[dict[str, object]], report["daily"])
    assert report["short_listing_rows"] == cast(dict[str, int], day["removed"])["rows"]
    return day


@pytest.mark.parametrize("profile", ("v2", "v3"))
def test_listing_cut_recomputes_pending_and_uncovered_peers_before_model_routing(
    tmp_path: Path, profile: ScoringProfileId,
) -> None:
    day = _measure(tmp_path, profile)
    assert day["before"] == {"rows": 4, "labeled": 3, "hits": 2}
    assert day["after"] == {"rows": 2, "labeled": 2, "hits": 1}
    assert day["removed"] == {"rows": 2, "labeled": 1, "hits": 1}
    outside = int(profile == "v2")
    assert day["uncovered"] == day["removed_uncovered"] == {"rows": outside, "labeled": outside, "hits": outside}
    assert day["removed_industries"] == [
        {"industry": "A", "covered": True, "rows": 1, "labeled": 0, "hits": 0},
        {"industry": "B", "covered": not outside, "rows": 1, "labeled": 1, "hits": 1},
    ]
    assert day["residual_changed"] == 2
    assert day["other_industry_residual_changed"] == day["uncovered_residual_changed"] == 0
    assert day["max_residual_delta"] == 0.125
    assert day["market_changed"] == (2 if profile == "v2" else None)
    assert day["max_market_delta"] == (0.125 if profile == "v2" else None)
    # V5 already requires 61 prior sessions and shares V3's five auxiliary columns.
    retained = _measure(tmp_path, "v5" if profile == "v3" else profile, retained_only=True)
    for key in ("members_hash", "facts_hash", "features_hash"):
        assert day[key] == retained[key]


def test_v5_uses_its_auxiliary_columns_without_requiring_a_second_extra_day(tmp_path: Path) -> None:
    day = _measure(tmp_path, "v5", retained_only=True)
    assert day["before"] == day["after"] == {"rows": 2, "labeled": 2, "hits": 1}
    assert day["removed"] == {"rows": 0, "labeled": 0, "hits": 0}
    assert day["residual_changed"] == 0


@pytest.mark.parametrize("gap", ("short_gap", "separate_runs", "seed_limit"))
def test_anchor_recovery_uses_only_the_contiguous_prefix(tmp_path: Path, gap: str) -> None:
    # For 600002 the T-40 valuation must use 11 from T-41, never 8 from the isolated T-60 read.
    day = _measure(tmp_path, "v3", gap)
    assert day["residual_changed"] == 2
    assert day["max_residual_delta"] == 0.125
    assert day["features_hash"] == _measure(tmp_path, "v5", retained_only=True)["features_hash"]


@pytest.mark.parametrize(("gap", "reason"), (
    ("broken_seed", "listing_momentum_anchor_missing"),
    ("over_limit", "listing_momentum_anchor_missing"),
    ("overlapping_windows", "listing_momentum_anchor_missing"),
    ("market_day", "listing_market_day_missing"),
    ("missing_prefix_day", "listing_market_day_missing"),
))
def test_failed_anchor_recovery_preserves_membership_only(tmp_path: Path, gap: str, reason: str) -> None:
    with pytest.raises(ListingEvidenceError, match=reason) as error:
        _measure(tmp_path, "v3", gap)
    evidence = error.value.evidence()
    assert evidence["scope"] == "validation_listing_members_only"
    if reason == "listing_momentum_anchor_missing":
        assert evidence["unresolved"] == {"supplier_marked_suspended": 1}
        # T-60 belongs to both windows. T-63 can seed T-60 but is outside the T-40 budget.
        assert evidence["prefix_dates"] == {"over_limit": 20, "broken_seed": 19, "overlapping_windows": 39}[gap]
    (day,) = cast(list[dict[str, object]], evidence["daily"])
    assert day["after"] == {"rows": 2, "labeled": 2, "hits": 1}
    assert day["removed"] == {"rows": 2, "labeled": 1, "hits": 1}
    assert day["members_hash"] and day["facts_hash"]
    assert not {"residual_changed", "max_residual_delta", "market_changed", "features_hash"}.intersection(day)


def test_industry_with_only_pending_labels_has_no_label_count_record(tmp_path: Path) -> None:
    day = _measure(tmp_path, "v3", "pending_industry")
    assert day["removed_industries"] == [
        {"industry": "A", "covered": True, "rows": 1, "labeled": 1, "hits": 1},
        {"industry": "B", "covered": True, "rows": 1, "labeled": 0, "hits": 0},
    ]


def test_unscored_listing_moves_another_industry_through_the_shared_board(tmp_path: Path) -> None:
    day = _measure(tmp_path, "v2", "other_industry")
    assert day["removed"] == day["removed_uncovered"] == {"rows": 1, "labeled": 1, "hits": 1}
    assert day["after"] == {"rows": 3, "labeled": 2, "hits": 1}
    assert day["residual_changed"] == day["other_industry_residual_changed"] == 3
    assert day["max_residual_delta"] == 0.125
    assert day["max_market_delta"] == 0.0625


@pytest.mark.parametrize("change", ("changed_member", "changed_labels"))
def test_equal_validation_totals_cannot_hide_different_members_or_labels(tmp_path: Path, change: str) -> None:
    before = _measure(tmp_path, "v3", retained_only=True)
    after = _measure(tmp_path, "v5", change, retained_only=True)
    assert before["after"] == after["after"]
    assert (before["members_hash"] == after["members_hash"]) is (change == "changed_labels")
    assert before["facts_hash"] != after["facts_hash"]


def test_listing_mode_never_rebuilds_or_repeats_the_rank_experiment(tmp_path: Path) -> None:
    path = tmp_path / "unused.sqlite3"
    settings = RuntimeSettingsFixture()
    with pytest.raises(ValueError, match="industry_listing_requires_separate_sealed_run"):
        _replay(settings, "v2", path, listing_impact=True)
    with pytest.raises(ValueError, match="industry_listing_requires_separate_sealed_run"):
        _replay(settings, "v3", path, listing_impact=True, sealed=tmp_path, rank_returns=True)
    assert not path.exists()


@pytest.mark.parametrize(("profile", "fault", "reason"), (
    ("v2", "late", "listing_interval_mismatch"),
    ("v5", "short_sequence", "listing_interval_mismatch"),
    ("v3", "anchor", "listing_momentum_anchor_missing"),
    ("v2", "features", "listing_original_features_mismatch"),
    ("v3", "denominator", "listing_population_mismatch"),
    ("v3", "statistics", "listing_day_statistics_mismatch"),
    ("v3", "missing_industry", "listing_day_statistics_mismatch"),
    ("v3", "extra_industry", "listing_day_statistics_mismatch"),
    ("v2", "dates", "listing_validation_dates_mismatch"),
))
def test_listing_comparison_rejects_inconsistent_sealed_evidence(
    tmp_path: Path, profile: ScoringProfileId, fault: str, reason: str,
) -> None:
    with pytest.raises(HistoryCoverageError, match=reason):
        _measure(tmp_path, profile, fault)
