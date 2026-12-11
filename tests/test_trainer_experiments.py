import importlib.util
import sys
from pathlib import Path

import numpy as np
import pytest

from app.ml_training_options import binary_metrics


def load_tools(monkeypatch):
    folder = Path(__file__).resolve().parents[1] / "tools/mice-trainer"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("experiment_tools", folder / "experiment_tools.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_binary_metrics():
    result = binary_metrics([0, 0, 1, 1], [.2, .8, .4, .9], .5)
    assert [result[k] for k in ("tp", "fp", "fn", "tn")] == [1, 1, 1, 1]
    assert result["recall"] == .5


def test_cv_keeps_holdout_locked(monkeypatch):
    mod = load_tools(monkeypatch)
    rows = [{"id": str(i), "group_id": str(i), "labels": ["category"] if i % 2 else [],
             "text": f"example {i}", "split": "test" if i >= 40 else "validation" if i >= 30 else "train"}
            for i in range(50)]
    folds = mod.development_folds(rows, "category", 42, 5)
    assert len(folds) == 5
    held = {r["id"] for r in rows if r["split"] == "test"}
    for fold in folds:
        assert {r["id"] for r in fold if r["split"] == "test"} == held
    seen = [r["id"] for fold in folds for r in fold if r["split"] == "validation"]
    assert sorted(seen) == sorted(r["id"] for r in rows if r["split"] != "test")
    rows[-1]["group_id"] = rows[0]["group_id"]
    with pytest.raises(ValueError):
        mod.development_folds(rows, "category", 42, 5)


def test_prediction_report_uses_ids(tmp_path, monkeypatch):
    mod = load_tools(monkeypatch)
    rows = [{"id": "a", "group_id": "g1", "text": "private text"},
            {"id": "b", "group_id": "g2", "text": "other private text"}]
    mod.write_predictions(tmp_path, "validation", rows, np.array([0, 1]), np.array([.8, .2]), .5)
    assert "private" not in (tmp_path / "validation-predictions.jsonl").read_text()
    assert '"id": "a"' in (tmp_path / "validation-false-positives.jsonl").read_text()
    assert '"id": "b"' in (tmp_path / "validation-false-negatives.jsonl").read_text()
