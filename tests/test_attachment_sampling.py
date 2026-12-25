import os
import unittest
from unittest.mock import patch

from app.attachment_sampling import model_window_limit, select_indexes, token_windows
from app.ocr_limits import sampled_pages


class AttachmentSamplingTests(unittest.TestCase):
    def test_bounded_and_distributed(self):
        self.assertEqual(select_indexes(100, 4), [0, 33, 66, 99])
        self.assertEqual(select_indexes(100, 4, [17, 23, 42]), [0, 17, 23, 99])
        self.assertEqual(select_indexes(3, 6), [0, 1, 2])
        self.assertEqual(select_indexes(0, 0), [])

    def test_windows_keep_original_coordinates(self):
        encoded = {"offsets": [(i, i + 1) for i in range(10)],
                   "windows": [{"token_indices": [-1, i, -1]} for i in range(10)]}
        self.assertEqual(token_windows(encoded, 3, [{"start": 6, "end": 7}]), [0, 6, 9])
        self.assertEqual(token_windows(encoded, None), list(range(10)))

    def test_full_disable_and_limits(self):
        with patch.dict(os.environ, {"MICE_ATTACHMENT_MODEL_WINDOWS": "0"}):
            self.assertEqual(model_window_limit(), 0)
        with patch.dict(os.environ, {"MICE_ATTACHMENT_MODEL_WINDOWS": "6"}):
            self.assertEqual(model_window_limit(), 6)

    def test_ocr_profiles(self):
        self.assertEqual(sampled_pages(11, "fast"), [1, 11])
        self.assertEqual(sampled_pages(50, "fast", {4, 17, 26, 42}), [4, 26, 42])
        self.assertEqual(sampled_pages(100, "adaptive", {2, 99}), [2, 99])
        self.assertEqual(len(sampled_pages(150, "adaptive")), 15)

    def test_sampled_negative_is_unknown_and_positive_survives(self):
        import sys
        from types import SimpleNamespace
        from app.ml_multitask_runtime import infer
        for score, expected in ((.1, None), (.95, True)):
            fake = SimpleNamespace(predict_rows=lambda *args, **kwargs: (
                [score], [], [{"windows": [None] * 10, "windows_selected": 2, "offsets": [(0, 4)]}], [[]]))
            with patch.dict(sys.modules, {"app.ml_multitask_model": fake}):
                result = infer(SimpleNamespace(config=SimpleNamespace(mice_text_processing={"max_length": 512})), None, "text", "category", .5, sample_limit=2)
            self.assertEqual(result["coverage"], "sampled")
            self.assertEqual(result["matched"], expected)
            self.assertEqual(result["windows_selected"], 2)
