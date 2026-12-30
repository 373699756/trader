"""Production scoring must preserve the authority of its loaded target model."""

from dataclasses import replace

import pytest

from tests.helpers.recommendation.runtime.performance_fixtures import _history_sessions, _profile
from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.infra.scoring.profile_factory import BuildProfileScoring


def _scoring(profile_id, loaded):
    return BuildProfileScoring(
        profile_id, loaded, history_sessions=_history_sessions(profile_id), model_failure="d25_target_model_missing", maintenance=None,
        tomorrow_target=PredictionTarget(Strategy.TOMORROW, 500), d25_target=PredictionTarget(Strategy.D25, 100),
    )


@pytest.mark.parametrize("profile_id", ("v1", "v2", "v3", "v5"))
@pytest.mark.parametrize("authority", (True, False))
def test_loaded_target_authority_matches_model_admission(profile_id, authority):
    profile = _profile(profile_id)
    head = profile.heads[Strategy.D25]
    head = replace(head, evidence=replace(head.evidence, production_authority=authority))
    scorer = _scoring(profile_id, replace(profile, heads={Strategy.D25: head}))
    status = scorer.status()
    assert set(status.heads) == {Strategy.TOMORROW, Strategy.D25}
    assert not status.heads[Strategy.TOMORROW].is_enabled
    assert status.heads[Strategy.D25].production_authority is authority
    assert status.heads[Strategy.D25].activation_basis == head.evidence.activation_basis
    batch = scorer.score(Strategy.D25, ())
    assert batch.production_authority is authority
    assert not batch.predictions


@pytest.mark.parametrize("profile_id", ("v1", "v2", "v3", "v5"))
def test_missing_profile_models_leave_both_heads_unavailable(profile_id):
    scorer = _scoring(profile_id, None)
    status = scorer.status()
    assert set(status.heads) == {Strategy.TOMORROW, Strategy.D25}
    assert not any(head.is_enabled for head in status.heads.values())
    with pytest.raises(RuntimeError, match="d25_target_model_missing"):
        scorer.score(Strategy.D25, ())
