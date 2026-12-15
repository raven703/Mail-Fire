"""Local graph export tests use tiny randomly initialized models, no downloads."""
import hashlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.onnx_fp32 import BACKEND, reference


def test_backend_is_explicit_and_source_bound():
    sha = "a" * 64
    config = {"backend": BACKEND, "onnx": {"source_sha256": sha,
        "sha256": "b" * 64, "size": 20, "validation": {"passed": True}}}
    assert reference({}, sha) is None
    assert reference(config, sha).sha256 == "b" * 64
    with pytest.raises(ValueError):
        reference(config, "c" * 64)
    with pytest.raises(ValueError):
        reference({"backend": BACKEND}, sha)
    config["onnx"]["validation"]["passed"] = False
    with pytest.raises(ValueError):
        reference(config, sha)


def test_native_inference_does_not_silently_fall_back():
    pytest.importorskip("sklearn")
    from app.ml_runtime import infer_models
    from app.model_cache import ArtifactRef

    model = SimpleNamespace(id="model", engine="rubert", active=True,
        category_id="test", metrics={"threshold": .5},
        artifact=ArtifactRef("a" * 64, 20),
        inference_config={"backend": BACKEND})
    with patch("app.ml_engines.infer_binary") as native:
        predictions, errors = infer_models([model], "проверка")
    assert predictions == []
    assert len(errors) == 1
    native.assert_not_called()


def tiny_tokenizer():
    from tokenizers import Tokenizer
    from tokenizers.models import WordPiece
    from tokenizers.pre_tokenizers import Whitespace
    from tokenizers.processors import TemplateProcessing
    from transformers import PreTrainedTokenizerFast

    words = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "проверка", "модели",
             "второй", "пример", "для", "экспорта", "текст"]
    vocab = {token: index for index, token in enumerate(words)}
    tokenizer = Tokenizer(WordPiece(vocab, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer.post_processor = TemplateProcessing(single="[CLS] $A [SEP]",
        pair="[CLS] $A [SEP] $B:1 [SEP]:1", special_tokens=[("[CLS]", 2), ("[SEP]", 3)])
    return PreTrainedTokenizerFast(tokenizer_object=tokenizer, unk_token="[UNK]",
        pad_token="[PAD]", cls_token="[CLS]", sep_token="[SEP]", mask_token="[MASK]",
        model_max_length=512, model_input_names=["input_ids", "attention_mask", "token_type_ids"])


@pytest.mark.parametrize("engine", ["rubert", "rubert-multitask"])
def test_real_onnx_dynamic_batch_and_both_multitask_heads(engine):
    pytest.importorskip("onnx")
    pytest.importorskip("onnxruntime")
    torch = pytest.importorskip("torch")
    pytest.importorskip("transformers")
    import numpy as np
    from transformers import BertConfig, BertForSequenceClassification
    from app.ml_multitask_model import MultiTaskRuBERT
    from app.onnx_fp32 import export_loaded, load_bundle

    torch.manual_seed(7)
    tokenizer = tiny_tokenizer()
    config = BertConfig(vocab_size=len(tokenizer), hidden_size=16,
        num_hidden_layers=1, num_attention_heads=2, intermediate_size=32,
        max_position_embeddings=512, num_labels=2)
    model = (MultiTaskRuBERT(config) if engine == "rubert-multitask"
             else BertForSequenceClassification(config)).eval()
    meta = {"engine": engine, "category": "test", "format": 1}
    source_sha = hashlib.sha256(b"source").hexdigest()
    raw = export_loaded((meta, model, tokenizer), source_sha)
    _, converted, target_tokenizer = load_bundle(raw, source_sha, engine)
    for texts in [["проверка"], ["проверка модели", "второй пример для экспорта", "текст"]]:
        inputs = tokenizer(texts, padding=True, return_tensors="pt")
        with torch.inference_mode():
            before = model(**inputs)
            after = converted(**target_tokenizer(texts, padding=True, return_tensors="pt"))
        names = ["logits", "token_logits"] if engine == "rubert-multitask" else ["logits"]
        for name in names:
            a = before[name] if engine == "rubert-multitask" else getattr(before, name)
            b = after[name] if engine == "rubert-multitask" else getattr(after, name)
            np.testing.assert_allclose(a.numpy(), b.numpy(), rtol=1e-4, atol=1e-5)
    with pytest.raises(ValueError, match="source"):
        load_bundle(raw, "c" * 64, engine)


def test_onnx_admin_jobs_have_separate_bounded_deadline(monkeypatch):
    from pipeline.config import limits
    monkeypatch.delenv("MICE_NEURAL_TIMEOUT", raising=False)
    monkeypatch.delenv("MICE_NEURAL_SOFT_TIMEOUT", raising=False)
    assert limits("neural")["hard"] == 300
    assert limits("neural", "neural.infer")["hard"] == 300
    for kind in ("models.onnx_export", "models.horizon_onnx_validate"):
        assert limits("neural", kind)["hard"] == 7200
        assert limits("neural", kind)["soft"] == 7185
