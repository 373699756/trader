"""Shared fit progress units are validated before projection."""

import pytest

from trader.training.application.training_progress import TrainingFitCounts, TrainingProgress


@pytest.mark.parametrize("values", ((-1, 1, 0, 0), (2, 1, 2, 0), (1, 2, 0, 0), (1, 2, 1, 1), (True, 1, 1, 0)))
def test_fit_counts_reject_impossible_work_completion(values):
    with pytest.raises(ValueError, match="training_fit_counts_invalid"):
        TrainingFitCounts(*values)


def test_fit_counts_cannot_disagree_with_the_progress_units():
    with pytest.raises(ValueError, match="training progress counts"):
        TrainingProgress("model_fit", "running", 0, 2, fit_counts=TrainingFitCounts(1, 2, 1, 0))
