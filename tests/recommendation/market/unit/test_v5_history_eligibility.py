"""Published history eligibility and factors use sessions before the signal day."""

from dataclasses import replace

import pytest

from tests.helpers.recommendation.market.candidate_history_tail import NOW, BuildHistoryCell, HistoryInput
from tests.helpers.recommendation.publication.shared_history_projection import BuildHistoryProjectionCache
from trader.recommendation.infra.normalization.factor_history import BuildFactorHistory


@pytest.mark.parametrize("includes_signal_day", (False, True))
@pytest.mark.parametrize("completed_sessions", (60, 61))
def test_v5_eligibility_uses_sixty_one_completed_days_with_either_history_cutoff(
    completed_sessions, includes_signal_day
):
    source = HistoryInput(62, 0, ("600001",))
    listed_on = source.current.calendar_dates[-completed_sessions]
    source.current = replace(source.current, listing_intervals=(("600001", listed_on, None),))
    if includes_signal_day:
        source.current = replace(
            source.current,
            data_cutoff=NOW.date(),
            calendar_dates=(*source.current.calendar_dates, NOW.date()),
        )
    cache = BuildHistoryProjectionCache(source, 61, sequence=True)
    cache.initialize(cancelled=lambda: False)

    item = cache.completed_model_inputs(("600001",), NOW)[0]

    assert cache.history_sessions == 61
    if completed_sessions == 61:
        assert item.quality.failure is None
        assert item.sequence is not None
        assert len(item.sequence.dates) == 61
        assert item.sequence.dates[-1] < NOW.date()
    else:
        assert item.quality.failure == "history_window_insufficient"
        assert item.sequence is None


def test_v3_completed_history_minimum_does_not_change_for_v5_read_window():
    source = HistoryInput(61, 0, ("600001",))
    source.current = replace(source.current, listing_intervals=(("600001", source.current.calendar_dates[-60], None),))
    cache = BuildHistoryProjectionCache(source, 61)
    cache.initialize(cancelled=lambda: False)

    assert cache.completed_model_inputs(("600001",), NOW)[0].quality.failure == "history_window_insufficient"


@pytest.mark.parametrize(("profile", "required"), (("v1", 251), ("v2", 22), ("v2", 31), ("v2", 36), ("v3", 61), ("v5", 61)))
@pytest.mark.parametrize("shortfall", (2, 1, 0))
def test_d25_signal_day_cannot_complete_the_prior_history_window(profile: str, required: int, shortfall: int) -> None:
    observed_at = NOW.replace(hour=15, minute=3)
    signal = observed_at.date()
    code = "600001"
    completed = required - shortfall
    snapshots = []
    for includes_signal in (False, True):
        source = HistoryInput(required + 1, 0, (code,))
        prior = source.current.calendar_dates
        dates = (*prior, signal) if includes_signal else prior
        source.current = replace(
            source.current,
            calendar_dates=dates,
            data_cutoff=dates[-1],
            listing_intervals=((code, prior[-completed], None),),
        )
        cache = BuildHistoryProjectionCache(source, required, rank=profile == "v1", sequence=profile == "v5")
        cache.initialize(cancelled=lambda: False)
        item = cache.completed_model_inputs((code,), observed_at)[0]
        bars = cache.cached((code,), observed_at=observed_at)
        context = cache.summaries(bars, observed_at)[code]
        factors = BuildFactorHistory(bars[code], context, signal.isoformat())
        horizons = (1, 3, 5, 20, required - 1) if profile == "v2" else (1, 3, 5, 20, 40, 60)
        if profile == "v1":
            horizons = (*horizons, 120, 250)
        anchors = context.anchor_prices(horizons, signal.isoformat())
        if profile in {"v2", "v3"}:
            # A valid longest lag does not by itself satisfy the completed-session minimum.
            assert (anchors[-1][1] is not None) == (shortfall <= 1)
            if not shortfall:
                for lag, close in anchors:
                    expected = BuildHistoryCell(code, prior[-lag]).qfq
                    assert expected is not None and close == expected.close_price
        assert item.quality.failure == ("history_window_insufficient" if shortfall else None)
        assert len(item.learned_rank_values) == (10 if profile == "v1" and not shortfall else 0)
        if profile == "v5" and not shortfall:
            assert item.sequence is not None
            assert item.sequence.dates == prior[-required:]
        else:
            assert item.sequence is None
        snapshots.append((factors, anchors, item.learned_rank_values, item.sequence.values if item.sequence else None))
    assert snapshots[0] == snapshots[1]
