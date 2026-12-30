"""One fitting-only loss penalty for the offline Tomorrow V2 comparison."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

import numpy as np
from numpy.typing import NDArray

from trader.recommendation.domain.outcomes.prediction_target import PredictionTarget
from trader.recommendation.domain.publication.models import Strategy
from trader.recommendation.domain.scoring.profile_identity import ScoringProfileId
from trader.training.domain.evaluation.study_inputs import StudyDay
from trader.training.infra.research.study_algorithms import StudyAlgorithmUnavailableError, StudyMatrix
from trader.training.infra.research.study_scoring import StudyFittingSettings

LOSS_WEIGHT_CHANGE = "loss_weight_2x"
LAST_OBSERVED = date(2026, 12, 25)
INDEPENDENT_WINDOW = (date(2027, 1, 5), date(2027, 2, 23))


def _require_signal_inputs(day: StudyDay, required_codes: frozenset[str]) -> None:
    counts = day.qualification.coverage
    # Check the raw signal bars before membership filtering. A missing prior close can itself hide a stock.
    # A valid Tencent substitution is already in raw_preclose, while model valuations never enter history.
    unavailable = 0
    for row in day.rows:
        point = row.history[-1]
        if point is None:
            if row.eligible or row.company_exclusions:
                raise StudyAlgorithmUnavailableError("selection_independent_prices_incomplete")
            continue
        if not point.raw_preclose:
            unavailable += 1
        if row.code not in required_codes or row.listed_sessions is not None and row.listed_sessions <= 5:
            continue
        if not point.raw_preclose or not point.raw_close_price or point.qfq_reconstruction_anchor is not None:
            raise StudyAlgorithmUnavailableError("selection_independent_prices_incomplete")
    if (
        counts.suspended != sum(row.history[-1] is None for row in day.rows)
        or counts.preclose_missing - counts.tencent_previous_close != unavailable
    ):
        raise StudyAlgorithmUnavailableError("selection_independent_prices_incomplete")

    # V2's six features do not consume financial scores. The company gate needs complete announcement
    # coverage, including evidence of zero events, for every stock reaching it, even those it excluded.
    if (
        not day.qualification.company_hash or day.qualification.company_issue
        or counts.announcements_visible != sum(row.announcements_visible for row in day.rows)
        or counts.company_after_cutoff + counts.announcements_visible > counts.listed
    ):
        raise StudyAlgorithmUnavailableError("selection_independent_company_incomplete")
    for row in day.rows:
        if not row.eligible and not row.company_exclusions:
            continue
        facts = dict(row.company)
        if not row.announcements_visible or any(
            facts.get(field) not in (0.0, 1.0) for field in ("financial_fraud_history", "forced_delisting_risk")
        ):
            raise StudyAlgorithmUnavailableError("selection_independent_company_incomplete")


def RequireIndependentDay(day: StudyDay, target: PredictionTarget, required_codes: frozenset[str]) -> None:
    """Reject the whole later comparison if even one scheduled day lacks a population or mature labels."""
    info = day.qualification
    counts = info.coverage
    eligible = day.population(Strategy.TOMORROW)
    if (
        not INDEPENDENT_WINDOW[0] <= day.trade_date <= INDEPENDENT_WINDOW[1]
        or info.trade_date != day.trade_date or not info.reference_hash
        or not counts.official or counts.history_only or not required_codes
        or not required_codes.issubset(row.code for row in day.rows)
        or any(row.code not in required_codes for row in eligible)
        or len(required_codes) != counts.matched - counts.st_excluded
        or counts.listed != len(day.rows) or counts.identity_conflicts or counts.reconstructed
        or counts.complete + counts.suspended != counts.listed
    ):
        raise StudyAlgorithmUnavailableError("selection_independent_population_incomplete")
    _require_signal_inputs(day, required_codes)
    if (
        not eligible or counts.eligible != len(eligible) or counts.tomorrow_immature
        or counts.tomorrow_priced + counts.tomorrow_suspended != counts.eligible
        or any(row.hit(target) is None for row in eligible)
    ):
        raise StudyAlgorithmUnavailableError("selection_independent_labels_incomplete")


@dataclass(frozen=True, slots=True)
class LossWeightReceipt:
    training_rows: int
    close_losses_at_least_5pct: int
    unknown_returns: int
    normalized_loss_weight: float
    normalized_other_weight: float
    weights_sha256: str
    calibration_weighted: bool = False


@dataclass(frozen=True, slots=True)
class LossWeightedTree:
    """Keep the weights attached to their exact, frozen fitting matrix."""

    fitting: StudyMatrix
    weights: NDArray[np.float32]
    receipt: LossWeightReceipt

    def __call__(
        self,
        profile: ScoringProfileId,
        strategy: Strategy,
        algorithm: str,
        fitting: StudyMatrix,
        early: StudyMatrix,
        prediction: StudyMatrix,
        *,
        settings: StudyFittingSettings,
        check: Callable[[], None],
        **kwargs: object,
    ) -> NDArray[np.float64]:
        check()
        if (
            profile != "v2" or strategy is not Strategy.TOMORROW or algorithm != "lightgbm"
            or fitting is not self.fitting or fitting.features.shape[1] != 6
            or not len(early.dates) or not len(prediction.dates)
            or int(early.dates[0]) - int(fitting.dates[-1]) <= settings.research.tomorrow_embargo_sessions
            or int(prediction.dates[0]) - int(early.dates[-1]) <= settings.research.tomorrow_embargo_sessions
            or np.any(prediction.labels != -1) or not np.isnan(prediction.returns_pct).all()
        ):
            raise StudyAlgorithmUnavailableError("selection_weighted_fit_invalid")
        from trader.training.infra.research.study_trees import TreeScores

        return TreeScores(algorithm, fitting, prediction.features, check, tree=settings.v2, sample_weight=self.weights)


def PrepareLossWeightedTree(fitting: StudyMatrix, losses: NDArray[np.int8]) -> LossWeightedTree:
    """Class membership comes from original returns, before the float32 matrix rounded them."""
    if (
        not losses.size or losses.dtype != np.int8 or losses.shape != fitting.labels.shape
        or np.any((losses < -1) | (losses > 1))
        or np.any((fitting.labels != 0) & (losses != 0))
        or not np.array_equal(losses == -1, np.isnan(fitting.returns_pct))
        or np.any((losses == 1) & (fitting.returns_pct > -5.0))
        or np.any((losses == 0) & (fitting.returns_pct < -5.0))
    ):
        raise StudyAlgorithmUnavailableError("selection_loss_rows_misaligned")
    # Confirmed suspensions remain ordinary target misses with an unknown return.
    loss_count = int(np.count_nonzero(losses == 1))
    if not loss_count:
        raise StudyAlgorithmUnavailableError("selection_loss_examples_missing")
    unit = np.float32(len(losses) / (len(losses) + loss_count))
    weights = np.full(losses.shape, unit, dtype=np.float32)
    weights[losses == 1] *= 2
    weights.flags.writeable = False
    receipt = LossWeightReceipt(
        len(losses),
        loss_count,
        int(np.count_nonzero(losses == -1)),
        2 * float(unit),
        float(unit),
        sha256(weights.data).hexdigest(),
    )
    return LossWeightedTree(fitting, weights, receipt)
