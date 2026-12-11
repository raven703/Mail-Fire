"""Synthetic fixtures only: no models, neural imports, training or services."""
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.ml_training_options import binary_metrics

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cli(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tools/mice-trainer"))
    spec = importlib.util.spec_from_file_location("trainer_light", ROOT / "tools/mice-trainer/trainer.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_csv_jsonl_roundtrip(cli, tmp_path):
    import dataset_tools as tools

    rows = [{"id": "one", "group_id": "group", "labels": ["category"], "text": "synthetic, note\nbody"},
            {"id": "two", "group_id": "other", "labels": [], "text": "synthetic negative"}]
    source = tmp_path / "source.jsonl"
    tools.write_dataset(source, rows)
    for fmt in ("csv", "jsonl"):
        exported = tmp_path / f"export.{fmt}"
        tools.export_dataset(SimpleNamespace(input=source, output=exported, format=fmt), cli.read_rows)
        clean, duplicates = tools.deduplicate(tools.raw_rows(exported, fmt, None))
        assert clean == rows
        assert not duplicates


def test_audit_groups_candidates(cli, tmp_path):
    import dataset_tools as tools

    source = tmp_path / "source.jsonl"
    tools.write_dataset(source, [
        {"id": "one", "group_id": "a", "labels": [], "text": "synthetic report version alpha"},
        {"id": "two", "group_id": "b", "labels": [], "text": "synthetic report version beta"}])
    output = tmp_path / "audit.json"
    grouped = tmp_path / "grouped.jsonl"
    tools.audit_dataset(SimpleNamespace(input=source, output=output, grouped_output=grouped, threshold=.1),
                        cli.read_rows)
    assert json.loads(output.read_text())["pair_count"] == 1
    assert len({r["group_id"] for r in cli.read_rows(grouped)}) == 1


@pytest.mark.parametrize("threshold", [float("nan"), float("inf"), -1, 2])
def test_invalid_metric_threshold(threshold):
    with pytest.raises(ValueError, match="threshold"):
        binary_metrics([0, 1], [.2, .8], threshold)


def test_cli_no_neural_imports(cli, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["trainer.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert not {"torch", "transformers", "setfit", "datasets"}.intersection(sys.modules)


def test_invalid_dataset_split(cli, tmp_path):
    source = tmp_path / "invalid.jsonl"
    source.write_text(json.dumps({"id": "a", "group_id": "a", "labels": [],
                                 "text": "synthetic", "split": "invalid"}))
    with pytest.raises(ValueError, match="invalid split"):
        cli.read_rows(source)


def test_profiles_refuse_cpu_before_reading_data(cli, tmp_path):
    with pytest.raises(ValueError, match="explicit --device cuda"):
        cli.training(SimpleNamespace(profile=ROOT / "tools/mice-trainer/profiles/baseline.yaml",
                                     engine="rubert", device="auto", batch_size=None,
                                     epochs=None, max_steps=None, min_f1=.7))