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
from pipeline.horizon_detection import schedule as horizon_schedule
from pipeline.semantic_detection import schedule as semantic_schedule


class AnalysisCompletenessTests(SimpleTestCase):
    def test_antivirus_clean_found_disabled_and_unavailable(self):
        for state, expected in (("OK", "ANALYZED"), ("FOUND", "ANALYZED"),
                                ("DISABLED", "ANALYZED"), ("FAILED", "PARTIAL"),
                                ("TIMEOUT", "PARTIAL")):
            with self.subTest(state=state):
                self.assertEqual(classify_analysis([], [state], [], [])[0], expected)

    def test_llm_empty_results_complete_but_real_errors_remain_partial(self):
        from pipeline.llm_detection import persist

        for errors in ([], [{"engine": "llm", "error": "TimeoutError"}]):
            source = SimpleNamespace(pk="source", text="public", version="1", analysis={
                "configuration_snapshot": {}, "findings": [], "engine_errors": []})
            message = SimpleNamespace(pk="message", content_id="source", content=source,
                                      status="ANALYZED", error=None, save=lambda **kwargs: None)
            job = SimpleNamespace(pk="job", token="token", payload={"message_id": "message"})
            with (patch("pipeline.llm_detection.locked_current"),
                  patch("pipeline.llm_detection.Message.objects.select_for_update") as locked,
                  patch("pipeline.llm_detection.Content.objects.get_or_create", return_value=(source, True)),
                  patch("pipeline.llm_detection.finish"),
                  patch("policy_engine.service.request_evaluation", return_value=SimpleNamespace(pk="policy"))):
                locked.return_value.filter.return_value.first.return_value = message
                persist(job, source, None, {}, errors)
            self.assertEqual(message.status, "PARTIAL" if errors else "ANALYZED")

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

    def test_short_or_empty_pdf_after_successful_ocr_is_complete(self):
        import pymupdf

        with pymupdf.open() as document:
            document.new_page()
            data = document.tobytes()
        for text in ("", "OK"):
            with self.subTest(text=text), patch("app.extraction.settings", return_value=SimpleNamespace(
                    max_objects=10, max_expanded_bytes=100000, ocr_backend="tesseract")), patch(
                    "app.ocr.recognize", return_value=(text, {"page": 1, "blocks": []})):
                self.assertEqual(extract(data, "empty.pdf")[1], "ANALYZED")

    def test_horizon_semantic_disabled_or_inapplicable_do_not_schedule(self):
        for schedule, engine in ((horizon_schedule, "horizon"), (semantic_schedule, "semantic")):
            for config in ({"settings": {"detectors": {engine: False}}}, {}):
                with self.subTest(engine=engine, config=config), patch(
                        "pipeline." + ("horizon_detection" if engine == "horizon" else "semantic_detection") + ".enqueue") as enqueue:
                    message = SimpleNamespace(content=SimpleNamespace(analysis={"configuration_snapshot": config}))
                    self.assertIsNone(schedule(message, "key"))
                    enqueue.assert_not_called()

    def test_partial_list_badge_has_no_explanatory_text(self):
        message = SimpleNamespace(pk="mail", is_read=True, processing={
            "state": "PARTIAL", "label": "Неполный анализ", "reason": "private diagnostic"})
        html = render_to_string("records/messages.html", {"page": [message]})
        self.assertIn("Неполный анализ", html)
        self.assertNotIn("private diagnostic", html)
        technical = Path(__file__).resolve().parents[1] / "templates/records/_message_tabs.html"
        self.assertIn("message.content.analysis.engine_errors", technical.read_text())