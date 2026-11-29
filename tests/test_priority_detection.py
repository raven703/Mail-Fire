"""Pure score-level tests: no model inference or training."""
import importlib.util
import json
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "priority_detection", Path(__file__).resolve().parents[1] /
    "tools/mice-trainer/priority_detection.py")
priority = importlib.util.module_from_spec(spec)
spec.loader.exec_module(priority)


def row(i, lead, other, positive=False):
    return dict(id=str(i), group_id="g" + str(i), text="email " + str(i),
                labels=["a"] if positive else [],
                scores={"RuBERT.whole": lead, "SetFit.whole": other})


def config():
    return dict(mode="priority", score_field="scores",
                leader=dict(feature="RuBERT.whole", lower=.3, upper=.8),
                supporter=dict(feature="SetFit.whole", threshold=.5))


@pytest.mark.parametrize("lead,other,expected,reason", [
    (.8, 0, True, "standalone_high"),
    (.3, .5, True, "corroborated"),
    (.3, .49, False, "unconfirmed_medium"),
    (.29, 1, False, "below_lower"),
])
def test_decision(lead, other, expected, reason):
    assert priority.decide(row(1, lead, other), config()) == (expected, reason)


def test_same_family_rejected():
    cfg = config()
    cfg["supporter"]["feature"] = "RuBERT.paragraph.max"
    with pytest.raises(ValueError, match="family"):
        priority.validate(cfg)


def test_missing_score_not_negative():
    data = row(1, .9, 0)
    del data["scores"]["SetFit.whole"]
    with pytest.raises(ValueError, match="Missing score"):
        priority.decide(data, config())


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf")])
def test_invalid_scores(bad):
    with pytest.raises(ValueError):
        priority.decide(row(1, bad, .6), config())


def test_calibrate_and_frozen_eval():
    rows = [row(1, .9, 0, True), row(2, .8, 0, True),
            row(3, .4, .9, True), row(4, .5, .1),
            row(5, .2, .9), row(6, .1, 0)]
    spec = dict(score_field="scores",
                leaders=[dict(feature="RuBERT.whole", thresholds=[.3, .8])],
                supporters=[dict(feature="SetFit.whole", thresholds=[.5])])
    report = priority.calibrate(rows, "a", spec, min_high=2)
    assert report["selected"]["config"]["mode"] == "priority"
    assert report["selected"]["metrics"]["f1"] == 1
    assert report["standalone"]["metrics"]["f1"] < 1
    evaluated = priority.evaluate(rows, {"a": report["selected"]["config"]})
    assert evaluated["categories"]["a"]["metrics"]["f1"] == 1
    assert evaluated["exact_label_sets"] == 6
    gated = priority.calibrate(rows, "a", spec, min_high=3)
    assert gated["priority"] is None
    assert gated["selected"]["config"]["mode"] == "standalone"


def test_no_forced_hybrid():
    rows = [row(1, .9, 1, True), row(2, .8, 1, True), row(3, .4, 1), row(4, .1, 0)]
    spec = dict(score_field="scores",
                leaders=[dict(feature="RuBERT.whole", thresholds=[.3, .8])],
                supporters=[dict(feature="SetFit.whole", thresholds=[.5])])
    result = priority.calibrate(rows, "a", spec, min_high=2)
    assert result["selected"]["config"]["mode"] == "standalone"


def test_cli_and_holdout_overlap(tmp_path):
    dev = tmp_path / "dev.jsonl"
    holdout = tmp_path / "holdout.jsonl"
    spec = tmp_path / "spec.json"
    rows = [row(1, .9, 0, True), row(2, .4, .9, True),
            row(3, .5, .1), row(4, .1, 0)]
    dev.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    holdout.write_text("\n".join(json.dumps(row(i + 10, a, b, p))
                         for i, a, b, p in [(1,.9,0,True), (2,.1,0,False)]), encoding="utf-8")
    spec.write_text(json.dumps({"a": dict(score_field="scores",
        leaders=[dict(feature="RuBERT.whole", thresholds=[.3,.8])],
        supporters=[dict(feature="SetFit.whole", thresholds=[.5])])}), encoding="utf-8")
    out = tmp_path / "calibration"
    priority.main(["calibrate", "--scores", str(dev), "--spec", str(spec),
                   "--output", str(out), "--min-high", "1"])
    cfg = out / "detection-config.json"
    with pytest.raises(ValueError, match="overlap"):
        priority.main(["evaluate", "--scores", str(dev), "--config", str(cfg),
                       "--output", str(tmp_path / "bad")])
    final = tmp_path / "holdout"
    priority.main(["evaluate", "--scores", str(holdout), "--config", str(cfg),
                   "--output", str(final)])
    assert json.loads((final / "report.json").read_text())["role"] == "locked_holdout"
