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

    @skipUnless(all(find_spec(p) for p in ("torch", "transformers", "safetensors")), "neural dependencies required")
    def test_window_limit_and_preflight(self):
        from app.ml_multitask_train import TrainingWindowLimitError, preflight_windows, training_window_limit
        model = SimpleNamespace(config=SimpleNamespace(mice_text_processing={}, max_position_embeddings=2048))
        splits = {name: [{"text": "synthetic"}] for name in ("train", "validation", "test")}
        with patch("app.ml_multitask_train.encode_row", return_value={"windows": [None] * 25}):
            with patch.dict("os.environ", {"MICE_MULTITASK_TRAIN_MAX_WINDOWS": "0"}):
                self.assertIsNone(training_window_limit())
                preflight_windows(model, None, splits, False)
            with patch.dict("os.environ", {"MICE_MULTITASK_TRAIN_MAX_WINDOWS": "24"}):
                with self.assertRaises(TrainingWindowLimitError):
                    preflight_windows(model, None, splits, False)
