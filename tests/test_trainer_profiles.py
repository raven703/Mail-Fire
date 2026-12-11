import numpy as np
import pytest

from app.ml_training_options import class_weight, oversample_indices, read_profile, select_threshold


def test_profile_and_balance(tmp_path):
    p = tmp_path / "profile.yaml"
    p.write_text("balance: weighted_loss\n")
    opts = read_profile(p)
    y = np.array([0, 0, 0, 1])
    assert class_weight(y, opts) == 3
    indices = oversample_indices(y, 42)
    assert np.bincount(y[indices]).tolist() == [3, 3]
    assert set(indices) == set(range(4))
    assert select_threshold(y, np.array([.1, .2, .3, .9]), opts) == .9
    p.write_text("unknown: true\n")
    with pytest.raises(ValueError):
        read_profile(p)
