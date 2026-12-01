"""Dependency-light contract tests for the MICE Surya 2.5 adapter."""
import io
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from app import ocr


class AdapterTest(unittest.TestCase):
    def setUp(self):
        self.data = io.BytesIO()
        Image.new("RGB", (40, 30), "white").save(self.data, format="PNG")

    def block(self, order, html, **kwargs):
        return SimpleNamespace(reading_order=order, html=html, confidence=0.9,
                               polygon=[[0, 0], [20, 0], [20, 10], [0, 10]],
                               skipped=kwargs.get("skipped", False), error=kwargs.get("error", False))

    def test_api_reading_order_html_and_page(self):
        result = SimpleNamespace(blocks=[self.block(2, "<p>ИНН 7707083893</p>"),
                                         self.block(1, "<p>ФИНАНСОВЫЙ &amp; ОТЧЕТ</p>"),
                                         self.block(3, "", skipped=True)])
        with patch.object(ocr, "settings", return_value=SimpleNamespace(ocr_backend="surya")), \
             patch.object(ocr, "engine", return_value=lambda images: [result]), \
             patch.object(ocr, "version", return_value="0.24.0"):
            text, metadata = ocr.recognize(self.data.getvalue(), page=7)
        self.assertEqual(text, "ФИНАНСОВЫЙ & ОТЧЕТ\nИНН 7707083893")
        self.assertEqual(metadata["model"], "surya-ocr-2.5")
        self.assertEqual(metadata["version"], "0.24.0")
        self.assertEqual(len(metadata["blocks"]), 2)
        self.assertEqual(metadata["blocks"][0]["page"], 7)
        self.assertEqual(set(metadata["blocks"][0]), {"text", "confidence", "box", "page"})

    def test_failed_block_is_not_silently_accepted(self):
        result = SimpleNamespace(blocks=[self.block(1, "", error=True)])
        with patch.object(ocr, "settings", return_value=SimpleNamespace(ocr_backend="surya")), \
             patch.object(ocr, "engine", return_value=lambda images: [result]):
            with self.assertRaisesRegex(RuntimeError, "document block"):
                ocr.recognize(self.data.getvalue())

    def test_official_manager_shared_with_predictor(self):
        manager = object()
        predictor = object()
        fake = SimpleNamespace(SuryaInferenceManager=lambda: manager,
                               RecognitionPredictor=lambda value: predictor if value is manager else None)
        ocr.engine.cache_clear()
        try:
            with patch.dict(sys.modules, {"surya": fake}), \
                 patch.object(ocr, "settings", return_value=SimpleNamespace(ocr_backend="surya")):
                self.assertIs(ocr.engine(), predictor)
                self.assertIs(ocr.engine(), predictor)
        finally:
            ocr.engine.cache_clear()


if __name__ == "__main__":
    unittest.main()