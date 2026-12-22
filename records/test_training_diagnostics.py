from unittest import skipUnless
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from app.training_diagnostics import training_error


class SafeTrainingDiagnosticsTests(SimpleTestCase):
    def test_dynamic_message_is_not_disclosed(self):
        confidential = "private mail contents"
        try:
            raise ValueError(confidential)
        except ValueError as exc:
            message, stack, deterministic = training_error(exc)
        self.assertEqual(message, "ValueError")
        self.assertTrue(stack)
        self.assertFalse(deterministic)
        self.assertNotIn(confidential, repr((message, stack)))

    def test_no_retry_for_missing_train_spans(self):
        from app.span_review import training_mode
        from pipeline.tasks import execute

        job = SimpleNamespace(pk="test", token="token", kind="training.neural", queue="test", attempts=1)
        def run(job):
            training_mode("both", True, [{"threat_spans": []}])

        with patch("pipeline.tasks.claim", return_value=job), patch.dict("pipeline.tasks.handlers", {
            job.kind: (job.queue, run)
        }), patch("pipeline.tasks.reject") as reject, patch("pipeline.tasks.fail") as fail, \
                self.assertLogs("pipeline.tasks", level="ERROR"):
            execute.run(job.pk)
        reject.assert_called_once_with(job.pk, job.token, "ValueError: В train нет размеченных положительных фрагментов.")
        fail.assert_not_called()

    @skipUnless(all(find_spec(p) for p in ("torch", "transformers", "safetensors")), "neural dependencies required")
    def test_window_limit_and_preflight(self):
        import torch
        from tokenizers import Tokenizer, models, pre_tokenizers, processors
        from transformers import PreTrainedTokenizerFast
        from app.ml_multitask_train import TrainingWindowLimitError, evaluate, preflight_windows, step

        backend = Tokenizer(models.WordPiece({"[UNK]": 0, "[CLS]": 1, "[SEP]": 2, "red": 3, "[PAD]": 4}))
        backend.pre_tokenizer = pre_tokenizers.Whitespace()
        backend.post_processor = processors.BertProcessing(("[SEP]", 2), ("[CLS]", 1))
        tokenizer = PreTrainedTokenizerFast(tokenizer_object=backend, model_max_length=8,
                                            cls_token="[CLS]", sep_token="[SEP]", pad_token="[PAD]")

        class Probe(torch.nn.Module):
            config = SimpleNamespace(mice_text_processing={"max_length": 8, "window_overlap": 2},
                                     max_position_embeddings=8)

            def __init__(self):
                super().__init__()
                self.bert = torch.nn.Identity()
                self.logits = torch.nn.Parameter(torch.zeros(1, 2))
                self.lengths = []

            def forward(self, input_ids, attention_mask):
                self.lengths.append(input_ids.size(1))
                return {"logits": self.logits + 0, "token_logits": torch.zeros(1, input_ids.size(1), 3)}

        model = Probe()
        row = {"text": "red " * 102, "labels": ["tag"], "span_annotation_status": "unannotated"}
        splits = {name: [row] for name in ("train", "validation", "test")}
        with patch.dict("os.environ", {"MICE_MULTITASK_TRAIN_MAX_WINDOWS": "0"}):
            with self.assertNoLogs("transformers", level="WARNING"), self.assertLogs("app.ml_multitask_train") as logs:
                preflight_windows(model, tokenizer, splits, False)
            self.assertEqual(sum("windows=25 " in line for line in logs.output), 3)
            step(model, tokenizer, row, "tag", False, "cpu")
            self.assertEqual(model.lengths, [8] * 26)  # 25 windows and one gradient pass
            model.lengths.clear()
            evaluate(model, tokenizer, [row], "tag")
            self.assertEqual(model.lengths, [8] * 25)
        with patch.dict("os.environ", {"MICE_MULTITASK_TRAIN_MAX_WINDOWS": "24"}):
            with self.assertRaises(TrainingWindowLimitError) as error:
                preflight_windows(model, tokenizer, {"test": [row]}, False)
            message, _, deterministic = training_error(error.exception)
            self.assertTrue(deterministic)
            self.assertIn("25", message)
