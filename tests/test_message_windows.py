"""Numerical unit fixtures only; no downloaded models or training runs."""
import io
import json
import zipfile
from types import SimpleNamespace

import numpy as np
import pytest

from app.ml_message_windows import encode_message, model_processing, processing_options
from app.ml_training_options import read_profile, select_threshold


class Tokenizer:
    model_max_length = 2048
    cls_token_id = 101
    sep_token_id = 102

    def num_special_tokens_to_add(self, pair=False):
        return 2

    def __call__(self, text, add_special_tokens=True, truncation=False, max_length=None, padding=False):
        ids = list(range(1, int(text) + 1))
        if truncation:
            ids = ids[:max_length - 2]
        return self.prepare_for_model(ids) if add_special_tokens else {"input_ids": ids}

    def prepare_for_model(self, ids, **kwargs):
        ids = [101, *ids, 102]
        return {"input_ids": ids, "attention_mask": [1] * len(ids)}

    def pad(self, examples, **kwargs):
        import torch

        size = max(len(e["input_ids"]) for e in examples)
        return {k: torch.tensor([e[k] + [0] * (size - len(e[k])) for e in examples])
                for k in ("input_ids", "attention_mask")}


@pytest.mark.parametrize("count", [0, 1, 6, 7, 12, 31])
@pytest.mark.parametrize("overlap", [0, 2, 5])
def test_window_coverage(count, overlap):
    chunks = encode_message(Tokenizer(), str(count), processing_options(
        {"max_length": 8, "window_overlap": overlap}), 2048)
    ids = [c["input_ids"][1:-1] for c in chunks]
    assert {v for chunk in ids for v in chunk} == set(range(1, count + 1))
    assert all(len(c["input_ids"]) <= 8 for c in chunks)
    assert all(ids[i][-overlap:] == ids[i + 1][:overlap] for i in range(len(ids) - 1)) if overlap else True


def test_legacy_defaults_and_capacity(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("balance: none\n")
    opts = read_profile(path)
    assert opts["max_length"] == 512 and opts["window_overlap"] is None
    assert len(encode_message(Tokenizer(), "1000", processing_options(opts), 2048)) == 1
    assert model_processing(SimpleNamespace(config=SimpleNamespace())) is None
    with pytest.raises(ValueError, match="capacity"):
        encode_message(Tokenizer(), "10", processing_options({"max_length": 4096}), 2048)


@pytest.mark.parametrize("options", [{"max_length": True}, {"max_length": 2},
    {"window_overlap": -1}, {"window_overlap": .5}, {"window_overlap": True},
    {"max_length": 8, "window_overlap": 6}])
def test_invalid_processing(options):
    with pytest.raises(ValueError):
        processing_options(options)


def test_bundle_processing_metadata(tmp_path):
    from app.ml_engines import _bundle

    processing = processing_options({"window_overlap": 128})
    (tmp_path / "config.json").write_text(json.dumps({"mice_text_processing": processing}))
    with zipfile.ZipFile(io.BytesIO(_bundle(tmp_path, "rubert", "category"))) as archive:
        assert json.loads(archive.read("manifest.json"))["text_processing"] == processing
        assert json.loads(archive.read("model/config.json"))["mice_text_processing"] == processing


def test_message_gradient_and_max_probability():
    torch = pytest.importorskip("torch")
    from app.ml_message_windows import message_logits

    logits = torch.tensor([[0., -2.], [0., 2.], [0., -1.]], requires_grad=True)
    owners = torch.tensor([0, 0, 1])
    pooled = message_logits(logits, owners, 2)
    assert torch.allclose(pooled.softmax(-1)[:, 1], torch.stack([
        logits[:2].softmax(-1)[:, 1].max(), logits[2:].softmax(-1)[:, 1].max()]))
    torch.nn.functional.cross_entropy(pooled, torch.tensor([1, 0])).backward()
    # Positive bag's weak window is NOT assigned a positive training target.
    assert logits.grad[0].abs().sum() == 0
    assert logits.grad[1].abs().sum() > 0
    assert logits.grad[2].abs().sum() > 0


def test_message_collation_loss_and_inference():
    torch = pytest.importorskip("torch")
    from app.ml_engines import _infer_loaded, _scores
    from app.ml_message_windows import MessageCollator, message_loss

    class Model(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.scale = torch.nn.Parameter(torch.tensor(.1))
            self.config = SimpleNamespace(max_position_embeddings=2048,
                mice_text_processing=processing_options({"max_length": 8, "window_overlap": 2}))

        def forward(self, input_ids, attention_mask):
            value = (input_ids * ((input_ids != 101) & (input_ids != 102))).max(1).values * self.scale
            return SimpleNamespace(logits=torch.stack([torch.zeros_like(value), value], 1))

    model = Model()
    tok = Tokenizer()
    examples = [{"windows": encode_message(tok, text, model_processing(model), 2048), "labels": label}
                for text, label in [("20", 1), ("2", 0)]]
    batch = MessageCollator(tok)(examples)
    assert len(batch["labels"]) == 2 < len(batch["message_index"])
    loss, outputs = message_loss(model, batch, 3.)
    assert outputs["logits"].shape == (2, 2) and torch.isfinite(loss)
    loss.backward()
    scores = _scores("rubert", model, ["20", "2"], tok)
    assert np.allclose(scores, outputs["logits"].detach().softmax(-1)[:, 1].numpy())
    threshold = select_threshold(np.array([1, 0]), scores, {"target_recall": .95})
    loaded = ({"engine": "rubert", "category": "category"}, model, tok)
    assert _infer_loaded(loaded, "20", "category", threshold)["confidence"] == scores[0]
    with pytest.raises(ValueError, match="frozen"):
        _infer_loaded(loaded, "20", "category", threshold, options={"text_mode": "whole"})


def test_trainer_message_evaluation_without_training(tmp_path, monkeypatch):
    pytest.importorskip("torch")
    transformers = pytest.importorskip("transformers")
    from app.ml_training_options import DEFAULTS, fit_rubert

    config = transformers.BertConfig(vocab_size=128, hidden_size=12, num_hidden_layers=1,
        num_attention_heads=2, intermediate_size=16, max_position_embeddings=32, num_labels=2)
    model = transformers.BertForSequenceClassification(config)
    opts = dict(DEFAULTS, max_length=8, window_overlap=2, batch_size=2)
    splits = {name: (["20", "2"], np.array([1, 0])) for name in ("train", "validation", "test")}
    observed = {}

    def check_only(trainer):
        batch = trainer._prepare_inputs(next(iter(trainer.get_train_dataloader())))
        loss, output = trainer.compute_loss(trainer.model, batch, return_outputs=True)
        assert output["logits"].shape == (2, 2)
        loss.backward()  # No optimizer step, no Trainer.train implementation.
        observed.update(trainer.evaluate())
        trainer.state.best_model_checkpoint = str(tmp_path / "checked")
        trainer.state.best_metric = observed["eval_average_precision"]
        trainer.state.train_batch_size = 2

    monkeypatch.setattr(transformers.Trainer, "train", check_only)
    # Evaluation-only unit check does not need the training control callback.
    monkeypatch.setattr(transformers.EarlyStoppingCallback, "on_evaluate", lambda *a, **k: None)
    fitted, info = fit_rubert(model, Tokenizer(), splits, tmp_path, opts, device="cpu",
        seed=42, batch_size=2, epochs=1, max_steps=1, show_progress=False)
    assert info["effective_train_rows"] == 2
    assert "eval_average_precision" in observed
    assert model_processing(fitted)["mode"] == "windows"