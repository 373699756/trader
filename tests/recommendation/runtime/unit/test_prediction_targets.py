"""One price-event contract for configuration, fitting and settlement."""

from __future__ import annotations

import json
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest

from trader.infra.settings.parser import ConfigurationError
from trader.recommendation.domain.outcomes.prediction_target import (
    ComparableCloseReturn,
    EvaluatePredictionTarget,
    ParsePredictionTargetIdentity,
    PredictionTarget,
)
from trader.recommendation.domain.outcomes.target_outcome import TargetOutcome
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import SCORING_PROFILE_IDS
from trader.recommendation.infra.settings.loading import LoadPredictionTargets
from tests.helpers.recommendation.configuration import PROJECT_ROOT


def test_configuration_selects_each_profiles_own_target(tmp_path):
    raw = json.loads((PROJECT_ROOT / "config/selection.json").read_text())
    assert set(raw["prediction_targets"]) == set(SCORING_PROFILE_IDS)
    config_path = tmp_path / "strategy.json"
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps(raw))
    defaults = LoadPredictionTargets(config_path)
    assert all(defaults.for_profile(profile, Strategy.TOMORROW).threshold_bps == 500 for profile in SCORING_PROFILE_IDS)
    assert all(defaults.for_profile(profile, Strategy.D25).threshold_bps == 100 for profile in SCORING_PROFILE_IDS)
    raw["prediction_targets"]["v1"]["tomorrow_bps"] = 600
    raw["prediction_targets"]["v5"]["d25_bps"] = 150
    selection.write_text(json.dumps(raw))
    targets = LoadPredictionTargets(config_path)
    assert tuple(targets.for_profile(profile, Strategy.TOMORROW).threshold_bps for profile in SCORING_PROFILE_IDS) == (600, 500, 500, 500)
    assert tuple(targets.for_profile(profile, Strategy.D25).threshold_bps for profile in SCORING_PROFILE_IDS) == (100, 100, 100, 150)


@pytest.mark.parametrize("invalid", [-1, True, 1.5, "500", None])
def test_invalid_target_is_rejected(tmp_path, invalid):
    raw = json.loads((PROJECT_ROOT / "config/selection.json").read_text())
    raw["prediction_targets"]["v3"]["d25_bps"] = invalid
    (tmp_path / "selection.json").write_text(json.dumps(raw))
    with pytest.raises(ConfigurationError, match=r"prediction_targets\.v3\.d25_bps"):
        LoadPredictionTargets(tmp_path / "strategy.json")


def test_inclusive_target_uses_exact_prices_and_requires_complete_window():
    signal = Decimal("100")
    tomorrow = PredictionTarget(Strategy.TOMORROW, 500)
    d25 = PredictionTarget(Strategy.D25, 100)
    closes = tuple(map(Decimal, ("100", "101", "101", "102")))
    assert EvaluatePredictionTarget(tomorrow, signal, (Decimal("105"),)) is TargetOutcome.HIT
    assert EvaluatePredictionTarget(tomorrow, signal, (Decimal("104.9999"),)) is TargetOutcome.MISS
    assert EvaluatePredictionTarget(d25, signal, closes) is TargetOutcome.HIT
    assert EvaluatePredictionTarget(d25, signal, (*closes[:3], Decimal("101.9999"))) is TargetOutcome.MISS
    assert EvaluatePredictionTarget(d25, signal, (*closes[:3], None)) is TargetOutcome.PENDING
    assert EvaluatePredictionTarget(d25, signal, closes[:3]) is TargetOutcome.PENDING
    assert ParsePredictionTargetIdentity(tomorrow.identity) == tomorrow
    assert ParsePredictionTargetIdentity(d25.identity) == d25


@pytest.mark.parametrize("signal,prices", [
    ("100", ("100", "101", "101", "101.99999999999999999999")),
    ("100", ("100", "101", "101", "102")),
    ("100", ("100", "101", "101", "102.00000000000000000001")),
    ("0.125", ("0.1", "0.2", "0.125", "0.075")),
    ("0.003025", ("0.0023", "0.000703", "0.003794", "0.0051")),
    ("1e-20", ("1e-20", "1.01e-20", "1.01e-20", "1.02e-20")),
    ("23.587", ("23.81",)),
])
def test_comparable_returns_match_fraction_reference_at_low_precision(signal, prices):
    base = Decimal(signal)
    closes = tuple(map(Decimal, prices))
    expected = sum(map(Fraction, closes)) / (len(closes) * Fraction(base)) - 1
    with localcontext() as context:
        context.prec = 3
        assert ComparableCloseReturn(base, closes, sessions=len(closes)) == expected
        if len(closes) == 4:
            for threshold in (0, 100, 150, 500):
                outcome = TargetOutcome.HIT if expected * 10_000 >= threshold else TargetOutcome.MISS
                assert EvaluatePredictionTarget(PredictionTarget(Strategy.D25, threshold), base, closes) is outcome


@pytest.mark.parametrize("bad", [None, Decimal("0"), Decimal("-1"), Decimal("NaN"), Decimal("Infinity")])
def test_invalid_prices_keep_d25_pending(bad):
    signal = Decimal(100)
    closes = (signal,) * 4
    target = PredictionTarget(Strategy.D25, 100)
    for base, future in ((bad, closes), (signal, (*closes[:3], bad))):
        assert ComparableCloseReturn(base, future, sessions=4) is None
        assert EvaluatePredictionTarget(target, base, future) is TargetOutcome.PENDING
