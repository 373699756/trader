import json
import math
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from tests.helpers.training.training_resources import TrainingResourceSettingsFixture
from trader.download.domain.history_revision import HistoryTrainingPoint, HistoryTrainingRow
from trader.download.domain.published_history import PublishedHistoryCell, PublishedHistorySide, PublishedHistoryWindow
from trader.infra.settings.parser import ConfigurationError
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.market_data.aligned_history_bars import BuildAlignedHistoryBars
from trader.recommendation.infra.market_data.published_history_cache import _model_sequences
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from trader.training.domain.tomorrow_probability import TomorrowProbabilityTrainingResult
from trader.training.entrypoints.selected_training import _project_tomorrow
from trader.training.infra.cpu_admission import TrainingCpuBudget
from trader.training.infra.memory_admission import TrainingMemoryBudget
from trader.training.infra.tomorrow import training
from trader.training.infra.tomorrow.dates import TomorrowWindows
from trader.training.infra.tomorrow.probability_model import (
    LoadTomorrowProbabilityModel,
    PublishTomorrowProbabilityModel,
    ReadTomorrowPublicationIdentity,
    TomorrowFeatureNames,
    TomorrowTrainingContract,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings
from trader.training.infra.tomorrow.training import TrainTomorrowProbability, _collect_samples, _label
from trader.training.infra.tomorrow.v1.model import FitTomorrowLogistic
from trader.training.infra.tomorrow.v3.model import FitTomorrowRanker
from trader.training.infra.tomorrow.v5.samples import TomorrowSequenceStore
from trader.training.infra.tra.settings import TraFittingParameters

_ROOT = Path(__file__).resolve().parents[4]
_TARGET = PredictionTarget(Strategy.TOMORROW, 500)
_HIGHER_TARGET = PredictionTarget(Strategy.TOMORROW, 600)
_TRAINED_AT = datetime(2026, 11, 29, 15, tzinfo=timezone(timedelta(hours=8)))

def _row(day: date, code: str, close: float, *, opening: float = 100, preclose: float = 100) -> HistoryTrainingRow:
    return HistoryTrainingRow(
        code,
        day,
        "main" if code.startswith("6") else "chinext",
        None,
        HistoryTrainingPoint(
            day,
            close,
            20_000_000,
            qfq_open=opening,
            qfq_high=max(close, opening) + 1,
            qfq_low=min(close, opening) - 1,
            raw_open=opening,
            raw_high=max(close, opening) + 1,
            raw_low=min(close, opening) - 1,
            raw_close_price=close,
            raw_preclose=preclose,
            raw_volume=10_000,
        ),
        "complete",
    )


@pytest.mark.parametrize("next_session", ("traded", "suspended", "missing"))
def test_samples_bind_friday_features_to_monday_even_if_tuesday_reverses(next_session):
    days = (date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15))
    signal = _row(days[0], "600001", 100, opening=95)
    monday = _row(days[1], signal.code, 105)
    tuesday = _row(days[2], signal.code, 98, preclose=105)
    if next_session == "suspended":
        monday = replace(monday, cell_status="supplier_marked_suspended", point=None)
    rows = (signal, tuesday) if next_session == "missing" else (signal, monday, tuesday)

    samples = _collect_samples(rows, days, 2, lambda: None, _TARGET)

    assert samples.features[:1][0, 0] == pytest.approx(100 / 95 - 1)
    assert samples.offsets == (0, 1, 2 if next_session == "traded" else 1)
    if next_session == "traded":
        assert samples.labels.tolist() == [2.0, 0.0]
    else:
        assert np.isnan(samples.labels[0])
        assert samples.pending_offsets == (0, 1, 1)


def test_sample_scan_rejects_rows_past_the_permitted_calendar():
    days = (date(2026, 12, 11), date(2026, 12, 14), date(2026, 12, 15))
    rows = tuple(_row(day, "600001", 100) for day in days)
    with pytest.raises(ValueError, match="tomorrow_history_stream_out_of_range"):
        _collect_samples(rows, days[:2], 2, lambda: None, _TARGET)
    with pytest.raises(ValueError, match="tomorrow_history_stream_out_of_order"):
        _collect_samples(rows, days[::2], 2, lambda: None, _TARGET)


def test_label_preserves_exact_hit_and_unknown_or_suspension() -> None:
    day = date(2024, 5, 7)
    following_day = day + timedelta(days=1)
    current = _row(day, "600001", 100)
    threshold = _row(following_day, current.code, 105)
    assert _label(current, threshold, _TARGET) == 2
    assert _label(current, threshold, _HIGHER_TARGET) == 1
    assert _label(current, _row(following_day, current.code, 104.9999), _TARGET) == 1
    assert _label(current, _row(following_day, current.code, 100), _TARGET) == 1
    assert _label(current, _row(following_day, current.code, 99.9999), _TARGET) == 0
    assert _label(current, _row(following_day, current.code, 99.9999, preclose=99), _TARGET) is None
    assert _label(current, None, _TARGET) is None
    assert _label(current, replace(threshold, cell_status="supplier_marked_suspended"), _TARGET) is None
    assert _label(current, replace(threshold, cell_status="tencent_inferred_suspended"), _TARGET) is None
    assert threshold.point is not None
    assert _label(current, replace(threshold, point=replace(
        threshold.point, qfq_reconstruction_anchor=following_day,
    )), _TARGET) is None
    assert _label(current, replace(threshold, point=replace(
        threshold.point, raw_preclose=101,
    )), _TARGET) is None


@pytest.mark.parametrize(
    ("profile", "fit_dates", "reserve"),
    (("v1", 250, 50), ("v2", 250, 50), ("v3", 250, 75), ("v5", 250, 50)),
)
def test_tomorrow_default_windows_and_fit_limit(tmp_path, profile, fit_dates, reserve):
    windows = TomorrowWindows(LoadTomorrowFitSettings(_ROOT, profile))
    assert (windows.fitting, windows.reserve) == (fit_dates, reserve)
    config_path = tmp_path / "config/training.json"
    config_path.parent.mkdir()
    document = json.loads((_ROOT / "config/training.json").read_text(encoding="utf-8"))
    selected = next(item for item in document["profiles"] if item["profile"] == profile)
    selected["fit_dates"] = 500
    config_path.write_text(json.dumps(document), encoding="utf-8")
    assert LoadTomorrowFitSettings(tmp_path, profile).fit_dates == 500
    selected["fit_dates"] = 501
    config_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ConfigurationError, match="fit_dates must be at most 500"):
        LoadTomorrowFitSettings(tmp_path, profile)


def test_tra_routing_and_transport_parameters_bind_tomorrow_model() -> None:
    settings = LoadTomorrowFitSettings(_ROOT, "v5")
    parameters = settings.parameters
    assert isinstance(parameters, TraFittingParameters)
    changed = (
        replace(parameters, experts=4), replace(parameters, temperature=0.75),
        replace(parameters, transport_weight=0.5), replace(parameters, transport_epsilon=0.2),
        replace(parameters, transport_iterations=11),
    )
    assert all(replace(settings, parameters=item).fitting_identity != settings.fitting_identity for item in changed)


def test_tomorrow_tra_batches_match_full_windows_across_sparse_stock_timelines() -> None:
    days = 68
    store = TomorrowSequenceStore(2 * days, days)
    expected = []
    for day in (0, 1, 4, 66, 67):
        for stock in range(2):
            auxiliary = (float(stock + day),) * 6
            start = stock * 1000 + day * 6
            sequence = tuple(float(i) / 7 for i in range(start, start + 360))
            values = sequence[-6:] if day in (1, 67) else sequence
            store.append(len(expected), str(stock), day, auxiliary, values)
            expected.append((*auxiliary, *sequence))
    rows = store.rows(len(expected))
    dense = np.asarray(expected, dtype=np.float32)
    assert not rows.windows.flags.owndata
    assert np.concatenate((rows[:3], rows[3:9], rows[9:])).tobytes() == dense.tobytes()
    keep = np.array([True, False, False, True, True, False])
    assert rows.select(slice(2, 8), keep)[:].tobytes() == dense[2:8][keep].tobytes()
    with pytest.raises(ValueError, match="tomorrow_history_population_exceeds_manifest"):
        store.append(len(expected), "2", 67, auxiliary, sequence)
    with pytest.raises(ValueError, match="tomorrow_sequence_step_missing"):
        TomorrowSequenceStore(1, 1).append(0, "0", 0, auxiliary, sequence[-6:])
    # The full V5 fitting + reserve calendar must fit HDD admission before a history scan.
    universe = 4366
    budget = json.loads((_ROOT / "config/training.json").read_text(encoding="utf-8"))["resources"]["hdd"]["memory"]
    assert training._sample_bytes(300 * universe, 61, universe) < budget["maximum_bytes"]


@pytest.mark.parametrize("opposing_slopes", [False, True])
def test_four_independent_algorithms_fit_and_reload_with_only_two_reads(tmp_path: Path, monkeypatch, opposing_slopes) -> None:
    pytest.importorskip("torch")
    if opposing_slopes:
        # Intermediate V5 checkpoints must not change the slopes assigned to the diagnostic and production fits.
        calibrate = training._calibrate

        def calibrate_with_opposing_slopes(samples, fitted, span, check, profile, role):
            slopes = iter((-0.25, 0.8) if role == "诊断" else (1.3, -0.125))
            with monkeypatch.context() as scope:
                scope.setattr(
                    "trader.training.infra.probability_calibration.FitBinaryLogistic",
                    lambda *_args: (0.2, np.array([next(slopes)])),
                )
                return calibrate(samples, fitted, span, check, profile, role)

        monkeypatch.setattr(training, "_calibrate", calibrate_with_opposing_slopes)
    first = date(2023, 1, 2)
    dates = tuple(first + timedelta(days=index) for index in range(800))
    # Only the V3 diagnostic fitting window includes the first 25 days of this shared scan.
    rank_start = len(dates) - 326
    codes = tuple(f"{prefix}{index:03d}" for prefix in ("300", "600") for index in range(1, 9))
    reads = []

    def close(day: int, stock: int) -> float:
        return 106.0 if day % 4 == (1 if stock % 2 == 0 else 3) else 100.0

    def rows(selected):
        reads.append(selected)
        for day in selected:
            day_index = (day - first).days
            for index, code in enumerate(codes):
                current = close(day_index, index)
                row = _row(
                    day, code, current,
                    opening=current * (0.94 if close(day_index + 1, index) == 106 else 1.02),
                    preclose=close(day_index - 1, index),
                )
                if index == 0 and day_index == rank_start + 5:
                    row = replace(row, point=None, cell_status="unknown_missing")
                if index == 0 and day_index == rank_start + 10:
                    row = replace(row, point=replace(row.point, raw_open=None))
                yield row

    history = SimpleNamespace(
        open_dates=dates, source_cutoff=dates[-1], universe_count=len(codes), snapshot_hash="a" * 64,
        iter_training_rows=rows, listing_intervals=(),
    )
    targets = LoadPredictionTargets(_ROOT / "config/strategy.json")
    config = json.loads((_ROOT / "config/training.json").read_text(encoding="utf-8"))
    next(profile for profile in config["profiles"] if profile["profile"] == "v1").update(
        calibration_dates=12, l2_penalty=13.,
    )
    v3 = next(profile for profile in config["profiles"] if profile["profile"] == "v3")
    v3["tomorrow_lambdarank"]["boosting_rounds"] = 9
    penalties = []
    rank_groups = []

    def fit_logistic(features, labels, penalty, check):
        penalties.append(penalty)
        return FitTomorrowLogistic(features, labels, penalty, check)

    def fit_ranker(fitting, early, settings, check, threads):
        rank_groups.append((fitting.groups, early.groups, settings.boosting_rounds))
        return FitTomorrowRanker(fitting, early, settings, check, threads)

    monkeypatch.setattr("trader.training.infra.tomorrow.training.FitTomorrowLogistic", fit_logistic)
    monkeypatch.setattr("trader.training.infra.tomorrow.training.FitTomorrowRanker", fit_ranker)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/training.json").write_text(json.dumps(config), encoding="utf-8")
    budget = TrainingCpuBudget(2, TrainingResourceSettingsFixture().cpu)
    progress = {profile: [] for profile in SCORING_PROFILE_IDS}
    arguments = dict(
        profiles=SCORING_PROFILE_IDS, prediction_targets=targets, project_root=tmp_path,
        cancelled=lambda: False, cpu_budget=budget, memory=TrainingMemoryBudget(1024**3),
        clock=lambda: _TRAINED_AT,
        progress=lambda profile, event: progress[profile].append(event),
    )
    fitted = TrainTomorrowProbability(history, tmp_path, reuse_sequence_steps=True, **arguments)
    assert len(reads) == 2
    assert reads[0] == dates[-346:]
    assert tuple(head.profile for head in fitted) == SCORING_PROFILE_IDS
    assert tuple(head.result.algorithm for head in fitted) == (
        "multinomial_logistic", "lightgbm_multiclass", "lambdarank", "tra_multiclass",
    ), fitted
    assert penalties == [13., 13.]
    # A missing price removes the preceding label and the current row. The missing open removes one feature row.
    diagnostic_groups = tuple(len(codes) - int(day in (4, 5, 10)) for day in range(250))
    assert rank_groups == [
        (diagnostic_groups, (len(codes),) * 20, 9),
        ((len(codes),) * 250, (len(codes),) * 20, 9),
    ]
    assert len({head.result.model_identity for head in fitted}) == 4
    for head in fitted:
        assert head.result.pending_labels == head.result.missing_features == int(head.profile == "v3")
        head_root = tmp_path / head.profile / "tomorrow"
        assert {path.name for path in head_root.iterdir()} == {"model.json", "metadata.json"}
        metadata = json.loads((head_root / "metadata.json").read_text(encoding="utf-8"))
        assert metadata["profile"] == head.profile
        assert metadata["target"] == _TARGET.identity
        assert metadata["identity"] == head.result.model_identity
        assert head.result.ready
        assert head.result.assessment_seats == (None if head.profile == "v1" else 6 * 20)
        assert head.result.assessment_brier is not None and 0 <= head.result.assessment_brier <= 1
        loaded = LoadTomorrowProbabilityModel(tmp_path, head.profile, _TARGET, project_root=tmp_path)
        assert loaded is not None and loaded.identity == head.result.model_identity
        assert loaded.publication.quality is not None
        assert loaded.publication.quality.trained_at == _TRAINED_AT
        assert loaded.publication.quality.source_cutoff == dates[-1]
        assert loaded.publication.quality.calibration == head.result.calibration_evidence
        assert loaded.publication.quality.baseline_brier == head.result.diagnostic.baseline_brier
        assert loaded.model.profile == head.profile
        assert loaded.model.fitting_dates[-1] < loaded.model.calibration_dates[0]
        assert len(loaded.model.fitting_dates) == LoadTomorrowFitSettings(_ROOT, head.profile).fit_dates
        assert loaded.model.calibration_dates == dates[-21:-1]
        diagnostic = loaded.model.diagnostic
        assert 0 <= diagnostic.downside_brier <= 1 and 0 <= diagnostic.neutral_brier <= 1
        assert math.isfinite(diagnostic.log_loss) and diagnostic.log_loss >= 0
        assert (diagnostic.positive_rows, diagnostic.rows) == (80, 320)
        assert diagnostic.calibration_evidence.downside is not None
        assert loaded.model.calibration_evidence.downside is not None
        projected = _project_tomorrow(head)
        assert projected["ranking_source"] == ("local_score" if head.profile == "v1" else "target_probability")
        projected_diagnostic = projected["diagnostic"]
        assert isinstance(projected_diagnostic, dict)
        assert projected["assessment_daily_close_proxy"] == projected_diagnostic["daily_close_proxy"]
        assert projected_diagnostic["seat_assessment_unavailable_reason"] == (
            "local_score_unavailable" if head.profile == "v1" else None
        )
        observed = ReadTomorrowPublicationIdentity(
            tmp_path, TomorrowTrainingContract.from_settings(LoadTomorrowFitSettings(tmp_path, head.profile)),
            _TARGET, cancel_requested=lambda: False,
        )
        assert observed is not None and observed.quality is not None and observed.quality == loaded.publication.quality
        assert observed.quality.seats == head.result.assessment_seats
        if opposing_slopes:
            for evidence in (diagnostic.calibration_evidence, loaded.model.calibration_evidence):
                if evidence.method == "fixed_negative":
                    assert evidence.raw_slope < 0 and evidence.slope == 1
                    assert evidence.mean_probability == pytest.approx(evidence.positive_rows / evidence.rows, abs=1e-12)
                else:
                    assert evidence.method == "fitted" and evidence.slope == evidence.raw_slope
            assert diagnostic.calibration_evidence.method != loaded.model.calibration_evidence.method
        assert diagnostic.calibration_dates[-1] < diagnostic.assessment_dates[0]
        assert diagnostic.model_identity != head.result.model_identity
        assert diagnostic.fitting_dates != loaded.model.fitting_dates
        assert loaded.publication.label_cutoff == dates[-2]
        if head.profile == "v1":
            assert projected["assessment_daily_close_proxy"] == {"hits": None, "seats": None, "unsettled": None}
            assert observed.quality.hits is observed.quality.unsettled is None
            with pytest.raises(ValueError, match="tomorrow_diagnostic_assessment_invalid"):
                replace(diagnostic, hits=0)
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
                replace(loaded.model, diagnostic=replace(diagnostic, hits=0, seats=0, unsettled=0))
            assert len(diagnostic.calibration_dates) == 12
            assert diagnostic.early_stopping_dates == loaded.model.early_stopping_dates == ()
            assert loaded.model.logistic is not None and loaded.booster is None
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
                replace(loaded.model, profile="v3")
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
                replace(
                    loaded.model,
                    early_stopping_dates=(loaded.model.fitting_dates[-1] + timedelta(days=1),),
                    diagnostic=replace(diagnostic, early_stopping_dates=(diagnostic.fitting_dates[-1] + timedelta(days=1),)),
                )
        if head.profile == "v3":
            assert loaded.model.logistic is None and loaded.booster is not None
            assert loaded.booster.dump_model()["objective"].startswith("lambdarank")
            assert len(loaded.booster.feature_name()) == 10
            assert tuple(loaded.booster.feature_name()) == TomorrowFeatureNames("v3")
            assert loaded.predict_probability((0.,) * 6 + (float("nan"),) * 4) >= 0
            for invalid in ((0.,) * 6, (float("nan"),) + (0.,) * 9, (0.,) * 9 + (float("inf"),)):
                with pytest.raises(ValueError, match="tomorrow_prediction_features_invalid"):
                    loaded.predict_probability(invalid)
            for partition in (diagnostic, loaded.model):
                assert len(partition.early_stopping_dates) == 20
                assert partition.fitting_dates[-1] < partition.early_stopping_dates[0]
                assert partition.early_stopping_dates[-1] < partition.calibration_dates[0]
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
                replace(loaded.model, profile="v1")
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
                replace(loaded.model, early_stopping_dates=(), diagnostic=replace(diagnostic, early_stopping_dates=()))
        zero = (0.0,) * len(TomorrowFeatureNames(head.profile))
        batch = loaded.predict_probabilities((zero, zero))
        assert len(batch) == 2 and batch[0] == batch[1] and batch[0] is not None
        prediction = batch[0]
        # CPU kernels can accumulate float32 products in different orders for batch sizes one and two.
        tolerance = np.finfo(np.float32).eps if head.profile == "v5" else 1e-12
        assert prediction.target_probability == pytest.approx(loaded.predict_probability(zero), abs=tolerance)
        assert (
            prediction.downside_probability + prediction.neutral_probability + prediction.target_probability
        ) == pytest.approx(1.0)
        events = progress[head.profile]
        assert all(event.strategy is Strategy.TOMORROW for event in events)
        assert [(event.stage, event.state) for event in events if event.state != "running"] == [
            ("training_preparation", "started"), ("training_preparation", "completed"),
            ("history_conversion", "started"), ("history_conversion", "completed"),
            ("model_fit", "started"), ("model_fit", "completed"),
            ("model_calibration", "started"), ("model_calibration", "completed"),
            ("model_evaluation", "started"), ("model_evaluation", "completed"),
            ("final_model_refit", "started"), ("final_model_refit", "completed"),
            ("artifact_publish", "started"), ("artifact_publish", "completed"),
        ]
        scan = next(event for event in events if event.stage == "history_conversion" and event.state == "completed")
        days = 362 if head.profile == "v5" else len(reads[0])
        assert scan.sample_progress is not None
        assert scan.sample_progress.completed_days == scan.sample_progress.total_days == days
        assert scan.sample_progress.processed_rows == days * len(codes)
        assert scan.sample_progress.warmup_rows == (61 if head.profile == "v5" else 20) * len(codes)
        prefix = [
            event.sample_progress for event in events
            if event.sample_progress is not None and event.sample_progress.alignment is not None
        ]
        batches = [event for event in events if event.fit_detail is not None]
        if head.profile == "v5":
            assert loaded.model.tra is not None and loaded.model.tra.architecture.experts == 3
            assert [checkpoint.epoch for checkpoint in diagnostic.checkpoints] == [6, 10]
            for point in diagnostic.checkpoints:
                assert point.mean_return is not None and -0.06 <= point.mean_return <= 0.061
                assert point.seats == 120 and point.unsettled == 0
            with pytest.raises(ValueError, match="tomorrow_epoch_assessment_invalid"):
                replace(diagnostic, checkpoints=diagnostic.checkpoints[1:])
            assert all(item.completed_days == item.processed_rows == 0 and item.total_days == days for item in prefix)
            aligned = prefix[-1].alignment
            assert aligned.completed_days == aligned.total_days == len(dates) - days
            assert aligned.last_date == dates[-days - 1] and aligned.processed_rows == aligned.total_days * len(codes)
            for stage in ("model_fit", "final_model_refit"):
                updates = [event.fit_detail for event in batches if event.stage == stage]
                assert {detail.epoch for detail in updates} == set(range(1, 11))
                assert all(detail.total_epochs == 10 and detail.training_rows == 250 * len(codes) for detail in updates)
                assert updates[0].completed_batches == 0
                assert updates[-1].completed_batches == updates[-1].total_batches > 0
        else:
            assert not diagnostic.checkpoints
            assert not prefix and not batches
        assert any(event.state == "running" and event.completed_units > 0 for event in events)
        events.clear()

    (tmp_path / "v3/tomorrow").rename(tmp_path / (".v3.tomorrow.replaced." + "a" * 32))
    reused = TrainTomorrowProbability(history, tmp_path, **arguments)
    assert len(reads) == 2
    for cold, hot in zip(fitted, reused, strict=True):
        assert hot.result.assessment_rows == cold.result.assessment_rows > 0
        assert hot.result.assessment_positive_rows == cold.result.assessment_positive_rows
        assert hot.result.assessment_brier == cold.result.assessment_brier
        assert hot.result.assessment_hits == cold.result.assessment_hits
        assert hot.result.assessment_seats == cold.result.assessment_seats
        assert hot.result.assessment_unsettled == cold.result.assessment_unsettled
    assert all(head.result.reused for head in reused)
    assert tuple(head.result.diagnostic for head in reused) == tuple(head.result.diagnostic for head in fitted)
    assert tuple(head.result.model_identity for head in reused) == tuple(head.result.model_identity for head in fitted)
    assert all(
        [(event.stage, event.state) for event in events] == [
            ("training_preparation", "started"),
            ("training_preparation", "completed"),
            ("model_reuse", "completed"),
        ] for events in progress.values()
    )

    for profile, old_algorithm in (("v1", "lambdarank"), ("v3", "l2_logistic")):
        metadata_path = tmp_path / profile / "tomorrow" / "metadata.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        contract = TomorrowTrainingContract.from_settings(LoadTomorrowFitSettings(tmp_path, profile))
        counts = dict.fromkeys(("hits", "seats", "unsettled"), 0 if profile == "v1" else None)
        tampered = {**metadata, "diagnostic": {**metadata["diagnostic"], **counts}}
        metadata_path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(ValueError, match="tomorrow_probability_artifact_invalid"):
            ReadTomorrowPublicationIdentity(tmp_path, contract, _TARGET, cancel_requested=lambda: False)
        for partition in (metadata, metadata["diagnostic"]):
            original = partition["early_stopping_dates"]
            partition["early_stopping_dates"] = [] if profile == "v3" else ["2023-01-01"]
            metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
            with pytest.raises(ValueError, match="tomorrow_probability_artifact_date_windows_invalid"):
                ReadTomorrowPublicationIdentity(tmp_path, contract, _TARGET, cancel_requested=lambda: False)
            partition["early_stopping_dates"] = original
        metadata["algorithm"] = old_algorithm
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        with pytest.raises(ValueError, match="tomorrow_probability_artifact_contract_mismatch"):
            ReadTomorrowPublicationIdentity(tmp_path, contract, _TARGET, cancel_requested=lambda: False)

    assert LoadTomorrowProbabilityModel(tmp_path, "v2", _HIGHER_TARGET, project_root=_ROOT) is None
    tree_model = LoadTomorrowProbabilityModel(tmp_path, "v2", _TARGET, project_root=_ROOT)
    assert tree_model is not None
    changed = PublishTomorrowProbabilityModel(tmp_path, replace(tree_model.model, target=_HIGHER_TARGET))
    assert changed != tree_model.identity
    assert LoadTomorrowProbabilityModel(tmp_path, "v2", _TARGET, project_root=_ROOT) is None
    with pytest.raises(ValueError, match="tomorrow_probability_artifact_tree_invalid"):
        PublishTomorrowProbabilityModel(tmp_path, replace(tree_model.model, lightgbm="invalid tree"))
    preserved = LoadTomorrowProbabilityModel(tmp_path, "v2", _HIGHER_TARGET, project_root=_ROOT)
    assert preserved is not None and preserved.identity == changed
    fitting = LoadTomorrowFitSettings(_ROOT, "v2")
    monkeypatch.setattr(
        "trader.training.infra.tomorrow.probability_model.LoadTomorrowFitSettings",
        lambda *_args: replace(fitting, fit_dates=fitting.fit_dates - 1),
    )
    with pytest.raises(ValueError, match="tomorrow_probability_training_contract_mismatch"):
        LoadTomorrowProbabilityModel(tmp_path, "v2", _HIGHER_TARGET, project_root=_ROOT)

    metadata_path = tmp_path / "v2" / "tomorrow" / "metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["history_snapshot_hash"] = "b" * 64
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="tomorrow_probability_artifact_contract_mismatch"):
        LoadTomorrowProbabilityModel(tmp_path, "v2", _HIGHER_TARGET, project_root=_ROOT)


@pytest.mark.parametrize("gap", ("supplier_marked_suspended", "tencent_inferred_suspended", "unknown_missing", "invalid", "absent"))
def test_adjacent_v5_windows_match_complete_rebuild_across_gaps(monkeypatch, gap):
    dates = tuple(
        day for i in range(240)
        if (day := date(2023, 1, 2) + timedelta(days=i)).weekday() < 5
    )
    rows = []
    for index, day in enumerate(dates):
        for stock, code in enumerate(("600001", "300004", "600007")):
            row = _row(day, code, 100 + index / 23 + stock, opening=99 + index / 29)
            if stock == 1 and index in (68, 69, 82):
                if gap == "absent":
                    continue
                if gap == "invalid":
                    row = replace(row, point=replace(row.point, qfq_open=None))
                else:
                    row = replace(row, point=None, cell_status=gap)
            rows.append(row)

    def collect(reuse):
        return _collect_samples(
            rows, dates[3:], len(rows), lambda: None, _TARGET, warmup=61, source_identity="a" * 64,
            alignment_calendar=dates, reuse_sequence_steps=reuse,
        )

    baseline = collect(False)
    step = Mock(wraps=training.CalculatePriceVolumeStep)
    monkeypatch.setattr(training, "CalculatePriceVolumeStep", step)
    trial = collect(True)
    assert step.call_count >= 2 * (len(trial.offsets) - 2)
    assert trial.offsets == baseline.offsets
    assert trial.pending_offsets == baseline.pending_offsets
    assert trial.missing_offsets == baseline.missing_offsets
    for actual, expected in zip(
        (trial.features[:], trial.labels, trial.codes, trial.boards),
        (baseline.features[:], baseline.labels, baseline.codes, baseline.boards), strict=True,
    ):
        assert (actual.shape, actual.dtype, actual.tobytes()) == (expected.shape, expected.dtype, expected.tobytes())


def test_adjacent_v5_windows_cannot_skip_a_missing_market_day():
    dates = tuple(date(2023, 1, 2) + timedelta(days=i) for i in range(70))
    rows = (_row(day, "600001", 100) for day in dates if day != dates[65])
    with pytest.raises(ValueError, match="history_alignment_source_day_missing"):
        _collect_samples(rows, dates, 8, lambda: None, _TARGET, warmup=61, source_identity="a" * 64, reuse_sequence_steps=True)


def test_sequence_ends_on_the_previous_trading_day() -> None:
    first = date(2023, 1, 2)
    dates = tuple(first + timedelta(days=index) for index in range(63))
    closes = (*((100.0,) * 60), 120.0, 160.0, 168.0)
    rows = tuple(
        _row(day, "600001", close, preclose=closes[max(0, index - 1)])
        for index, (day, close) in enumerate(zip(dates, closes, strict=True))
    )
    samples = _collect_samples(rows, dates, 1, lambda: None, _TARGET, warmup=61, source_identity="a" * 64)
    assert samples.features.shape == (1, 366)
    last_close_return = TomorrowFeatureNames("v5").index("sequence_59_close_return")
    assert samples.features[:1][0, last_close_return] == pytest.approx(0.2)
    assert samples.labels[0] == 2


def test_pre_window_alignment_checks_cancellation_without_a_progress_listener() -> None:
    dates = tuple(date(2024, 1, 1) + timedelta(days=index) for index in range(66))
    rows = iter(_row(day, "600001", 100) for day in dates)

    def cancel() -> None:
        raise InterruptedError("cancel alignment")

    with pytest.raises(InterruptedError, match="cancel alignment"):
        _collect_samples(rows, dates[3:], 1, cancel, _TARGET, warmup=61, alignment_calendar=dates)
    assert next(rows).trade_date < dates[3]


@pytest.mark.parametrize(("residue", "expected"), (
    ("v3.tomorrow.replaced", "tomorrow_probability_unresolved_strategy_backup"),
    ("v3.previous", "tomorrow_probability_unresolved_profile_backup"),
    ("v3.d25.replaced", "tomorrow_probability_memory_budget_insufficient"),
    ("v2.tomorrow.replaced", "tomorrow_probability_memory_budget_insufficient"),
))
def test_tomorrow_reuse_precedes_backup_check_but_admission_follows_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, residue: str, expected: str,
) -> None:
    destination = tmp_path / "v3/tomorrow"
    backup = tmp_path / (f".{residue}." + "1" * 32)
    for directory in (destination, backup):
        directory.mkdir(parents=True)
        (directory / "model.json").write_bytes(directory.name.encode())
    dates = tuple(date(2023, 1, 2) + timedelta(days=index) for index in range(346))
    history = Mock(open_dates=dates, source_cutoff=dates[-1], universe_count=6, snapshot_hash="a" * 64)
    current = Mock(identity="c" * 64)
    current.model.history_snapshot_hash = history.snapshot_hash
    current.model.source_cutoff = history.source_cutoff
    current.model.training_calendar = dates
    monkeypatch.setattr("trader.training.infra.tomorrow.training.LoadTomorrowProbabilityModel", lambda *a, **kw: current)

    def run() -> TomorrowProbabilityTrainingResult:
        head, = TrainTomorrowProbability(
            history,
            tmp_path,
            profiles=("v3",),
            prediction_targets=LoadPredictionTargets(_ROOT / "config/strategy.json"),
            project_root=_ROOT,
            cancelled=lambda: False,
            cpu_budget=TrainingCpuBudget(2, TrainingResourceSettingsFixture().cpu),
            memory=TrainingMemoryBudget(1),
            clock=lambda: _TRAINED_AT,
        )
        return head.result

    result = run()
    assert result.reused and result.model_identity == current.identity
    history.snapshot_hash = "b" * 64
    assert run().failure == expected
    history.iter_training_rows.assert_not_called()
    for directory in (destination, backup):
        assert (directory / "model.json").read_bytes() == directory.name.encode()


def test_training_respects_memory_admission_and_cancellation(tmp_path: Path) -> None:
    first = date(2023, 1, 2)
    dates = tuple(first + timedelta(days=index) for index in range(346))
    # Reserve/check must run before touching the reader or publishing the model.
    history = SimpleNamespace(open_dates=dates, source_cutoff=dates[-1], universe_count=6, snapshot_hash="a" * 64)
    budget = TrainingCpuBudget(2, TrainingResourceSettingsFixture().cpu)
    targets = LoadPredictionTargets(_ROOT / "config/strategy.json")
    progress = []
    blocked, = TrainTomorrowProbability(
        history, tmp_path, profiles=("v3",), prediction_targets=targets, project_root=_ROOT,
        cancelled=lambda: False, cpu_budget=budget, memory=TrainingMemoryBudget(1),
        progress=lambda _profile, event: progress.append(event), clock=lambda: _TRAINED_AT,
    )
    assert blocked.result.failure == "tomorrow_probability_memory_budget_insufficient"
    assert [(event.stage, event.state) for event in progress] == [
        ("training_preparation", "started"), ("training_preparation", "failed"),
    ]
    with pytest.raises(InterruptedError, match="training_cancelled"):
        TrainTomorrowProbability(
            history, tmp_path, profiles=("v3",), prediction_targets=targets, project_root=_ROOT,
            cancelled=lambda: True, cpu_budget=budget, memory=TrainingMemoryBudget(2**20), clock=lambda: _TRAINED_AT,
        )
    assert LoadTomorrowProbabilityModel(tmp_path, "v3", _TARGET, project_root=_ROOT) is None


@pytest.mark.parametrize("missing", ("unknown_missing", "tencent_inferred_suspended", "supplier_marked_suspended"))
def test_v5_gap_features_match_serving_without_changing_raw_target(missing):
    dates = tuple(date(2024, 1, 1) + timedelta(days=n) for n in range(63))
    rows, cells = [], []
    for n, day in enumerate(dates):
        if n in (30, 62):
            rows.append(replace(_row(day, "600001", 100), cell_status=missing, point=None))
            raw = PublishedHistorySide(
                "600001", day, "unadjusted", None, None, None, None, None, None, None, None, None, "suspended",
            ) if missing == "supplier_marked_suspended" else None
            cells.append(PublishedHistoryCell("600001", day, missing, raw, replace(raw, adjustment="qfq") if raw else None))
        else:
            rows.append(_row(day, "600001", 100))
            raw = PublishedHistorySide(
                "600001", day, "unadjusted", 100, 101, 99, 100, 10000, 20000000, 100, 0, 1, "trading",
            )
            cells.append(PublishedHistoryCell("600001", day, "complete", raw, replace(
                raw, adjustment="qfq", preclose=None, pct_change=None, turnover=None,
            )))
    samples = _collect_samples(rows, dates, 1, lambda: None, _TARGET, warmup=61, source_identity="a" * 64)
    online = BuildAlignedHistoryBars(PublishedHistoryWindow("600001", tuple(cells[:61])), dates[:61])
    sequence, = _model_sequences("600001", online.bars, dates[:61], "a" * 64)
    assert samples.features.shape == (1, 366)
    assert samples.features[:1][0, 6:] == pytest.approx(sequence.values)
    assert math.isnan(samples.labels[0])


def test_short_input_blocks_before_scanning_and_hard_capacity_isolated(tmp_path):
    dates = tuple(date(2023, 1, 1) + timedelta(days=n) for n in range(800))
    scans = []

    def rows(selected):
        scans.append(selected)
        yield from ()

    history = SimpleNamespace(open_dates=dates, source_cutoff=dates[-1], universe_count=2, snapshot_hash="a" * 64, iter_training_rows=rows)
    resources = dict(
        prediction_targets=LoadPredictionTargets(_ROOT / "config/strategy.json"), project_root=_ROOT,
        cancelled=lambda: False, cpu_budget=TrainingCpuBudget(2, TrainingResourceSettingsFixture().cpu),
        memory=TrainingMemoryBudget(2 * 300 * 360), clock=lambda: _TRAINED_AT,
    )
    heads = TrainTomorrowProbability(history, tmp_path, profiles=("v1", "v2", "v3"), **resources)
    assert [head.result.failure for head in heads] == [
        "tomorrow_insufficient_training_dates", "tomorrow_insufficient_training_dates", "tomorrow_probability_memory_budget_insufficient",
    ]
    assert scans == [dates[-301:]]
    history.open_dates = dates[-300:]
    scans.clear()
    heads = TrainTomorrowProbability(history, tmp_path, profiles=("v1", "v3"), **resources)
    for head, required in zip(heads, (301, 346), strict=True):
        assert head.result.failure == "tomorrow_insufficient_training_dates" and not scans
        assert (head.result.window_shortfall.required_days, head.result.window_shortfall.available_days) == (required, 300)
        assert not (tmp_path / head.profile / "tomorrow" / "model.json").exists()


def test_mixed_width_samples_split_when_only_the_combined_matrix_exceeds_budget(tmp_path):
    dates = tuple(date(2023, 1, 1) + timedelta(days=n) for n in range(800))
    scans = []

    def rows(selected):
        scans.append(selected)
        yield from ()

    config = json.loads((_ROOT / "config/training.json").read_text(encoding="utf-8"))
    next(profile for profile in config["profiles"] if profile["profile"] == "v1")["fit_dates"] = 500
    (tmp_path / "config").mkdir()
    (tmp_path / "config/training.json").write_text(json.dumps(config), encoding="utf-8")
    history = SimpleNamespace(
        open_dates=dates, source_cutoff=dates[-1], universe_count=2, snapshot_hash="a" * 64, iter_training_rows=rows,
    )
    heads = TrainTomorrowProbability(
        history, tmp_path, profiles=("v1", "v3"), project_root=tmp_path,
        prediction_targets=LoadPredictionTargets(_ROOT / "config/strategy.json"),
        cancelled=lambda: False, cpu_budget=TrainingCpuBudget(2, TrainingResourceSettingsFixture().cpu),
        memory=TrainingMemoryBudget(420_000), clock=lambda: _TRAINED_AT,
    )
    assert scans == [dates[-551:], dates[-346:]]
    assert all(head.result.failure == "tomorrow_insufficient_training_dates" for head in heads)
