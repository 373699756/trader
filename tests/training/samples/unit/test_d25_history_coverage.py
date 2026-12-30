"""D25 prior-session evidence and the original model's coverage denominators."""

from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts.training.samples.d25_history_coverage import (
    HistoryWindowCoverage,
    _check_extra_days,
    _Counts,
    _coverage,
    _Day,
    _Window,
)
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.infra.sqlite_codec import EncodeDate
from trader.infra.sqlite_connection import SQLiteSession, SQLiteTransaction
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.infra.d25.contracts import StandardD25Profile

_CALENDAR = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(310))
_FIRST, _SECOND, _EARLY, _CALIBRATION, _VALIDATION = (_CALENDAR[i] for i in (251, 252, 258, 283, 289))


def _model(profile: ScoringProfileId) -> Mock:
    model = Mock(profile=profile, features=StandardD25Profile(profile).heads[0].feature_manifest.names)
    model.industry_models = (("" if profile == "v3" else "A", object()),)
    model.assessment = Mock(
        training_rows=4,
        training_positive_rows=2,
        sample_rows=4,
        labeled_rows=3,
        scored_rows=3 if profile == "v3" else 2,
        positive_rows=2 if profile == "v3" else 1,
    )
    model.calibration = Mock(rows=2, positive_rows=1)
    return model


def _measure(tmp_path: Path, model: Mock, *, shortest: bool = False, late: bool = False) -> dict[str, object]:
    plan = Mock(
        fitting_dates=(_FIRST, _SECOND),
        early_stopping_dates=(_EARLY,) if model.profile == "v3" else (),
        calibration_dates=(_CALIBRATION,),
        validation_dates=(_VALIDATION,),
    )
    history = Mock()
    snapshot = history.snapshot
    first = _CALENDAR.index(_FIRST) - (36 if model.profile == "v2" else 61)
    snapshot.calendar.open_dates = _CALENDAR[first + 1:] if shortest else _CALENDAR
    extra = _CALENDAR[first]
    listing = extra + timedelta(days=1) if late else extra
    industries = {"600000": "A", "600001": "A", "600002": "A", "600003": "A", "600004": "B"}
    snapshot.industry_snapshot.members = tuple(
        Mock(code=code, reference=Mock(industry_id=industry)) for code, industry in industries.items()
    )
    snapshot.listing_intervals = tuple(
        (code, listing if code in {"600002", "600003"} else extra, None) for code in industries
    )
    point = HistoryTrainingPoint(extra, 10.0, 200.0)
    history.iter_training_rows.return_value = (
        HistoryTrainingRow("600000", extra, "main", "A", point, "complete"),
        HistoryTrainingRow("600001", extra, "main", "A", None, "supplier_marked_suspended"),
    )
    # The unlabeled 600002 key proves the next signal's extra session.
    days = [
        (_FIRST, "training", (("600000", 2), ("600001", 0), ("600002", None), ("600003", 2))),
        (_SECOND, "training", (("600002", 1),)),
        (_CALIBRATION, "calibration", (("600000", 2), ("600001", 0))),
        (_VALIDATION, "validation", (("600000", 0), ("600001", None), ("600002", 2), ("600004", 2))),
    ]
    if model.profile == "v3":
        days.append((_EARLY, "early_stopping", (("600004", 2),)))
    with SQLiteSession(tmp_path / "samples.sqlite3") as connection, SQLiteTransaction(connection):
        connection.run("CREATE TABLE sample_split_dates (trade_date INTEGER, split_name TEXT)")
        connection.run("CREATE TABLE samples (trade_date INTEGER, code TEXT, industry TEXT, target_d25_class INTEGER)")
        for day, partition, rows in days:
            connection.run("INSERT INTO sample_split_dates VALUES (?,?)", (EncodeDate(day), partition))
            connection.run_many(
                "INSERT INTO samples VALUES (?,?,?,?)",
                ((EncodeDate(day), code, industries[code], label) for code, label in rows),
            )
        result = HistoryWindowCoverage(
            connection,
            history,
            plan,
            model,
            None if model.profile == "v3" else 3,
            lambda: None,
        )
    if model.profile == "v5":
        history.iter_training_rows.assert_not_called()
    return result


def test_first_day_distinguishes_confirmed_from_unresolved_history(tmp_path: Path) -> None:
    report = _measure(tmp_path, _model("v2"))
    training = report["partitions"]["training"]
    assert training["all"] == {"rows": 5, "labeled": 4, "hits": 2}
    assert training["prior_upper"] == training["all"]
    assert training["prior_lower"] == {"rows": 2, "labeled": 2, "hits": 1}
    assert training["smaller_labeled_days"] == 0
    assert training["uncertain_labeled_days"] == 1
    assert report["lost_industries"] == [] and report["uncertain_industries"] == ["A"]
    assert training["missing_days_upper"] == []
    assert training["missing_days_lower"] == [_FIRST.isoformat(), _SECOND.isoformat()]
    validation = report["partitions"]["validation"]
    assert validation["all"] == {"rows": 4, "labeled": 3, "hits": 2}
    assert validation["covered"] == {"rows": 3, "labeled": 2, "hits": 1}


def test_short_calendar_cannot_verify_the_first_signal(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="sealed_sample_calendar_mismatch"):
        _measure(tmp_path, _model("v2"), shortest=True)


@pytest.mark.parametrize("profile", ("v2", "v3", "v5"))
def test_listing_one_day_short_conflicts_with_the_sealed_sample(tmp_path: Path, profile: str) -> None:
    with pytest.raises(ValueError, match="sealed_sample_listing_mismatch"):
        _measure(tmp_path, _model(profile), late=True)


def test_sparse_extra_days_are_read_as_continuous_runs_with_no_cross_gap_carry() -> None:
    days = _CALENDAR[:4]
    history = Mock()
    suspended, invalid, inferred = _Window(), _Window(), _Window()
    pending = {(days[0], "600000"): (suspended, 2), (days[1], "600000"): (invalid, 0),
               (days[3], "600000"): (inferred, None)}
    history.iter_training_rows.side_effect = [
        (HistoryTrainingRow("600000", days[0], "main", "A", HistoryTrainingPoint(days[0], 10, None),
                            "supplier_marked_suspended"),
         HistoryTrainingRow("600000", days[1], "main", "A", None, "qfq_missing")),
        (HistoryTrainingRow("600000", days[3], "main", "A", None, "unknown_missing"),),
    ]
    _check_extra_days(history, {day: i for i, day in enumerate(days)}, pending, lambda: None)
    assert [call.args[0] for call in history.iter_training_rows.call_args_list] == [
        frozenset(days[:2]), frozenset(days[3:]),
    ]
    assert suspended.lower == suspended.upper == _Counts(1, 1, 1)
    assert invalid.lower == invalid.upper == _Counts()
    assert inferred.lower == _Counts() and inferred.upper == _Counts(1, 0, 0)


def test_v2_threshold_counts_labeled_rows_and_requires_all_three_classes() -> None:
    model = _model("v2")
    model.assessment = Mock(training_rows=20_000, training_positive_rows=100)
    reduced = _Counts(20_000, 19_999, 100, 10)
    assert not _Counts(20_000, 20_000, 100, 0).passes(20_000)
    assert not _Counts(20_000, 20_000, 100, 19_900).passes(20_000)
    single_class = _Counts(20_000, 20_000, 20_000)
    day = _Day(_FIRST, "training", {
        "A": _Window(_Counts(20_001, 20_000, 100, 10), reduced, reduced),
        "B": _Window(single_class, single_class, single_class),
    })
    report = _coverage((day,), model, 20_000)
    assert report["covered_industries"] == 1
    assert report["lost_industries"] == ["A"]
    assert report["partitions"]["training"]["covered_upper"]["labeled"] == 0


def test_v3_market_model_includes_new_industries_and_separates_early_stopping(tmp_path: Path) -> None:
    report = _measure(tmp_path, _model("v3"))
    assert report["covered_industries"] == 2
    periods = report["partitions"]
    assert periods["training"]["covered"]["labeled"] == 4
    assert periods["early_stopping"]["covered"] == {"rows": 1, "labeled": 1, "hits": 1}
    assert periods["validation"]["covered"] == periods["validation"]["all"]


def test_v5_sequence_already_proves_the_prior_window(tmp_path: Path) -> None:
    report = _measure(tmp_path, _model("v5"))
    assert report["uncertain_industries"] == report["lost_industries"] == []
    for period in report["partitions"].values():
        assert period["prior_upper"] == period["prior_lower"] == period["all"]


@pytest.mark.parametrize("mismatch", ("training", "calibration", "validation", "industry_models", "market_model"))
def test_inconsistent_published_evidence_is_rejected(tmp_path: Path, mismatch: str) -> None:
    model = _model("v3" if mismatch == "market_model" else "v2")
    if mismatch == "training":
        model.assessment.training_positive_rows += 1
    elif mismatch == "calibration":
        model.calibration.rows += 1
    elif mismatch == "validation":
        model.assessment.scored_rows += 1
    else:
        model.industry_models = (("B", object()),)
    with pytest.raises(ValueError, match=f"sealed_sample_{mismatch}_mismatch"):
        _measure(tmp_path, model)
