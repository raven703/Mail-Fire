"""Server regressions: clean/opted-out checks are not detector failures."""
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from PIL import Image

from app.analysis_status import classify_analysis
from app.extraction import extract
from pipeline.semantic_detection import schedule as semantic_schedule


class AnalysisCompletenessTests(SimpleTestCase):
    def test_antivirus_clean_found_disabled_and_unavailable(self):
        for state, expected in (("OK", "ANALYZED"), ("FOUND", "ANALYZED"),
                                ("DISABLED", "ANALYZED"), ("FAILED", "PARTIAL"),
                                ("TIMEOUT", "PARTIAL")):
            with self.subTest(state=state):
                self.assertEqual(classify_analysis([], [state], [], [])[0], expected)

    def test_successful_empty_image_ocr_is_complete(self):
        output = io.BytesIO()
        Image.new("RGB", (10, 10), "white").save(output, format="PNG")
        with (patch("app.extraction.settings", return_value=SimpleNamespace(
                max_objects=10, max_expanded_bytes=100000, ocr_backend="tesseract")),
              patch("app.ocr.recognize", return_value=("", {"page": 1, "blocks": []}))):
            text, status, details = extract(output.getvalue(), "empty.png")
        self.assertEqual(text, "")
        self.assertEqual(status, "ANALYZED")
        self.assertEqual(classify_analysis([(status, details)], [], [], [])[0], "ANALYZED")

    def test_ocr_timeout_is_not_reported_as_empty_success(self):
        output = io.BytesIO()
        Image.new("RGB", (10, 10), "white").save(output, format="PNG")
        with (patch("app.extraction.settings", return_value=SimpleNamespace(
                max_objects=10, max_expanded_bytes=100000, ocr_backend="tesseract")),
              patch("app.ocr.recognize", side_effect=TimeoutError)):
            _, status, details = extract(output.getvalue(), "timeout.png")
        self.assertEqual(status, "FAILED")
        self.assertEqual(classify_analysis([(status, details)], [], [], [])[0], "PARTIAL")

    def test_blank_pdf_does_not_require_ocr(self):
        import pymupdf

        with pymupdf.open() as document:
            document.new_page()
            data = document.tobytes()
        with patch("app.extraction.settings", return_value=SimpleNamespace(
                max_objects=10, max_expanded_bytes=100000, ocr_backend="tesseract")), patch(
                "app.ocr.recognize") as recognize:
            text, status, details = extract(data, "empty.pdf")
        self.assertEqual(text, "")
        self.assertEqual(status, "ANALYZED")
        self.assertFalse(details["ocr_required"])
        recognize.assert_not_called()

    def test_semantic_disabled_or_inapplicable_does_not_schedule(self):
        for config in ({"settings": {"detectors": {"semantic": False}}}, {}):
            with self.subTest(config=config), patch("pipeline.semantic_detection.enqueue") as enqueue:
                message = SimpleNamespace(content=SimpleNamespace(analysis={"configuration_snapshot": config}))
                self.assertIsNone(semantic_schedule(message, "key"))
                enqueue.assert_not_called()

    def test_partial_list_badge_has_no_explanatory_text(self):
        message = SimpleNamespace(pk="mail", is_read=True, processing={
            "state": "PARTIAL", "label": "Неполный анализ", "reason": "private diagnostic"})
        html = render_to_string("records/messages.html", {"page": [message]})
        self.assertIn("Неполный анализ", html)
        self.assertNotIn("private diagnostic", html)
        technical = Path(__file__).resolve().parents[1] / "templates/records/_dlp_additional_checks.html"
        self.assertIn("analysis.engine_errors", technical.read_text())