from __future__ import annotations

from tests.helpers.training.training_resources import TrainingSampleSettingsFixture

from tests.helpers.shared.configuration import SQLitePolicyFixture
from tests.helpers.training.current_industry import CurrentIndustrySnapshotFixture

import json


import shutil


from contextlib import contextmanager

from dataclasses import replace
from datetime import timedelta


from pathlib import Path

import pytest
import numpy as np



from trader.infra.process_lock import ProcessLock
from trader.download.domain.baostock_daily import BaoStockCalendar

from trader.infra.serialization.canonical import CanonicalValue, ContentHash

from trader.recommendation.application.ports.loaded_profile import ModelInput

from trader.recommendation.domain.market.v1.features import CalculateLearnedRankFeatures

from trader.recommendation.domain.publication.models import Strategy

from trader.training.infra.research.close_return.scoring import LoadDiagnosticScoringProfile, DiagnosticScoringUnavailableError

from trader.training.domain.v1.learned_rank import (
    BuildLearnedRankDateSplit,
    LearnedRankFinalHead,
    LearnedRankFinalPair,
    LearnedRankHead,
    LearnedRankPair,
    LearnedRankRelevance,
)
from trader.training.domain.final_fit import FINAL_FIT_CONTRACT


from trader.training.entrypoints.profile_training import ProjectLearnedRankTrainingResult
from trader.training.infra.d25.model_document import D25MetadataContractError, EncodeD25MetadataDocument
from trader.training.infra.model_bundles.bundle_codec import ModelBundleIntegrityError


from trader.training.infra.d25.v1.models import (
    LearnedRankPredictor,
    LoadV1ScoringProfile,
    PublishLearnedRankPair,
    ReadLearnedRankPair,
    ReadV1PublicationIdentities,
)

from trader.training.infra.d25.v1.samples import (
    BuildLearnedRankSamples,
    LearnedRankMatrixRequest,
    LearnedRankSampleIndex,
)

from trader.training.infra.d25.v1.training import InspectV1Training, RunV1Training
from trader.training.infra.d25.v1 import training as v1_training

from tests.helpers.training.profiles.v1.learned_rank_training import (
    _History,
    _settings,
    reusable_pair as reusable_pair,
)


@pytest.mark.parametrize("phase", ("previous", "staging"))
def test_v1_publication_cleanup_preserves_unknown_content(tmp_path, monkeypatch, caplog, reusable_pair, phase):
    from trader.training.infra.d25.v1 import models

    source, _ = reusable_pair
    root = tmp_path / "models"
    shutil.copytree(source, root)
    pair = ReadLearnedRankPair(root)
    preserved = []

    def remember(directory):
        (directory / "operator.txt").write_text("keep operator content", encoding="utf-8")
        preserved.append((directory, {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}))

    if phase == "previous":
        rename = models.os.replace

        def commit(source, destination):
            rename(source, destination)
            if Path(destination) == root / "v1":
                previous, = root.glob(".v1.previous.*")
                remember(previous)

        monkeypatch.setattr(models.os, "replace", commit)
        PublishLearnedRankPair(root, pair)
        assert "V1 previous model directory cleanup failed" in caplog.text
    else:
        write = models.AtomicWriteJson

        def interrupt(path, value):
            write(path, value)
            remember(Path(path).parent.parent)
            raise OSError("controlled copy failure")

        monkeypatch.setattr(models, "AtomicWriteJson", interrupt)
        with pytest.raises(ValueError, match="model publication recovery"):
            PublishLearnedRankPair(root, pair)

    assert ReadLearnedRankPair(root) == pair
    assert len(preserved) == 1
    directory, expected = preserved[0]
    assert {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()} == expected
    if phase == "previous":
        formal = {path.relative_to(root / "v1"): path.read_bytes() for path in (root / "v1").rglob("*") if path.is_file()}
        with pytest.raises(ValueError, match="unresolved previous directory"):
            PublishLearnedRankPair(root, pair)
        assert ReadLearnedRankPair(root) == pair
        assert {path.relative_to(root / "v1"): path.read_bytes() for path in (root / "v1").rglob("*") if path.is_file()} == formal
        assert {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()} == expected
        assert tuple(root.glob(".v1.previous.*")) == (directory,)
        assert not tuple(path for path in root.glob(".v1.publication.*") if path.name != ".v1.publication.lock")


def test_matching_v1_pair_reuses_without_scanning_fitting_or_republishing(tmp_path, monkeypatch, reusable_pair):
    root, original = reusable_pair
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    before = {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")}
    history = _History()
    monkeypatch.setattr(history, "iter_training_rows", lambda _dates: pytest.fail("cache hit scanned history"))
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.BuildLearnedRankSamples",
        lambda *args, **kwargs: pytest.fail("cache hit rebuilt samples"),
    )
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.FitLearnedRankHead",
        lambda *args, **kwargs: pytest.fail("cache hit fitted model"),
    )
    result = RunV1Training(
        lambda: history,
        model_root,
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.reused and result.heads == original.heads and result.run_id == original.run_id
    assert not (tmp_path / "samples").exists()
    assert {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")} == before
    first, repeated = ProjectLearnedRankTrainingResult(original), ProjectLearnedRankTrainingResult(result)
    assert repeated["reused"] is True and repeated["heads"] == first["heads"]


@pytest.mark.parametrize(
    "changed",
    (
        "settings",
        "snapshot_hash",
        "industry_snapshot",
        "source_identity_hash",
        "calendar_hash",
        "input_descriptor_hash",
        "training_codes",
        "label_cutoff",
        "listing_intervals",
        "implementation",
        "dependency",
        "split",
        "missing",
        "corrupt",
        "legacy",
    ),
)
def test_v1_reuse_rejects_any_changed_identity_or_invalid_head(tmp_path, monkeypatch, reusable_pair, changed):
    root, _ = reusable_pair
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    history, settings = _History(), _settings()
    if changed == "settings":
        settings = replace(settings, boosting_rounds=settings.boosting_rounds + 1)
    elif changed in {"snapshot_hash", "source_identity_hash", "calendar_hash", "input_descriptor_hash"}:
        history.snapshot = replace(history.snapshot, **{changed: "e" * 64})
    elif changed == "training_codes":
        codes = history.codes[:-1]
        history.snapshot = replace(
            history.snapshot, training_codes=codes, industry_snapshot=history.snapshot.industry_snapshot.project(codes),
        )
    elif changed == "industry_snapshot":
        history.snapshot = replace(
            history.snapshot, industry_snapshot=CurrentIndustrySnapshotFixture(history.codes, sectors=(("C39", "计算机、通信和其他电子设备制造业"),)),
        )
    elif changed == "label_cutoff":
        history.snapshot = replace(history.snapshot, label_cutoff=history.dates[-3])
    elif changed == "listing_intervals":
        history.snapshot = replace(history.snapshot, listing_intervals=((history.codes[0], history.dates[0], None),))
    elif changed == "implementation":
        monkeypatch.setattr(
            "trader.training.infra.d25.v1.training.TrainingImplementationIdentity", lambda: "e" * 64
        )
    elif changed == "dependency":
        monkeypatch.setattr("trader.training.infra.d25.v1.training.version", lambda _name: "changed")
    elif changed == "split":
        pair = ReadLearnedRankPair(model_root)
        split = BuildLearnedRankDateSplit(history.dates, replace(settings, fit_dates=29), maturity_sessions=1)
        with pytest.raises(ValueError, match="final-fit evidence"):
            replace(pair.heads[0], split=split)
        settings = replace(settings, fit_dates=29)
    elif changed == "missing":
        (model_root / "v1/d25/model.json").unlink()
    elif changed == "corrupt":
        (model_root / "v1/tomorrow/model.json").write_text("{}", encoding="utf-8")
    else:
        for strategy in ("tomorrow", "d25"):
            path = model_root / "v1" / strategy / "metadata.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            del document["training_input"]["training_identity_hash"]
            del document["content_hash"]
            document["content_hash"] = ContentHash(document)
            path.write_text(json.dumps(document), encoding="utf-8")
    assert InspectV1Training(history, model_root, settings) is None


def test_v1_semantically_unchanged_industry_refresh_keeps_model_reusable(reusable_pair):
    model_root, original = reusable_pair
    history = _History()
    before = history.snapshot
    industry = before.industry_snapshot
    refreshed = replace(
        industry, observed_at=industry.observed_at + timedelta(days=1),
        refresh_after=industry.refresh_after + timedelta(days=1), publication_hash="e" * 64,
    )
    history.snapshot = replace(before, industry_snapshot=refreshed)
    assert history.snapshot.snapshot_hash == before.snapshot_hash
    assert history.snapshot.training_input_hash == before.training_input_hash
    reused = InspectV1Training(history, model_root, _settings())
    assert reused is not None and reused.reused and reused.heads == original.heads


def test_v1_cache_inspection_propagates_cancellation_and_publication_busy(tmp_path, reusable_pair):
    root, _ = reusable_pair
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    checks = 0

    def cancelled():
        nonlocal checks
        checks += 1
        return checks >= 2

    with pytest.raises(InterruptedError):
        InspectV1Training(_History(), model_root, _settings(), cancel_requested=cancelled)
    with ProcessLock(model_root / ".v1.publication.lock"), pytest.raises(RuntimeError, match="publication_busy"):
        InspectV1Training(_History(), model_root, _settings())


def test_v1_reserves_shared_matrices_and_releases_memory_before_publishing(tmp_path, monkeypatch):
    import trader.training.infra.d25.v1.training as training

    leases = []
    reserved_leases = []

    class Budget:
        @contextmanager
        def reserve(self, required_bytes, heartbeat):
            heartbeat()
            assert not reserved_leases
            reserved_leases.append(required_bytes)
            leases.append(required_bytes)
            try:
                yield
            finally:
                reserved_leases.clear()

    original_fit, original_refit, original_publish = (
        training.FitLearnedRankHead, training.RefitLearnedRankHead, training.PublishLearnedRankPair,
    )
    final_fits = []

    def fit(*args, **kwargs):
        assert len(reserved_leases) == 1
        return original_fit(*args, **kwargs)

    def publish(*args, **kwargs):
        assert not reserved_leases
        return original_publish(*args, **kwargs)

    def refit(diagnostic, plan, matrix, settings, **kwargs):
        assert len(reserved_leases) == 1
        assert tuple(sorted(set(matrix.dates))) == plan.fit_dates
        history = _History()
        position = history.dates.index(matrix.dates[0])
        expected = CalculateLearnedRankFeatures(
            tuple(history.point(day, 0) for day in range(position - settings.history_sessions, position))
        )
        assert tuple(matrix.features[0]) == pytest.approx(expected)
        final_fits.append(plan)
        return original_refit(diagnostic, plan, matrix, settings, **kwargs)

    monkeypatch.setattr(training, "FitLearnedRankHead", fit)
    monkeypatch.setattr(training, "RefitLearnedRankHead", refit)
    monkeypatch.setattr(training, "PublishLearnedRankPair", publish)
    result = RunV1Training(
        _History,
        tmp_path / "models",
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(),
        memory_admission=Budget(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready" and len(leases) == 1 and not reserved_leases
    assert len(final_fits) == 2
    assert leases == [max(
        sum(item.rows for item in result.coverage if item.strategy is strategy and item.partition != "final_fitting")
        for strategy in (Strategy.TOMORROW, Strategy.D25)
    ) * 512 + 256 * 1024**2]


def test_recent_split_matures_labels_and_never_overlaps_partitions() -> None:
    history = _History()
    split = BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=5)
    assert split.validation[-1] == history.dates[-6]
    assert split.feature_cutoff == history.dates[-7]
    for before, after in zip(
        (split.fitting, split.early_stopping, split.calibration),
        (split.early_stopping, split.calibration, split.validation),
        strict=True,
    ):
        assert history.dates.index(after[0]) - history.dates.index(before[-1]) == 6
    with pytest.raises(ValueError, match="calendar_insufficient"):
        BuildLearnedRankDateSplit(history.dates[:270], _settings(), maturity_sessions=5)
    assert LearnedRankRelevance((2, 2, 2)) == (2, 2, 2)
    assert LearnedRankRelevance((2,)) == (2,)
    assert LearnedRankRelevance((1, 1, 3, 4, 5)) == (0, 0, 2, 3, 4)


def test_final_heads_fit_latest_raw_features_and_keep_distinct_diagnostic_evidence(reusable_pair):
    root, result = reusable_pair
    history, settings = _History(), _settings()
    pair = ReadLearnedRankPair(root)
    assert isinstance(pair, LearnedRankFinalPair)
    assert pair.calendar_dates == history.dates
    projected = ProjectLearnedRankTrainingResult(result)
    for head, summary in zip(pair.heads, projected["heads"], strict=True):
        assert isinstance(head, LearnedRankFinalHead) and type(head.diagnostic) is LearnedRankHead
        last = len(history.dates) - 1 - head.final_fit.maturity_sessions
        assert head.final_fit.fit_dates == history.dates[last - settings.fit_dates + 1:last + 1]
        assert head.final_fit.fit_dates[-1] == head.split.label_cutoff
        assert head.final_fit.fit_dates[-1] > head.diagnostic.split.fitting[-1]
        assert head.content_hash != head.diagnostic.content_hash
        assert head.training_contract_hash != head.diagnostic.training_contract_hash
        assert head.validation == head.diagnostic.validation
        assert head.calibration_intercept == head.diagnostic.calibration_intercept
        assert head.calibration_slope == head.diagnostic.calibration_slope
        assert head.rank_iterations <= head.diagnostic.rank_iterations
        raw = np.asarray([
            CalculateLearnedRankFeatures(tuple(history.point(day, code_index) for day in range(position - settings.history_sessions, position)))
            for position in range(last - settings.fit_dates + 1, last + 1)
            for code_index in range(len(history.codes))
        ])
        means, scales = raw.mean(axis=0), raw.std(axis=0)
        scales[scales < 1e-12] = 1.0
        assert head.transformer_means == pytest.approx(means)
        assert head.transformer_scales == pytest.approx(scales)
        assert head.transformer_means != head.diagnostic.transformer_means
        assert head.ridge_coefficients != head.diagnostic.ridge_coefficients
        metadata = json.loads((root / "v1" / head.strategy.value / "metadata.json").read_text(encoding="utf-8"))
        assert "schema_version" not in metadata
        report = metadata["validation_report"]
        assert report["diagnostic_head"] == CanonicalValue(head.diagnostic)
        assert report["diagnostic_head_hash"] == head.diagnostic.content_hash
        assert report["calibration_source_model_hash"] == head.diagnostic.content_hash
        assert report["evaluation_scope"] == "independent_pre_refit_model"
        assert report["calibration_transfer"] is True and report["final_model_unseen_validation_passed"] is False
        assert report["selected_rank_iterations"] == head.diagnostic.rank_iterations
        assert report["final_rank_iterations"] == head.rank_iterations
        assert LearnedRankPredictor(head.diagnostic).model_hash == head.diagnostic.content_hash
        assert summary["source_cutoff"] == history.dates[-1].isoformat()
        assert summary["label_cutoff"] == head.split.label_cutoff.isoformat()
        assert summary["final_fit_start"] == history.dates[last - settings.fit_dates + 1].isoformat()
        assert summary["final_fit_end"] == history.dates[last].isoformat()
        assert summary["final_fit_sessions"] == settings.fit_dates
        assert summary["diagnostic_fit_start"] == head.diagnostic.split.fitting[0].isoformat()
        assert summary["diagnostic_fit_end"] == head.diagnostic.split.fitting[-1].isoformat()
        assert summary["calibration_start"] == head.diagnostic.split.calibration[0].isoformat()
        assert summary["calibration_end"] == head.diagnostic.split.calibration[-1].isoformat()
        assert summary["diagnostic_validation_start"] == head.diagnostic.split.validation[0].isoformat()
        assert summary["diagnostic_validation_end"] == head.diagnostic.split.validation[-1].isoformat()
        assert summary["diagnostic_maturity_sessions"] == head.diagnostic.split.maturity_sessions
        assert summary["diagnostic_fit_end"] < summary["calibration_start"] < summary["diagnostic_validation_start"]
        assert summary["final_fit_end"] == summary["label_cutoff"] < summary["source_cutoff"]
        assert summary["evaluation_model_role"] == "pre_refit_diagnostic"
        assert summary["final_model_unseen_validation_passed"] is False


def test_old_diagnostic_pair_is_rejected_and_cannot_reuse_as_final(tmp_path, reusable_pair):
    root, _ = reusable_pair
    final = ReadLearnedRankPair(root)
    assert isinstance(final, LearnedRankFinalPair)
    old = LearnedRankPair(
        final.training_input_hash, final.source_identity_hash, final.calendar_hash, final.source_cutoff,
        final.settings, (final.heads[0].diagnostic, final.heads[1].diagnostic), final.training_identity_hash,
        price_snapshot_hash=final.price_snapshot_hash, industry_snapshot=final.industry_snapshot,
    )
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    for head in old.heads:
        directory = model_root / "v1" / head.strategy.value
        document = json.loads((directory / "model.json").read_text(encoding="utf-8"))
        model = document["utility"] if head.strategy is Strategy.D25 else document
        metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
        values = CanonicalValue(head)
        model["schema_version"] = "learned_rank_head_model"
        model["pair_content_hash"], model["head_content_hash"] = old.content_hash, head.content_hash
        model["components"] = {key: values[key] for key in model["components"]}
        model["content_hash"] = ContentHash({key: value for key, value in model.items() if key != "content_hash"})
        metadata["schema_version"] = "learned_rank_head_metadata"
        metadata["pair_content_hash"], metadata["head_content_hash"] = old.content_hash, head.content_hash
        metadata["model_hash"], metadata["contract_hash"] = model["content_hash"], old.contract_hash
        metadata["training_input"] = {
            key: values[key] if key in values else value
            for key, value in metadata["training_input"].items() if key not in {"calendar_dates", "final_fit"}
        }
        metadata["validation_report"] = {
            key: value for key, value in metadata["validation_report"].items()
            if key in {"validation", "production_authority", "prediction_return_validation_passed",
                       "point_in_time_parity", "feature_anchor", "label_anchor"}
        }
        metadata["content_hash"] = ContentHash({key: value for key, value in metadata.items() if key != "content_hash"})
        (directory / "model.json").write_text(json.dumps(document), encoding="utf-8")
        (directory / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="identity"):
        ReadLearnedRankPair(model_root)
    with pytest.raises(ValueError, match="identity"):
        ReadV1PublicationIdentities(model_root, cancel_requested=lambda: False)
    with pytest.raises(ValueError, match="identity"):
        LoadV1ScoringProfile(model_root)
    for strategy in ("tomorrow", "d25"):
        metadata = json.loads((model_root / "v1" / strategy / "metadata.json").read_text(encoding="utf-8"))
        assert metadata["schema_version"] == "learned_rank_head_metadata"
        assert "final_fit" not in metadata["training_input"]
        assert "final_model_unseen_validation_passed" not in metadata["validation_report"]
    assert InspectV1Training(_History(), model_root, _settings()) is None
    before = {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")}
    with pytest.raises(ValueError, match="publication requires a complete final-refit"):
        PublishLearnedRankPair(model_root, old)
    assert {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")} == before
    missing_root = tmp_path / "uncreated"
    with pytest.raises(ValueError, match="publication requires a complete final-refit"):
        PublishLearnedRankPair(missing_root, old)
    assert not missing_root.exists()


def test_production_final_fit_uses_source_cutoff_for_each_head_maturity(tmp_path):
    history = _History()
    cutoff = history.dates[-4]
    calendar = BaoStockCalendar(history.dates[:-3])
    history.snapshot = replace(
        history.snapshot, source_cutoff=cutoff, label_cutoff=history.dates[-5],
        calendar=calendar, calendar_hash=calendar.content_hash,
    )
    original = history.iter_training_rows
    requested = []

    def rows(dates):
        requested.extend(dates)
        assert max(dates) <= cutoff
        yield from original(dates)

    history.iter_training_rows = rows
    result = RunV1Training(
        lambda: history, tmp_path / "models", history_root=tmp_path / "history", sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready", result.failure_reasons
    assert requested and max(requested) == cutoff
    pair = ReadLearnedRankPair(tmp_path / "models")
    assert isinstance(pair, LearnedRankFinalPair) and pair.source_cutoff == cutoff
    assert [head.final_fit.fit_dates[-1] for head in pair.heads] == [history.dates[-5], history.dates[-9]]
    assert InspectV1Training(history, tmp_path / "models", _settings()).reused


def test_d25_scope_trains_and_publishes_only_the_v1_d25_head(tmp_path: Path) -> None:
    history = _History()
    model_root = tmp_path / "models"
    strategies = (Strategy.D25,)
    result = RunV1Training(
        lambda: history, model_root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
        strategies=strategies,
    )
    assert result.status == "engineering_ready", result.failure_reasons
    assert tuple(head.strategy for head in result.heads) == strategies
    assert result.heads[0].final_fit.fit_dates[-1] == history.dates[-6]
    assert not (model_root / "v1/tomorrow").exists()
    assert tuple(LoadV1ScoringProfile(model_root, strategies=strategies).heads) == strategies
    assert tuple(item.strategy for item in ReadV1PublicationIdentities(
        model_root, cancel_requested=lambda: False, strategies=strategies,
    )) == strategies
    reused = InspectV1Training(history, model_root, _settings(), strategies=strategies)
    assert reused is not None and reused.reused


@pytest.mark.parametrize("error", (ValueError, InterruptedError))
def test_failure_in_second_final_refit_preserves_the_complete_previous_pair(tmp_path, monkeypatch, reusable_pair, error):
    import trader.training.infra.d25.v1.training as training

    root, _ = reusable_pair
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    before = {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")}
    original = training.RefitLearnedRankHead
    refitted = []

    def refit(diagnostic, *args, **kwargs):
        if diagnostic.strategy is Strategy.D25:
            raise error("final fixture interruption")
        refitted.append(diagnostic.strategy)
        return original(diagnostic, *args, **kwargs)

    monkeypatch.setattr(training, "RefitLearnedRankHead", refit)

    def run():
        return RunV1Training(
            _History, model_root, history_root=tmp_path / "history", sample_root=tmp_path / "samples",
            settings=replace(_settings(), boosting_rounds=13), sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(),
        )

    if error is InterruptedError:
        with pytest.raises(InterruptedError, match="final fixture"):
            run()
    else:
        assert run().status == "failed"
    assert refitted == [Strategy.TOMORROW]
    assert {path.relative_to(model_root): path.read_bytes() for path in model_root.rglob("*.json")} == before
    assert not (tmp_path / "samples").exists()


@pytest.mark.parametrize("changed", ("diagnostic", "calibration", "claim", "source_cutoff", "calendar", "fit_dates"))
def test_final_pair_rejects_resigned_false_provenance(tmp_path, reusable_pair, changed):
    root, _ = reusable_pair
    model_root = tmp_path / "models"
    shutil.copytree(root, model_root)
    pair = ReadLearnedRankPair(model_root)
    for head in pair.heads:
        path = model_root / "v1" / head.strategy.value
        metadata = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
        document = json.loads((path / "model.json").read_text(encoding="utf-8"))
        model = document["utility"] if head.strategy is Strategy.D25 else document
        report, training = metadata["validation_report"], metadata["training_input"]
        if changed == "diagnostic":
            report["diagnostic_head"]["ridge_intercept"] += 0.1
        elif changed == "calibration":
            model["components"]["calibration_intercept"] += 0.1
        elif changed == "claim":
            report["final_model_unseen_validation_passed"] = True
        elif changed == "source_cutoff":
            training["source_cutoff"] = _History().dates[-2].isoformat()
        elif changed == "calendar":
            training["calendar_dates"].pop(0)
        else:
            plan = training["final_fit"]
            history = _History()
            plan["fit_dates"][0] = history.dates[history.dates.index(head.final_fit.fit_dates[0]) - 1].isoformat()
            plan["content_hash"] = ContentHash((FINAL_FIT_CONTRACT, plan["source_cutoff"], plan["maturity_sessions"], plan["fit_dates"]))
            values = CanonicalValue(head)
            values["final_fit"] = {key: value for key, value in plan.items() if key != "content_hash"}
            metadata["head_content_hash"] = model["head_content_hash"] = ContentHash(values)
        model["content_hash"] = ContentHash({key: value for key, value in model.items() if key != "content_hash"})
        metadata["model_hash"] = model["content_hash"]
        metadata["content_hash"] = ContentHash({key: value for key, value in metadata.items() if key != "content_hash"})
        (path / "model.json").write_text(json.dumps(document), encoding="utf-8")
        (path / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    reason = {
        "diagnostic": "diagnostic or calibration provenance",
        "calibration": "final-fit evidence",
        "claim": "diagnostic or calibration provenance",
        "source_cutoff": "pair provenance",
        "calendar": "calendar differs",
        "fit_dates": "calendar provenance",
    }[changed]
    with pytest.raises(ValueError, match=reason):
        ReadLearnedRankPair(model_root)


def test_training_samples_use_prior_completed_sessions_and_explicit_missing_labels(tmp_path: Path) -> None:
    from contextlib import ExitStack, closing

    history = _History()
    splits = tuple(
        BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=maturity) for maturity in (1, 5)
    )
    with closing(LearnedRankSampleIndex(tmp_path / "samples.sqlite3", sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())) as index:
        counts = BuildLearnedRankSamples(
            history, (splits[0], splits[1]), index, history_sessions=_settings().history_sessions
        )
        with ExitStack() as resources:
            matrix = index.read_matrices((LearnedRankMatrixRequest(splits[0].fitting, Strategy.TOMORROW),), tmp_path / "matrix", resources)[0]
            position = history.dates.index(matrix.dates[0])
            expected = CalculateLearnedRankFeatures(
                tuple(history.point(day, 0) for day in range(position - _settings().history_sessions, position))
            )
            assert tuple(matrix.features[0]) == pytest.approx(expected)
            assert counts.missing_d25 > 0  # Tomorrow's newest anchors lack mature D25 labels.


@pytest.mark.parametrize("industry", ("银行", "J66货币金融服务", "capco:"))
def test_v1_head_rejects_legacy_industry_identity(reusable_pair, industry):
    _, trained = reusable_pair
    with pytest.raises(ValueError, match="learned_rank_industry_classification_invalid"):
        replace(trained.heads[0], industries=(industry,))


def test_v1_training_samples_reject_legacy_industry_without_relabelling(tmp_path: Path) -> None:
    from contextlib import closing

    class LegacyIndustryHistory(_History):
        def iter_training_rows(self, allowed_dates):
            for row in super().iter_training_rows(allowed_dates):
                yield replace(row, industry="银行")

    history = LegacyIndustryHistory()
    plans = tuple(BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=value) for value in (1, 5))
    splits = (plans[0], plans[1])
    with closing(LearnedRankSampleIndex(
        tmp_path / "samples.sqlite3", sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )) as index:
        with pytest.raises(ValueError, match="learned_rank_industry_classification_invalid"):
            BuildLearnedRankSamples(history, splits, index, history_sessions=_settings().history_sessions)
        assert all(partition.rows == 0 for partition in index.coverage(splits))


def test_v1_missing_t1_keeps_d25_and_fixed_calendar_partitions(tmp_path: Path) -> None:
    from contextlib import ExitStack, closing

    history = _History()
    splits = tuple(
        BuildLearnedRankDateSplit(history.dates, _settings(), maturity_sessions=maturity) for maturity in (1, 5)
    )
    anchor = splits[0].fitting[5]
    missing_day = history.dates[history.dates.index(anchor) + 1]

    class MissingHistory(_History):
        def iter_training_rows(self, allowed_dates):
            for row in super().iter_training_rows(allowed_dates):
                if row.trade_date == missing_day and row.code == self.codes[0]:
                    row = replace(row, point=None, cell_status="unknown_missing")
                yield row

    with closing(LearnedRankSampleIndex(tmp_path / "samples.sqlite3", sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture())) as index:
        counts = BuildLearnedRankSamples(
            MissingHistory(), (splits[0], splits[1]), index, history_sessions=_settings().history_sessions
        )
        with ExitStack() as resources:
            tomorrow, d25 = index.read_matrices(
                tuple(LearnedRankMatrixRequest((anchor, missing_day), strategy) for strategy in (Strategy.TOMORROW, Strategy.D25)),
                tmp_path / "matrices", resources,
            )
            assert tomorrow.dates.count(anchor) == len(history.codes) - 1 and missing_day in tomorrow.dates
            assert all(
                code != history.codes[0]
                for code, day in zip(tomorrow.codes, tomorrow.dates, strict=True)
                if day == anchor
            )
            assert d25.dates.count(anchor) == len(history.codes)
            assert counts.estimated_sessions == 1 and counts.missing_t1 >= 1


def test_missing_required_initial_warmup_blocks_incomplete_diagnostic_dates_before_fitting(tmp_path, monkeypatch):
    history = _History()
    settings = replace(_settings(), fit_dates=54)
    history.snapshot = replace(history.snapshot, listing_intervals=tuple(
        (code, history.dates[0] - timedelta(days=1), None) for code in history.codes
    ))
    original = history.iter_training_rows

    def missing_first_day(dates):
        yield from (row for row in original(dates) if row.trade_date != history.dates[0])

    reached = []

    class _ReachedFitting(BaseException):
        pass

    def forbidden(*_args, **_kwargs):
        reached.append("fit_or_publication")
        raise _ReachedFitting()

    monkeypatch.setattr(history, "iter_training_rows", missing_first_day)
    for name in ("FitLearnedRankHead", "RefitLearnedRankHead", "PublishLearnedRankPair"):
        monkeypatch.setattr(v1_training, name, forbidden)
    result = None
    try:
        result = RunV1Training(
            lambda: history, tmp_path / "models", history_root=tmp_path / "history",
            sample_root=tmp_path / "samples", settings=settings,
            sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
        )
    except _ReachedFitting:
        pass
    assert not reached, "incomplete diagnostic dates must be rejected before fitting or publication"
    assert result is not None
    assert result.status == "blocked"
    assert "learned_rank_sample_dates_insufficient:d25:fitting" in result.failure_reasons
    coverage = next(item for item in result.coverage if item.strategy is Strategy.D25 and item.partition == "fitting")
    assert (coverage.expected_dates, coverage.effective_dates, coverage.rows) == (54, 53, 636)
    assert not tuple((tmp_path / "models").rglob("*.json"))


def _run_v1_without_fitting(tmp_path, monkeypatch, history, settings):
    reached = []

    class _ReachedFitting(BaseException):
        pass

    def stop_at_fit(*_args, **_kwargs):
        reached.append("fit")
        raise _ReachedFitting()

    def stop_at_publication(*_args, **_kwargs):
        reached.append("publication")
        raise _ReachedFitting()

    monkeypatch.setattr(v1_training, "FitLearnedRankHead", stop_at_fit)
    monkeypatch.setattr(v1_training, "RefitLearnedRankHead", stop_at_fit)
    monkeypatch.setattr(v1_training, "PublishLearnedRankPair", stop_at_publication)
    result = None
    try:
        result = RunV1Training(
            lambda: history, tmp_path / "models", history_root=tmp_path / "history",
            sample_root=tmp_path / "samples", settings=settings,
            sqlite_policy=SQLitePolicyFixture(), sample_settings=TrainingSampleSettingsFixture(),
        )
    except _ReachedFitting:
        pass
    return result, tuple(reached)


@pytest.mark.parametrize("partition", ("fitting", "early_stopping", "calibration", "validation"))
def test_each_diagnostic_partition_requires_its_complete_global_dates_before_fitting(tmp_path, monkeypatch, partition):
    history = _History()
    settings = _settings()
    split = BuildLearnedRankDateSplit(history.dates, settings, maturity_sessions=1)
    selected = {
        "fitting": split.fitting,
        "early_stopping": split.early_stopping,
        "calibration": split.calibration,
        "validation": split.validation,
    }[partition][1]
    original = history.iter_training_rows

    def unobserved_signal(dates):
        for row in original(dates):
            yield replace(row, point=None, cell_status="unknown_missing") if row.trade_date == selected else row

    monkeypatch.setattr(history, "iter_training_rows", unobserved_signal)
    result, reached = _run_v1_without_fitting(tmp_path, monkeypatch, history, settings)
    assert reached == () and result is not None
    assert result.status == "blocked"
    assert f"learned_rank_sample_dates_insufficient:tomorrow:{partition}" in result.failure_reasons
    coverage = next(item for item in result.coverage if item.strategy is Strategy.TOMORROW and item.partition == partition)
    assert coverage.effective_dates < coverage.expected_dates and coverage.rows > 0
    assert not tuple((tmp_path / "models").rglob("*.json"))


@pytest.mark.parametrize("scenario", ("one_stock_missing_future", "new_listing"))
def test_individual_missing_targets_and_prelisting_rows_do_not_require_each_stock_to_have_all_dates(
    tmp_path, monkeypatch, scenario,
):
    history = _History()
    settings = _settings()
    if scenario == "new_listing":
        history.snapshot = replace(history.snapshot, listing_intervals=tuple(
            (code, history.dates[300] if code == history.codes[0] else history.dates[0] - timedelta(days=1), None)
            for code in history.codes
        ))
    else:
        split = BuildLearnedRankDateSplit(history.dates, settings, maturity_sessions=1)
        missing = history.dates[history.dates.index(split.fitting[5]) + 1]
        original = history.iter_training_rows

        def one_stock_missing(dates):
            for row in original(dates):
                yield replace(row, point=None, cell_status="unknown_missing") if (
                    row.code == history.codes[0] and row.trade_date == missing
                ) else row

        monkeypatch.setattr(history, "iter_training_rows", one_stock_missing)
    result, reached = _run_v1_without_fitting(tmp_path, monkeypatch, history, settings)
    assert result is None and reached == ("fit",)
    assert not tuple((tmp_path / "models").rglob("*.json"))


def test_missing_d25_partition_fails_before_either_head_fit_and_reports_coverage(tmp_path, monkeypatch):
    original = LearnedRankSampleIndex.add_day

    def missing_second_day(index, pending, *, include_t1=True, d25_target=None):
        for candidate in pending.candidates.values():
            candidate.future[1] = None
        return original(index, pending, include_t1=include_t1, d25_target=d25_target)

    monkeypatch.setattr(LearnedRankSampleIndex, "add_day", missing_second_day)
    monkeypatch.setattr(
        "trader.training.infra.d25.v1.training.FitLearnedRankHead",
        lambda *args, **kwargs: pytest.fail("both heads must pass coverage before any expensive fit"),
    )
    result = RunV1Training(
        _History,
        tmp_path / "models",
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "blocked"
    assert result.failure_reasons == tuple(
        f"learned_rank_sample_partition_empty:d25:{name}"
        for name in ("fitting", "early_stopping", "calibration", "validation", "final_fitting")
    )
    assert len(result.coverage) == 10
    assert all(item.rows > 0 for item in result.coverage if item.strategy is Strategy.TOMORROW)
    projected = ProjectLearnedRankTrainingResult(result)
    assert projected["failure_reasons"] == list(result.failure_reasons)
    assert projected["coverage"][-1] == {
        "strategy": "d25",
        "partition": "final_fitting",
        "expected_dates": 30,
        "effective_dates": 0,
        "rows": 0,
    }
    assert not (tmp_path / "models/v1").exists()


def test_real_lightgbm_ridge_pair_trains_reloads_and_refuses_partial_or_tampered_models(tmp_path: Path) -> None:
    history = _History()
    model_root = tmp_path / "models"
    sample_root = tmp_path / "samples"
    result = RunV1Training(
        lambda: history, model_root, history_root=tmp_path / "history", sample_root=sample_root, settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready", result.failure_reasons
    assert tuple(head.strategy for head in result.heads) == (Strategy.TOMORROW, Strategy.D25)
    assert all(head.training_rows == 360 and head.validation.predicted_rows == 60 for head in result.heads)
    assert all(head.validation.mean_daily_rank_ic > 0.5 for head in result.heads)
    assert not sample_root.exists()
    pair = ReadLearnedRankPair(model_root)
    profile_root = model_root / "v1"
    paths = tuple(
        profile_root / strategy.value / name
        for strategy in (Strategy.TOMORROW, Strategy.D25)
        for name in ("model.json", "metadata.json")
    )
    assert {path.relative_to(profile_root).as_posix() for path in paths} == {
        "tomorrow/model.json",
        "tomorrow/metadata.json",
        "d25/model.json",
        "d25/metadata.json",
    }
    assert all(path.is_file() for path in paths)
    before = {path.relative_to(profile_root): path.read_bytes() for path in paths}
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        metadata = json.loads((profile_root / strategy.value / "metadata.json").read_text(encoding="utf-8"))
        document = json.loads((profile_root / strategy.value / "model.json").read_text(encoding="utf-8"))
        model = document["utility"] if strategy is Strategy.D25 else document
        assert metadata["profile_id"] == "v1" and metadata["strategy_head"] == strategy.value
        assert metadata["model_id"] == "learned_rank"
        assert metadata["validation_report"]["production_authority"] is False
        assert metadata["pair_content_hash"] == model["pair_content_hash"] == pair.content_hash
        assert metadata["head_content_hash"] == model["head_content_hash"]
        assert metadata["model_hash"] == model["content_hash"]
        assert set(model["components"]) != set(metadata["training_input"])
    profile = LoadV1ScoringProfile(model_root)
    public_profile = LoadDiagnosticScoringProfile("v1", training_root=model_root)
    assert tuple(public_profile.heads) == (Strategy.TOMORROW, Strategy.D25)
    inputs = tuple(
        ModelInput(code, CalculateLearnedRankFeatures(tuple(history.point(day, index) for day in range(88, 339))))
        for index, code in enumerate(history.codes)
    )
    for head in pair.heads:
        predicted = LearnedRankPredictor(head).predict(inputs)
        assert predicted == profile.heads[head.strategy].predictor.predict(inputs)
        assert predicted == public_profile.heads[head.strategy].predictor.predict(inputs)
        assert tuple(item.rank_raw for item in predicted) != (None,) * len(inputs)
        assert predicted[0].predicted_excess_return < predicted[-1].predicted_excess_return
        assert profile.heads[head.strategy].evidence.production_authority is True
        assert profile.heads[head.strategy].evidence.activation_basis == "manual_user_override"
        assert profile.heads[head.strategy].evidence.historical_status == "historical_unavailable"
        assert LearnedRankPredictor(head).predict(()) == ()
    # Blocked and cancelled retraining leave the complete previously published pair intact.
    failed = RunV1Training(
        lambda: history,
        model_root,
        history_root=tmp_path / "history",
        sample_root=sample_root,
        settings=replace(_settings(), minimum_training_rows=99999), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert failed.status == "blocked" and {path.relative_to(profile_root): path.read_bytes() for path in paths} == before
    assert not sample_root.exists()
    with pytest.raises(InterruptedError):
        RunV1Training(
            lambda: history,
            model_root,
            history_root=tmp_path / "history",
            sample_root=sample_root,
            settings=_settings(),
            cancel_requested=lambda: True, sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(),
        )
    assert {path.relative_to(profile_root): path.read_bytes() for path in paths} == before
    assert not sample_root.exists()
    missing_path = profile_root / "d25/metadata.json"
    missing_path.unlink()
    with pytest.raises(FileNotFoundError, match="head files"):
        LoadV1ScoringProfile(model_root)
    with pytest.raises(DiagnosticScoringUnavailableError) as missing:
        LoadDiagnosticScoringProfile("v1", training_root=model_root)
    assert missing.value.reason == "missing"
    missing_path.write_bytes(before[missing_path.relative_to(profile_root)])
    path = profile_root / "tomorrow/model.json"
    raw = json.loads(before[path.relative_to(profile_root)])
    raw["components"]["ridge_intercept"] += 0.1
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="hash differs"):
        LoadV1ScoringProfile(model_root)
    with pytest.raises(DiagnosticScoringUnavailableError) as integrity:
        LoadDiagnosticScoringProfile("v1", training_root=model_root)
    assert integrity.value.reason == "integrity_conflict"
    path.write_bytes(before[path.relative_to(profile_root)])
    metadata_path = profile_root / "d25/metadata.json"
    metadata = json.loads(before[metadata_path.relative_to(profile_root)])
    metadata["training_input"]["training_rows"] += 1
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ModelBundleIntegrityError, match="metadata content hash is invalid"):
        LoadV1ScoringProfile(model_root)
    tomorrow_metadata = before[Path("tomorrow/metadata.json")]
    metadata_path.write_bytes(tomorrow_metadata)
    with pytest.raises(D25MetadataContractError, match="metadata fields are invalid"):
        LoadV1ScoringProfile(model_root)
    foreign_metadata = EncodeD25MetadataDocument(json.loads(tomorrow_metadata))
    metadata_path.write_text(json.dumps(foreign_metadata), encoding="utf-8")
    with pytest.raises(ModelBundleIntegrityError, match="model and metadata hash differ"):
        LoadV1ScoringProfile(model_root)
    metadata_path.write_bytes(before[metadata_path.relative_to(profile_root)])
    metadata = json.loads(before[metadata_path.relative_to(profile_root)])
    metadata["model_id"] = "wrong_model"
    metadata["content_hash"] = ContentHash({key: value for key, value in metadata.items() if key != "content_hash"})
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(DiagnosticScoringUnavailableError) as contract:
        LoadDiagnosticScoringProfile("v1", training_root=model_root)
    assert contract.value.reason == "contract_conflict"
    metadata_path.write_bytes(before[metadata_path.relative_to(profile_root)])
    assert ReadLearnedRankPair(model_root) == pair


def test_v1_directory_publication_failure_preserves_previous_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trader.training.infra.d25.v1 import models

    history = _History()
    model_root = tmp_path / "models"
    result = RunV1Training(
        lambda: history,
        model_root,
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready", result.failure_reasons
    pair = ReadLearnedRankPair(model_root)
    PublishLearnedRankPair(model_root, pair)
    assert ReadLearnedRankPair(model_root) == pair
    original_replace = models.os.replace

    def fail_publication(source: str | Path, destination: str | Path) -> None:
        if Path(source).name.startswith(".v1.publication.") and Path(destination) == model_root / "v1":
            raise OSError("simulated directory publication failure")
        original_replace(source, destination)

    monkeypatch.setattr(models.os, "replace", fail_publication)
    with pytest.raises(OSError, match="simulated"):
        PublishLearnedRankPair(model_root, pair)
    assert ReadLearnedRankPair(model_root) == pair
    retired_root = tmp_path / "retired_models"
    retired_path = retired_root / "v1/model.json"
    retired_path.parent.mkdir(parents=True)
    retired_path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="model publication recovery"):
        PublishLearnedRankPair(retired_root, pair)
    assert retired_path.read_text(encoding="utf-8") == "{}"
    sample_root = tmp_path / "retired_samples"
    old_sample = sample_root / "v1/samples.sqlite3"
    old_sample.parent.mkdir(parents=True)
    old_sample.write_bytes(b"old")
    blocked = RunV1Training(
        lambda: history,
        tmp_path / "other_models",
        history_root=tmp_path / "history",
        sample_root=sample_root,
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert blocked.status == "failed" and old_sample.read_bytes() == b"old"


def test_retraining_replaces_obsolete_contract_and_reports_actual_fit_and_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trader.training.domain.v1 import learned_rank

    history = _History()
    model_root = tmp_path / "models"
    with monkeypatch.context() as old_contract:
        old_contract.setattr(learned_rank, "LEARNED_RANK_CONTRACT", "obsolete_fixture_contract")
        old = RunV1Training(
            lambda: history,
            model_root,
            history_root=tmp_path / "history",
            sample_root=tmp_path / "samples",
            settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
            sample_settings=TrainingSampleSettingsFixture(),
        )
        assert old.status == "engineering_ready", old.failure_reasons
    with pytest.raises(ValueError, match="provenance"):
        ReadLearnedRankPair(model_root)

    events = []

    class Progress:
        def publish(self, event):
            events.append(event)

    result = RunV1Training(
        lambda: history,
        model_root,
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(),
        progress=Progress(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready", result.failure_reasons
    assert ReadLearnedRankPair(model_root).heads == result.heads
    fitted = [event for event in events if event.stage == "model_fit" and event.state == "completed"]
    assert [event.produced_units for event in fitted] == [1, 1]
    for strategy in (Strategy.TOMORROW, Strategy.D25):
        validation = [event for event in events if event.strategy is strategy and event.validation is not None]
        assert len(validation) == 2
        assert validation[0].state == validation[1].state == "running"
        assert validation[0].validation.completed_rows == 0
        assert validation[1].validation.completed_rows == validation[1].validation.total_rows > 0
        completion = next(event for event in fitted if event.strategy is strategy)
        assert events.index(validation[-1]) < events.index(completion)
    refitted = [event for event in events if event.stage == "final_model_refit" and event.state == "completed"]
    assert [event.strategy for event in refitted] == [Strategy.TOMORROW, Strategy.D25]
    assert [event.produced_units for event in refitted] == [1, 1]
    assert [(event.stage, event.state, event.strategy) for event in events[-2:]] == [
        ("artifact_publish", "started", None),
        ("artifact_publish", "completed", None),
    ]


def test_publication_recovers_damaged_owned_files_but_preserves_unknown_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trader.training.infra.d25.v1 import models

    model_root = tmp_path / "models"
    result = RunV1Training(
        _History,
        model_root,
        history_root=tmp_path / "history",
        sample_root=tmp_path / "samples",
        settings=_settings(), sqlite_policy=SQLitePolicyFixture(),
        sample_settings=TrainingSampleSettingsFixture(),
    )
    assert result.status == "engineering_ready", result.failure_reasons
    pair = ReadLearnedRankPair(model_root)
    metadata = model_root / "v1/d25/metadata.json"
    metadata.write_text("damaged", encoding="utf-8")
    original_replace = models.os.replace

    def fail_publication(source, destination):
        if Path(source).name.startswith(".v1.publication.") and Path(destination) == model_root / "v1":
            raise OSError("simulated publication failure")
        original_replace(source, destination)

    with monkeypatch.context() as failed_swap:
        failed_swap.setattr(models.os, "replace", fail_publication)
        with pytest.raises(OSError, match="simulated"):
            PublishLearnedRankPair(model_root, pair)
    assert metadata.read_text(encoding="utf-8") == "damaged"
    PublishLearnedRankPair(model_root, pair)
    assert ReadLearnedRankPair(model_root) == pair
    metadata.unlink()
    PublishLearnedRankPair(model_root, pair)
    assert ReadLearnedRankPair(model_root) == pair
    for path in (model_root / "v1/notes", model_root / "v1/d25/notes"):
        path.write_text("unowned", encoding="utf-8")
        with pytest.raises(ValueError, match="model publication recovery"):
            PublishLearnedRankPair(model_root, pair)
        assert path.read_text(encoding="utf-8") == "unowned"
        path.unlink()
    metadata.unlink()
    target = tmp_path / "outside.json"
    target.write_text("unowned", encoding="utf-8")
    metadata.symlink_to(target)
    with pytest.raises(ValueError, match="model publication recovery"):
        PublishLearnedRankPair(model_root, pair)
    assert metadata.is_symlink() and target.read_text(encoding="utf-8") == "unowned"
    assert not any(path.is_dir() for path in model_root.glob(".v1.publication.*"))
    assert not tuple(model_root.glob(".v1.previous.*"))


def test_old_single_file_model_and_publication_lock_never_become_new_v1_models(tmp_path: Path) -> None:
    (tmp_path / "learned_rank").mkdir()
    (tmp_path / "learned_rank/model.json").write_text("{}", encoding="utf-8")
    with pytest.raises(DiagnosticScoringUnavailableError) as missing:
        LoadDiagnosticScoringProfile("v1", training_root=tmp_path)
    assert missing.value.reason == "missing"
    (tmp_path / "v1").mkdir()
    (tmp_path / "v1/model.json").write_text("{}", encoding="utf-8")
    with pytest.raises(DiagnosticScoringUnavailableError) as corrupt:
        LoadDiagnosticScoringProfile("v1", training_root=tmp_path)
    assert corrupt.value.reason == "corrupt"
    with ProcessLock(tmp_path / ".v1.publication.lock"):
        with pytest.raises(DiagnosticScoringUnavailableError) as busy:
            LoadDiagnosticScoringProfile("v1", training_root=tmp_path)
    assert busy.value.reason == "publication_busy"
