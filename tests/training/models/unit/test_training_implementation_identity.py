"""Sample and model reuse must observe the download-owned training projection."""

from dataclasses import replace
from pathlib import Path

import pytest

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.infra.fitting_settings import LightGBMFittingParameters
from trader.training.infra.implementation_identity import (
    LaneTrainingImplementationIdentity,
    TrainingImplementationIdentity,
)
from trader.training.infra.tomorrow.settings import LoadTomorrowFitSettings


def test_changed_download_training_projection_invalidates_implementation_identity(monkeypatch):
    original = Path.read_bytes
    observed = []

    def changed(path):
        content = original(path)
        if path.as_posix().endswith("/download/infra/history_prices.py"):
            observed.append(path)
            return content + b"\n# fixture: changed training projection\n"
        return content

    TrainingImplementationIdentity.cache_clear()
    try:
        previous = TrainingImplementationIdentity()
        monkeypatch.setattr(Path, "read_bytes", changed)
        TrainingImplementationIdentity.cache_clear()
        current = TrainingImplementationIdentity()
        assert len(observed) == 1 and current != previous
    finally:
        TrainingImplementationIdentity.cache_clear()


def test_required_lane_sources_cover_every_specialized_module(monkeypatch):
    root = Path(__file__).resolve().parents[4] / "src/trader/training/infra"
    original = Path.read_bytes
    observed = set()

    def read(path):
        observed.add(path)
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    LaneTrainingImplementationIdentity.cache_clear()
    try:
        for strategy in (Strategy.TOMORROW, Strategy.D25):
            for profile in SCORING_PROFILE_IDS:
                observed.clear()
                LaneTrainingImplementationIdentity(strategy, profile)
                required = set((root / strategy.value / profile).glob("*.py"))
                if strategy is Strategy.D25:
                    required.update((root / "model_bundles").glob("*.py"))
                assert required <= observed
    finally:
        LaneTrainingImplementationIdentity.cache_clear()


@pytest.mark.parametrize(("source", "affected"), (
    ("recommendation/domain/outcomes/target_outcome.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("training/infra/tomorrow/v3/model.py", {(Strategy.TOMORROW, "v3")}),
    ("training/infra/tomorrow/v1/model.py", {(Strategy.TOMORROW, "v1")}),
    ("training/infra/tomorrow/tree.py", {(Strategy.TOMORROW, "v2"), (Strategy.TOMORROW, "v3")}),
    ("training/infra/d25/v2/probability.py", {(Strategy.D25, "v2")}),
    ("download/domain/published_history.py", {(Strategy.D25, profile) for profile in SCORING_PROFILE_IDS}),
    ("download/infra/price_columns.py", {(Strategy.D25, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/domain/daily_training_input.py", {(Strategy.D25, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/infra/sample_builder.py", {(Strategy.D25, profile) for profile in ("v2", "v3", "v5")}),
    ("training/infra/d25/v3/fitting.py", {(Strategy.D25, "v3")}),
    ("training/infra/ranking.py", {(Strategy.TOMORROW, "v3"), (Strategy.D25, "v3")}),
    ("training/infra/d25/v1/model.py", {(Strategy.D25, "v1")}),
    ("training/infra/history/aligned_training_rows.py", {(Strategy.TOMORROW, "v5")} | {
        (Strategy.D25, profile) for profile in SCORING_PROFILE_IDS
    }),
    ("training/domain/tomorrow_probability.py", {(Strategy.TOMORROW, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/infra/tomorrow/dates.py", {(Strategy.TOMORROW, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/infra/tcn/multiclass_fitting.py", {(Strategy.TOMORROW, "v5"), (Strategy.D25, "v5")}),
    ("training/infra/tcn/transforms.py", {(Strategy.TOMORROW, "v5"), (Strategy.D25, "v5")}),
    ("training/infra/d25/v5/probability.py", {(Strategy.D25, "v5")}),
    ("training/infra/d25/model_document.py", {(Strategy.D25, profile) for profile in SCORING_PROFILE_IDS}),
    ("download/infra/history_reference_index.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("download/infra/history_prices.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("download/domain/trading_price_range.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("download/domain/baostock_daily.py", set()),
    ("download/infra/history_snapshot_inspection.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
))
def test_only_consuming_heads_change_when_training_source_changes(monkeypatch, source, affected):
    original = Path.read_bytes
    heads = tuple((strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS)

    def changed(path):
        contents = original(path)
        return contents + b"\n# changed training source\n" if path.as_posix().endswith(source) else contents

    LaneTrainingImplementationIdentity.cache_clear()
    try:
        original_ids = {head: LaneTrainingImplementationIdentity(*head) for head in heads}
        assert len(set(original_ids.values())) == 8
        monkeypatch.setattr(Path, "read_bytes", changed)
        LaneTrainingImplementationIdentity.cache_clear()
        assert {head for head in heads if LaneTrainingImplementationIdentity(*head) != original_ids[head]} == affected
    finally:
        LaneTrainingImplementationIdentity.cache_clear()


@pytest.mark.parametrize(("profile", "unused", "used"), (
    ("v1", {"calibration_gap_dates": 15}, {"l2_penalty": 13.}),
    ("v2", {"minimum_industry_training_rows": 7}, {"minimum_leaf_rows": 7}),
    ("v5", {"minimum_industry_training_rows": 7}, {"weight_decay": .5}),
))
def test_tomorrow_reuse_only_depends_on_effective_fitting_settings(profile, unused, used):
    settings = LoadTomorrowFitSettings(Path(__file__).resolve().parents[4], profile)
    assert replace(settings, parameters=replace(settings.parameters, **unused)).identity == settings.identity
    assert replace(settings, parameters=replace(settings.parameters, **used)).identity != settings.identity
    assert replace(settings, fit_dates=settings.fit_dates + 1).identity != settings.identity


def test_tomorrow_v3_reuse_tracks_only_the_market_ranker_parameters_and_window():
    settings = LoadTomorrowFitSettings(Path(__file__).resolve().parents[4], "v3")
    parameters = settings.parameters
    assert isinstance(parameters, LightGBMFittingParameters) and settings.ranker is parameters
    assert replace(settings, parameters=replace(parameters, minimum_industry_training_rows=7)).identity == settings.identity
    for changed in (replace(parameters, boosting_rounds=5), replace(parameters, early_stopping_rounds=7)):
        assert replace(settings, parameters=changed).identity != settings.identity
    assert replace(settings, fit_dates=settings.fit_dates + 1).identity != settings.identity
