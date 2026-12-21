"""Run explicitly in the training image. No external model or network required."""
import importlib.util
import tempfile
import unittest
from unittest.mock import patch


def tiny_bert(root):
    from tokenizers import Tokenizer, models, pre_tokenizers, processors
    from transformers import BertConfig, BertModel, PreTrainedTokenizerFast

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


HAS_TRAINING = all(importlib.util.find_spec(m) for m in ("torch", "transformers", "sklearn", "safetensors"))


@unittest.skipUnless(HAS_TRAINING, "Requires training dependencies")
class LocalMultitaskTests(unittest.TestCase):
    def test_roundtrip(self):
        import torch
        from app.ml_engines import _load_binary, infer_binary
        from app.ml import group_hash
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
            tiny_bert(root)
            raw, metrics, _ = train_multitask(rows, ENGINE, "tag", .5)
            self.assertEqual(metrics["head_mode"], "both")
            self.assertIn("Точные границы", metrics["spans_test"])
            _, original, _ = _load_binary(raw)
            joint, joint_stats, _ = train_multitask(rows, ENGINE, "tag", .5, parent_artifact=raw,
                                                    parent_metrics=metrics)
            self.assertEqual(joint_stats["head_mode"], "both")
            _, continued, _ = _load_binary(joint)
            for block in ("bert", "sequence_classifier", "token_classifier"):
                self.assertTrue(any(not torch.equal(p, q) for p, q in zip(
                    getattr(original, block).parameters(), getattr(continued, block).parameters())), block)
            for row in rows:
                if group_hash(row["text"]) not in metrics["split_group_hashes"]["train"]:
                    continue
                row.update(span_annotation_status="unannotated", threat_spans=[])
            with self.assertRaisesRegex(ValueError, "train"):
                train_multitask(rows, ENGINE, "tag", .5, mode="both", parent_artifact=raw,
                                parent_metrics=metrics)
            child, stats, _ = train_multitask(rows, ENGINE, "tag", .5, parent_artifact=raw,
                                             parent_metrics=metrics)
            self.assertEqual(stats["head_mode"], "classification")
            self.assertEqual(stats["split_group_hashes"], metrics["split_group_hashes"])
            _, updated, _ = _load_binary(child)
            for name, value in original.state_dict().items():
                if not name.startswith("sequence_classifier."):
                    self.assertTrue(torch.equal(value, updated.state_dict()[name]), name)
            self.assertFalse(torch.equal(original.sequence_classifier.weight, updated.sequence_classifier.weight))
            cutoff = stats["threshold"]
            self.assertEqual(updated.config.mice_multitask["threshold"], cutoff)
            self.assertEqual(updated.device.type, "cpu")
            for threshold in (0., cutoff, 1.):
                result = infer_binary(child, "red blue", "tag", threshold)
                self.assertEqual(result["matched"], result["confidence"] >= threshold)
                self.assertEqual(result["coverage"], "complete")
            for split in ("validation", "test"):
                held = metrics["split_group_hashes"][split]
                row = next(r for r in rows if group_hash(r["text"]) in held)
                row["split"] = "train"
                with self.assertRaisesRegex(ValueError, "переносить"):
                    train_multitask(rows, ENGINE, "tag", .5, parent_artifact=raw, parent_metrics=metrics)
                del row["split"]
