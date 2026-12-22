"""Exact values, bounded validation reuse and restoration of diagnostic-only hooks."""

from tests.helpers.training.training_resources import TrainingSampleSettingsFixture

import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from decimal import localcontext
from math import inf, nextafter

import pytest

from scripts.training.samples.computation_candidates import ProjectComputationCandidate, UseComputationCandidate
from trader.recommendation.domain.market.feature_contracts import CalculateProfileQfqAlpha, QfqPriceAnchors
from trader.training.infra import sample_builder, sample_index, sample_schema
from trader.training.infra.sample_sequences import SampleSequenceLayout


def _bits(values):
    return tuple((item.feature_id.value, None if item.value is None else struct.pack("!d", item.value)) for item in values)


def test_d25_ratio_preserves_label_boundaries_and_restores_after_cancellation():
    from trader.recommendation.domain.outcomes.prediction_target import EvaluatePredictionTarget, PredictionTarget
    from trader.recommendation.domain.publication.models import Strategy
    from trader.training.infra.d25 import labels

    def evaluate(case):
        threshold, signal, closes = case
        return labels.D25HitLabel(PredictionTarget(Strategy.D25, threshold), signal, closes)

    cases = [
        (100, 100, (100, 101, 101, last))
        for last in (102, nextafter(102, -inf), nextafter(102, inf), None, 0, -1, inf, float("nan"))
    ] + [
        (150, 100, (100, 101, 101, 102)), (0, 0.125, (0.1, 0.2, 0.125, 0.075)),
        (100, 1e-20, (1e-20, 1.01e-20, 1.01e-20, 1.02e-20)),
        (100, None, (100,) * 4), (100, 100, (100,) * 3), (100, 0, (100,) * 4),
    ]
    expected = list(map(evaluate, cases))
    assert expected[:3] == [1, 0, 1]
    with pytest.raises(InterruptedError), UseComputationCandidate("d25_ratio") as counts:
        assert labels.EvaluatePredictionTarget is not EvaluatePredictionTarget
        with localcontext() as context:
            context.prec = 3
            assert list(map(evaluate, cases)) == expected
        with ThreadPoolExecutor(max_workers=4) as workers:
            assert list(workers.map(evaluate, cases)) == expected
        raise InterruptedError("fixture")
    assert labels.EvaluatePredictionTarget is EvaluatePredictionTarget
    report = ProjectComputationCandidate(counts)
    assert report["d25_label_calls"] == 2 * len(cases)
    assert len(report["candidate_source_hash"]) == 64
    assert report["production_enabled"] is report["performance_evidence"] is False


@pytest.mark.parametrize("horizons", ((20, 40, 60), (20, 40, 60, 120, 250)))
@pytest.mark.parametrize("price", (10.0, 0.0, -0.0, -1.0, None, float("nan"), float("inf")))
def test_indexed_anchors_preserve_every_value_missing_mask_and_feature_identity(horizons, price):
    anchors = QfqPriceAnchors(price, tuple((h, price if h == 5 else 2.5 + h / 100) for h in (1, 3, 5, *horizons)))
    expected = _bits(CalculateProfileQfqAlpha(anchors, horizons))
    original = sample_builder.CalculateProfileQfqAlpha
    with UseComputationCandidate("indexed_anchors") as counts:
        actual = sample_builder.CalculateProfileQfqAlpha(anchors, horizons)
        assert _bits(actual) == expected
        assert _bits(sample_builder.CalculateProfileQfqAlpha(anchors=anchors, momentum_horizons=horizons)) == expected
        assert counts.indexed_anchor_calls == 2
    assert sample_builder.CalculateProfileQfqAlpha is original


def test_schema_cache_keeps_column_order_layout_and_format_checks_and_is_bounded():
    names = ("alpha", "momentum")
    expected = sample_schema.SampleFeatureHash(names, None)
    layout = SampleSequenceLayout(1, 1, 1)
    with UseComputationCandidate("schema_cache") as counts:
        assert sample_schema.SampleFeatureHash(names, None) == expected
        assert sample_index.SampleFeatureHash(names, None) == expected
        assert counts.schema_requests == 2 and counts.schema_computations == 1
        assert sample_schema.SampleFeatureHash(tuple(reversed(names)), None) != expected
        assert sample_schema.SampleFeatureHash(names, layout) != expected
        for _ in range(2):
            with pytest.raises(ValueError):
                sample_schema.SampleFeatureHash(("trade_date",), None)
        assert counts.schema_computations == 5
        for number in range(65):
            sample_schema.SampleFeatureHash((f"factor_{number}",), None)
        before = counts.schema_computations
        assert sample_index.SampleFeatureHash(names, None) == expected
        assert counts.schema_computations == before + 1


def test_layout_scalar_types_cannot_collide_in_validation_cache():
    names = ("alpha", "momentum")
    layouts = (SampleSequenceLayout(1, 1, 1), SampleSequenceLayout(True, 1, 1), SampleSequenceLayout(1.0, 1, 1))
    expected = tuple(sample_schema.SampleFeatureHash(names, layout) for layout in layouts)
    assert len(set(expected)) == 3
    with UseComputationCandidate("schema_cache") as counts:
        assert tuple(sample_schema.SampleFeatureHash(names, layout) for layout in layouts) == expected
        assert counts.schema_computations == 3


@pytest.mark.parametrize("failure", (RuntimeError, InterruptedError, KeyboardInterrupt))
def test_failure_restores_all_hooks_and_drops_job_local_schema_cache(failure):
    original = (sample_builder.CalculateProfileQfqAlpha, sample_schema.SampleFeatureHash, sample_index.SampleFeatureHash)
    with pytest.raises(failure), UseComputationCandidate("combined"):
        sample_schema.SampleFeatureHash(("alpha",), None)
        raise failure("fixture")
    assert (sample_builder.CalculateProfileQfqAlpha, sample_schema.SampleFeatureHash, sample_index.SampleFeatureHash) == original
    with UseComputationCandidate("schema_cache") as counts:
        sample_schema.SampleFeatureHash(("alpha",), None)
        assert counts.schema_computations == 1


def test_hooks_are_rejected_outside_serial_worker_and_unknown_candidate():
    def enter():
        with UseComputationCandidate("combined"):
            pytest.fail("worker-thread hook admitted")

    with ThreadPoolExecutor(max_workers=1) as executor, pytest.raises(ValueError, match="serial_worker"):
        executor.submit(enter).result(timeout=2)
    with pytest.raises(ValueError, match="candidate_invalid"), UseComputationCandidate("unknown"):
        pass


@pytest.mark.parametrize("failed_worker", (False, True))
def test_job_scope_counts_concurrent_profiles_and_restores_after_worker_failure(failed_worker):
    anchors = QfqPriceAnchors(10.0, ((1, 9.0), (3, 8.0), (5, 7.0), (20, 6.0)))
    expected = (_bits(CalculateProfileQfqAlpha(anchors, (20,))), sample_schema.SampleFeatureHash(("alpha",), None))
    originals = (sample_builder.CalculateProfileQfqAlpha, sample_schema.SampleFeatureHash, sample_index.SampleFeatureHash)

    def calculate(number):
        if failed_worker and number == 2:
            raise InterruptedError("profile cancelled")
        values = sample_builder.CalculateProfileQfqAlpha(anchors, (20,))
        first = sample_schema.SampleFeatureHash(("alpha",), None)
        assert sample_index.SampleFeatureHash(("alpha",), None) == first
        return _bits(values), first

    with pytest.raises(InterruptedError) if failed_worker else nullcontext():
        with UseComputationCandidate("combined") as counts, ThreadPoolExecutor(max_workers=4) as workers:
            assert all(result == expected for result in workers.map(calculate, range(128)))
            assert counts.indexed_anchor_calls == 128 and counts.schema_requests == 256
            assert 1 <= counts.schema_computations <= 4
    assert (sample_builder.CalculateProfileQfqAlpha, sample_schema.SampleFeatureHash, sample_index.SampleFeatureHash) == originals


def test_nonmatching_populations_are_never_shared_and_raw_formula_owns_the_calculation():
    from scripts.training.samples.computation_candidates import _IndexedPriceAnchors

    first = QfqPriceAnchors(10.0, ((1, 9.0), (3, 8.0), (5, 7.0), (20, 6.0)))
    second = QfqPriceAnchors(10.0, ((1, 8.0), (3, 7.0), (5, 6.0), (20, 5.0)))
    with UseComputationCandidate("combined"):
        assert _bits(sample_builder.CalculateProfileQfqAlpha(first, (20,))) == _bits(CalculateProfileQfqAlpha(first, (20,)))
        assert _bits(sample_builder.CalculateProfileQfqAlpha(second, (20,))) == _bits(CalculateProfileQfqAlpha(second, (20,)))
    cached = _IndexedPriceAnchors(first.current_close, first.lagged_closes)
    with pytest.raises(TypeError):
        cached._prices[1] = 100.0


@pytest.mark.parametrize("profile_id", ("v2", "v3", "v5"))
def test_full_fixture_sample_rows_partitions_and_sequences_match_baseline(tmp_path, profile_id):
    from tests.helpers.shared.configuration import SQLitePolicyFixture
    from tests.helpers.training.synthetic_history import BuildTrainingHistory
    from trader.recommendation.domain.publication.models import Strategy
    from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
    from trader.infra.sqlite_connection import SQLiteConnectionOptions, SQLiteSession
    from trader.training.application.tomorrow_training import TomorrowTrainingWindow
    from trader.training.domain.training_dates import BuildTrainingDateSplit
    from trader.training.infra.d25.v2.contracts import V2_D25_PROFILE
    from trader.training.infra.d25.v3.contracts import V3_D25_PROFILE
    from trader.training.infra.d25.v5.contracts import V5_D25_PROFILE
    from trader.training.infra.training_settings import LoadD25TrainingSettings
    from pathlib import Path

    history = BuildTrainingHistory(tmp_path / "history")
    profile = {"v2": V2_D25_PROFILE, "v3": V3_D25_PROFILE, "v5": V5_D25_PROFILE}[profile_id]
    settings = LoadD25TrainingSettings(Path(__file__).resolve().parents[4], profile_id)
    split = BuildTrainingDateSplit(
        history.snapshot.calendar.open_dates,
        parent_manifest_hash=history.snapshot.snapshot_hash,
        fit_dates=settings.fit_dates,
        history_sessions=profile.history_sessions,
        early_stopping_sessions=20,
        recent_fit=profile.profile_id in ("v3", "v5"),
        history_excludes_signal=profile.algorithm == "tcn",
    )
    results = []
    for label in ("baseline", "combined", "d25_ratio"):
        path = tmp_path / (label + ".sqlite3")
        layout = SampleSequenceLayout(5, 60, 6) if profile.algorithm == "tcn" else None
        with UseComputationCandidate(label), sample_index.SQLiteTrainingSampleIndex(
            path, profile.heads[0].feature_manifest.names, sequence_layout=layout, sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(),
        ) as index:
            sample_builder.BuildTrainingSamples(sample_builder.TrainingSampleBuildRequest(
                history, history.snapshot.training_codes, TomorrowTrainingWindow(split), index, profile,
                d25_target=PredictionTarget(Strategy.D25, 100),
            ))
        with SQLiteSession(path, SQLiteConnectionOptions(read_only=True), sqlite_policy=SQLitePolicyFixture()) as connection:
            tables = tuple(row[0] for row in connection.run("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"))
            contents = tuple((table, tuple(tuple(row) for row in connection.run('SELECT * FROM "' + table + '"'))) for table in tables)
        results.append(contents)
    assert results[0] == results[1] == results[2]
    assert any(table == "samples" and rows for table, rows in results[0])


def test_existing_worker_projects_candidate_counts_without_claiming_performance(tmp_path, monkeypatch):
    from scripts.training.samples import sample_comparison_worker
    from tests.helpers.shared.configuration import SQLitePolicyFixture

    def construct(*_args, **_kwargs):
        assert _kwargs["medium"] == "ssd" and _kwargs["profile_functions"] is False
        sample_schema.SampleFeatureHash(("alpha",), None)
        sample_index.SampleFeatureHash(("alpha",), None)
        sample_builder.CalculateProfileQfqAlpha(QfqPriceAnchors(10.0, ((1, 9.0),)), ())
        return {"fixture": True, "models_trained": 0}

    monkeypatch.setattr(sample_comparison_worker, "_construct_samples", construct)
    report = sample_comparison_worker._measure_feature_construction(
        tmp_path, tmp_path / "output", 6, 2000, medium="ssd",
        sqlite_policy=SQLitePolicyFixture(), computation_candidate="combined"
    )
    assert report["computation_candidate"] == {
        "name": "combined", "indexed_anchor_calls": 1, "schema_requests": 2, "schema_computations": 1,
        "schema_cache_capacity": 64, "production_enabled": False, "performance_evidence": False,
    }
