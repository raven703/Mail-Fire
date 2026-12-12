"""Synthetic fixtures only. Neural checks skip in lightweight GitHub Actions."""
import json
from pathlib import Path

import pytest

from app.ml_multitask import annotation_metrics, decode_spans, encode_row, read_rows, token_targets
from app.ml_training_options import read_profile


class Tokenizer:
    is_fast = True
    model_max_length = 2048
    cls_token_id, sep_token_id = 101, 102
    padding_side = "right"

    def num_special_tokens_to_add(self, pair=False):
        return 2

    def __call__(self, text, **kwargs):
        return {"input_ids": list(range(1, len(text) + 1)),
                "offset_mapping": [(i, i + 1) for i in range(len(text))]}

    def pad(self, examples, **kwargs):
        import torch

        size = max(len(e["input_ids"]) for e in examples)
        return {k: torch.tensor([e[k] + [0] * (size - len(e[k])) for e in examples])
                for k in ("input_ids", "attention_mask")}


def row(status="partial", text="  😀угроза мир "):
    return {"id": "fixture", "group_id": "fixture", "text": text, "labels": ["threat"],
            "split": "train", "span_annotation_status": status, "threat_spans": [{"start": 3, "end": 9}]}


def test_unicode_offsets_statuses_and_original_text(tmp_path):
    r = row()
    offsets = [(i, i + 1) for i in range(len(r["text"]))]
    assert token_targets(offsets, r) == [-100] * 3 + [1] + [2] * 5 + [-100] * 5
    assert token_targets(offsets, {**r, "span_annotation_status": "complete"})[:3] == [0] * 3
    assert set(token_targets(offsets, {**r, "span_annotation_status": "unannotated"})) == {-100}
    assert set(token_targets(offsets, {k: v for k, v in r.items() if k != "span_annotation_status"})) == {-100}
    path = tmp_path / "fixture.jsonl"
    fixtures = [r, {**r, "id": "val", "group_id": "val", "split": "validation", "text": r["text"] + "v"},
                {**r, "id": "test", "group_id": "test", "split": "test", "text": r["text"] + "t"}]
    path.write_text("\n".join(map(json.dumps, fixtures)))
    assert read_rows(path, "threat")[0]["text"] == r["text"]


@pytest.mark.parametrize("span", [{"start": -1, "end": 4}, {"start": 3, "end": 99},
    {"start": True, "end": 4}, {"start": 4, "end": 4}, {"start": 4.0, "end": 6}])
def test_invalid_spans(span):
    with pytest.raises(ValueError):
        token_targets([(0, 1)], {**row(), "threat_spans": [span]})


def test_subword_boundaries_conflicts_and_unalignable():
    r = row(text="угроза")
    r["threat_spans"] = [{"start": 1, "end": 4}]
    assert token_targets([(0, 3), (3, 6)], r) == [1, 2]
    r["threat_spans"] = [{"start": 0, "end": 1}, {"start": 2, "end": 3}]
    with pytest.raises(ValueError, match="shares"):
        token_targets([(0, 3), (3, 6)], r)


def test_window_coverage_global_bio_and_overlap_mask():
    r = row(text="abcdefghijklmnop")
    encoded = encode_row(Tokenizer(), r, {"max_length": 8, "window_overlap": 2}, 2048)
    observed = {}
    for window in encoded["windows"]:
        assert len(window["input_ids"]) <= 8
        assert window["token_labels"][0] == window["token_labels"][-1] == -100
        for i, label in zip(window["token_indices"], window["token_labels"]):
            if label != -100:
                assert i not in observed
                observed[i] = label
    assert observed == {3: 1, 4: 2, 5: 2, 6: 2, 7: 2, 8: 2}
    assert {i for w in encoded["windows"] for i in w["token_indices"] if i >= 0} == set(range(16))
    assert decode_spans(r["text"], encoded["offsets"], [0] * 3 + [1] + [2] * 5 + [0] * 7) == [
        {"start": 3, "end": 9, "text": "defghi"}]
    assert decode_spans("аб", [(0, 1), (1, 2)], [2, 2]) == [{"start": 0, "end": 2, "text": "аб"}]


def test_unknown_predictions_never_become_false_positives():
    r = row(text="abcdefghijklmnop")
    encoded = encode_row(Tokenizer(), r, {"max_length": 8, "window_overlap": 2}, 2048)
    # Predict threats everywhere, including unknown text. Partial precision is undefined.
    metrics = annotation_metrics([r], [encoded], [[1] + [2] * 15])
    partial = metrics["partial_token"]
    assert partial["known"] == 6 and partial["annotated_positive_recall"] == 1
    assert partial["precision"] is None and partial["f1"] is None
    assert metrics["complete_token"]["known"] == 0
    assert metrics["complete_span_token_aligned"]["messages"] == 0
    complete = {**r, "span_annotation_status": "complete"}
    encoding = encode_row(Tokenizer(), complete, {"max_length": 8, "window_overlap": 2}, 2048)
    metrics = annotation_metrics([complete], [encoding], [encoding["token_labels"]])
    assert metrics["complete_token"]["f1"] == 1
    assert metrics["complete_span_token_aligned"]["tp"] == 1


def test_locked_groups_and_labels(tmp_path):
    a = row()
    b = {**a, "id": "other", "text": "different threat", "split": "validation", "threat_spans": []}
    path = tmp_path / "fixture.jsonl"
    path.write_text("\n".join(map(json.dumps, [a, b])))
    with pytest.raises(ValueError):
        read_rows(path, "threat")
    path.write_text(json.dumps({**a, "labels": []}))
    with pytest.raises(ValueError, match="SAFE"):
        read_rows(path, "threat")


def test_head_weights_profile(tmp_path):
    path = tmp_path / "profile.json"
    path.write_text('{"sequence_loss_weight": 2, "token_loss_weight": 0.5}')
    profile = read_profile(path, multitask=True)
    assert profile["sequence_loss_weight"] == 2 and profile["window_overlap"] == 128
    with pytest.raises(ValueError):
        read_profile(path)
    path.write_text('{"token_loss_weight": 0}')
    with pytest.raises(ValueError):
        read_profile(path, multitask=True)


def test_joint_gradients_mask_and_roundtrip(tmp_path):
    torch = pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    from app.ml_multitask_model import MultiTaskCollator, MultiTaskRuBERT, multitask_loss

    model = MultiTaskRuBERT(transformers.BertConfig(vocab_size=128, hidden_size=12, num_hidden_layers=1,
        num_attention_heads=2, intermediate_size=16, max_position_embeddings=32))
    r = row(text="abcdefghijklmnop")
    encoded = encode_row(Tokenizer(), r, {"max_length": 8, "window_overlap": 2}, 32)
    batch = MultiTaskCollator(Tokenizer())([{"windows": encoded["windows"], "labels": 1}])
    loss, parts = multitask_loss(model, batch, 2, .5)
    assert torch.allclose(loss, 2 * parts["sequence_loss"] + .5 * parts["token_loss"])
    loss.backward()
    for component in (model.bert, model.sequence_classifier, model.token_classifier):
        assert sum(p.grad.abs().sum() for p in component.parameters() if p.grad is not None) > 0
    model.zero_grad()
    batch["token_labels"].fill_(-100)
    loss, parts = multitask_loss(model, batch)
    assert torch.isfinite(loss) and parts["token_loss"] == 0
    loss.backward()
    assert model.token_classifier.weight.grad.abs().sum() == 0
    model.eval()
    before = model(batch["input_ids"], batch["attention_mask"])
    model.save_pretrained(tmp_path)
    restored = MultiTaskRuBERT.from_pretrained(tmp_path, local_files_only=True).eval()
    after = restored(batch["input_ids"], batch["attention_mask"])
    assert all(torch.equal(before[k], after[k]) for k in before)


def test_cli_help_no_neural_imports(monkeypatch, capsys):
    import sys

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    import multitask

    before = set(sys.modules)
    with pytest.raises(SystemExit) as exc:
        multitask.main(["--help"])
    assert exc.value.code == 0 and "smoke" in capsys.readouterr().out
    assert not ({"torch", "transformers"} & (set(sys.modules) - before))


@pytest.fixture
def export_run(tmp_path, monkeypatch):
    import io
    import zipfile

    from app.trainer_package import digest

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "tools/mice-trainer"))
    import multitask

    category = multitask.CATEGORY
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"format": 1, "engine": multitask.ENGINE,
                                                     "category": category}))
        archive.writestr("model/config.json", json.dumps({"mice_multitask": {
            "category": category, "threshold": .0123456789}}))
        for name in ("model.safetensors", "tokenizer.json", "tokenizer_config.json"):
            archive.writestr(f"model/{name}", b"synthetic-not-loaded")
    raw = buffer.getvalue()
    meta = {"format": 1, "engine": multitask.ENGINE, "category_id": category,
            "artifact": "model.zip", "artifact_sha256": digest(raw), "eligible": False,
            "metrics": {"development_only": True, "threshold": .0123456789,
                        "test_evaluated": False, "validation": {"f1": .68}},
            "versions": {"torch": "original-version"}}
    (tmp_path / "model.zip").write_bytes(raw)
    (tmp_path / "training.json").write_text(json.dumps(meta))
    return multitask, tmp_path, meta, raw


def test_export_existing_multitask_preserves_source(export_run):
    import sys
    import zipfile

    from app.trainer_package import inspect_package

    cli, folder, original, raw = export_run
    source = (folder / "training.json").read_bytes()
    before = set(sys.modules)
    output = folder / "models.zip"
    cli.main(["export", "--model", str(folder), "--output", str(output)])
    meta = inspect_package(output)["models"][0]
    assert meta["engine"] == cli.ENGINE and meta["eligible"] is False
    assert meta["versions"] == original["versions"]
    assert meta["thresholds"] == [original["metrics"]["threshold"]]
    assert meta["metrics"] == {**original["metrics"], "labels": [cli.CATEGORY]}
    with zipfile.ZipFile(output) as archive:
        assert set(archive.namelist()) == {"manifest.json", "report.json", "models/m1/model.zip"}
        assert archive.read(meta["artifact"]) == raw
        assert json.loads(archive.read("report.json"))["training"] == original
    assert (folder / "training.json").read_bytes() == source
    assert (folder / "model.zip").read_bytes() == raw
    assert not ({"torch", "transformers"} & (set(sys.modules) - before))
    with pytest.raises(FileExistsError):
        cli.export_package(folder, output)


@pytest.mark.parametrize("change, message", [
    ("digest", "SHA-256"), ("threshold", "threshold differs"),
    ("eligible", "development-only"), ("development_only", "development-only"),
    ("labels", "category mismatch"), ("engine", "Not a multi-task"),
])
def test_multitask_export_rejects_incompatible_metadata(export_run, change, message):
    cli, folder, meta, _ = export_run
    if change == "digest":
        meta["artifact_sha256"] = "0" * 64
    elif change == "eligible":
        meta["eligible"] = True
    elif change == "engine":
        meta["engine"] = "rubert"
    else:
        meta["metrics"][change] = {"threshold": .5, "development_only": False,
                                   "labels": ["wrong"]}[change]
    (folder / "training.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError, match=message):
        cli.export_package(folder, folder / "models.zip")
    assert not (folder / "models.zip").exists()