from pathlib import Path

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


@pytest.mark.parametrize("suffix", [".json", ".JSON"])
def test_experiment_profile_json_roundtrip(tmp_path, monkeypatch, suffix):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    from dataset_tools import emit

    source = tmp_path / "profile.yaml"
    source.write_text(
        "epochs: 3\nbatch_size: 8\nauto_batch_size: false\n"
        "learning_rate: 0.00002\nweight_decay: 0.000001\n"
        "positive_weight: 0.00003\nearly_stopping_patience: 2\n"
        "trainable_layers: 0\ntarget_recall: 0.95\n"
        "max_length: 256\nwindow_overlap: 64\n",
        encoding="utf-8",
    )
    profile = read_profile(source)
    assert profile["learning_rate"] == 2e-5
    saved = tmp_path / f"profile-1{suffix}"
    emit(saved, profile)  # Same writer as experiment run.
    restored = read_profile(saved)
    assert restored == profile
    assert {key: type(value) for key, value in restored.items()} == {
        key: type(value) for key, value in profile.items()
    }
