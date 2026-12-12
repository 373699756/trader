"""Sample and model reuse must observe the download-owned training projection."""

from dataclasses import replace
from pathlib import Path

import pytest

from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.training.infra.fitting_settings import RidgeFittingParameters
from trader.training.infra.implementation_identity import LaneTrainingImplementationIdentity, TrainingImplementationIdentity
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


@pytest.mark.parametrize(("source", "affected"), (
    ("recommendation/domain/outcomes/target_outcome.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("training/infra/tomorrow/v3/model.py", {(Strategy.TOMORROW, "v3")}),
    ("training/infra/tomorrow/v1/model.py", {(Strategy.TOMORROW, "v1")}),
    ("training/infra/tomorrow/tree.py", {(Strategy.TOMORROW, "v2"), (Strategy.TOMORROW, "v3")}),
    ("training/infra/d25/v2/probability.py", {(Strategy.D25, "v2")}),
    ("training/infra/d25/v3/fitting.py", {(Strategy.D25, "v3")}),
    ("training/infra/ranking.py", {(Strategy.TOMORROW, "v3"), (Strategy.D25, "v1"), (Strategy.D25, "v3")}),
    ("training/infra/history/aligned_training_rows.py", {(Strategy.TOMORROW, "v5")} | {
        (Strategy.D25, profile) for profile in SCORING_PROFILE_IDS
    }),
    ("training/domain/tomorrow_probability.py", {(Strategy.TOMORROW, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/infra/tomorrow/dates.py", {(Strategy.TOMORROW, profile) for profile in SCORING_PROFILE_IDS}),
    ("training/infra/tcn/binary_fitting.py", {(Strategy.TOMORROW, "v5"), (Strategy.D25, "v5")}),
    ("training/domain/v5/early_stopping.py", {(Strategy.D25, "v5")}),
    ("download/infra/history_reference_index.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
    ("download/infra/history_prices.py", {
        (strategy, profile) for strategy in (Strategy.TOMORROW, Strategy.D25) for profile in SCORING_PROFILE_IDS
    }),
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
    ("v1", {"early_stopping_dates": 7, "early_stopping_rounds": 7, "boosting_rounds": 5, "ranking_round_trip_cost": .09},
     {"ridge_penalty": 13.}),
    ("v2", {"minimum_industry_training_rows": 7, "early_stopping_rounds": 7}, {"minimum_leaf_rows": 7}),
    ("v5", {"minimum_industry_training_rows": 7, "early_stopping_relative_delta": .5}, {"weight_decay": .5}),
))
def test_tomorrow_reuse_only_depends_on_effective_fitting_settings(profile, unused, used):
    settings = LoadTomorrowFitSettings(Path(__file__).resolve().parents[4], profile)
    assert replace(settings, parameters=replace(settings.parameters, **unused)).identity == settings.identity
    assert replace(settings, parameters=replace(settings.parameters, **used)).identity != settings.identity
    assert replace(settings, fit_dates=settings.fit_dates + 1).identity != settings.identity


def test_tomorrow_v3_reuse_tracks_only_the_market_ranker_parameters_and_window():
    settings = LoadTomorrowFitSettings(Path(__file__).resolve().parents[4], "v3")
    parameters = settings.parameters
    assert isinstance(parameters, RidgeFittingParameters)
    ranker = parameters.event_ranker
    assert ranker is not None
    changed_utility = replace(
        parameters, penalty=13., minimum_industry_training_rows=7,
        event_ranker=replace(ranker, minimum_industry_training_rows=7),
    )
    assert replace(settings, parameters=changed_utility).identity == settings.identity
    with pytest.raises(ValueError, match="tomorrow_v3_event_ranker_parameters_missing"):
        _ = replace(settings, parameters=replace(parameters, event_ranker=None)).identity
    for changed in (replace(ranker, boosting_rounds=5), replace(ranker, early_stopping_rounds=7)):
        assert replace(settings, parameters=replace(parameters, event_ranker=changed)).identity != settings.identity
    assert replace(settings, fit_dates=settings.fit_dates + 1).identity != settings.identity
