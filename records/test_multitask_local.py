"""Run explicitly in the training image. No external model or network required."""
import importlib.util
import tempfile
import unittest
from unittest.mock import patch


@unittest.skipUnless(all(importlib.util.find_spec(m) for m in ("torch", "transformers", "sklearn", "safetensors")),
                     "Requires training dependencies")
class LocalMultitaskTests(unittest.TestCase):
    def test_roundtrip(self):
        import torch
        from tokenizers import Tokenizer, models, pre_tokenizers, processors
        from transformers import BertConfig, BertModel, PreTrainedTokenizerFast
        from app.ml_engines import _load_binary
        from app.ml_multitask_train import ENGINE, train_multitask

        rows = []
        for i in range(40):
            positive = bool(i % 2)
            rows.append({"text": ("red" if positive else "blue") + " " + str(i),
                         "labels": ["tag" if positive else "NORMAL"],
                         "span_annotation_status": "complete",
                         "threat_spans": [{"start": 0, "end": 3}] if positive else []})
        with tempfile.TemporaryDirectory() as root, patch("torch.cuda.is_available", return_value=False), \
                patch("app.ml_multitask_train._base_path", return_value=root):
            vocab = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "red", "blue"]
            backend = Tokenizer(models.WordPiece({k: i for i, k in enumerate(vocab)}, unk_token="[UNK]"))
            backend.pre_tokenizer = pre_tokenizers.Whitespace()
            backend.post_processor = processors.BertProcessing(("[SEP]", 3), ("[CLS]", 2))
            tokenizer = PreTrainedTokenizerFast(tokenizer_object=backend, model_max_length=128,
                                                pad_token="[PAD]", unk_token="[UNK]",
                                                cls_token="[CLS]", sep_token="[SEP]")
            tokenizer.save_pretrained(root)
            BertModel(BertConfig(vocab_size=len(tokenizer), hidden_size=16, num_hidden_layers=1,
                                 num_attention_heads=2, intermediate_size=32,
                                 max_position_embeddings=128)).save_pretrained(root)
            raw, metrics, _ = train_multitask(rows, ENGINE, "tag", .5)
            self.assertEqual(metrics["head_mode"], "both")
            self.assertIn("Точные границы", metrics["spans_test"])
            for row in rows:
                row.update(span_annotation_status="unannotated", threat_spans=[])
            child, stats, _ = train_multitask(rows, ENGINE, "tag", .5, parent_artifact=raw,
                                             parent_metrics=metrics)
            self.assertEqual(stats["head_mode"], "classification")
            self.assertEqual(stats["split_group_hashes"], metrics["split_group_hashes"])
            _, original, _ = _load_binary(raw)
            _, updated, _ = _load_binary(child)
            for name, value in original.state_dict().items():
                if not name.startswith("sequence_classifier."):
                    self.assertTrue(torch.equal(value, updated.state_dict()[name]), name)
