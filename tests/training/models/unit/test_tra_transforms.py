"""Check V5 normalization against independent moments of the actual model inputs."""

from statistics import fmean, pstdev

import numpy as np
import pytest

from trader.training.infra.sample_index import TrainingSampleMatrix
from trader.training.infra.tra.transforms import FitTraFeatureTransforms


@pytest.mark.parametrize(("auxiliary", "dtype"), ((6, np.float32), (5, np.float64)), ids=("tomorrow", "d25"))
def test_v5_transforms_preserve_small_variance_across_batches(
    auxiliary: int, dtype: type[np.float32] | type[np.float64],
) -> None:
    features = np.zeros((256, auxiliary + 360), dtype=dtype)
    features[:, 3] = np.log1p(np.tile([8_700_000, 9_100_000], 128))
    sequence = features[:, auxiliary:].reshape(256, 60, 6)
    sequence[:, :, 4] = features[:, 3, None]
    sequence[:, :, 5] = np.log1p(90_000_000)
    sequence[:, 1::2, 5] = np.nextafter(sequence[:, 1::2, 5], dtype(np.inf))
    sequence[:, :, 2] = np.linspace(-0.1, 0, 60)
    features.flags.writeable = False
    matrix = TrainingSampleMatrix(features, np.zeros(len(features)))

    columns = [*features[:, :auxiliary].T, *sequence.reshape(-1, 6).T]
    means = [fmean(column.tolist()) for column in columns]
    scales = [pstdev(column.tolist()) for column in columns]
    scales = [value if value > 1e-12 else 1.0 for value in scales]
    for batch_size in (1, 32, 127, 256):
        actual_means, actual_scales = FitTraFeatureTransforms(matrix, auxiliary, batch_size, lambda: None)
        np.testing.assert_allclose(actual_means, means[:auxiliary] + means[auxiliary:] * 60, rtol=1e-12, atol=1e-14)
        np.testing.assert_allclose(actual_scales, scales[:auxiliary] + scales[auxiliary:] * 60, rtol=1e-12, atol=1e-14)
