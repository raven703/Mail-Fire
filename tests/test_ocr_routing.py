"""Synthetic extraction regressions; OCR is mocked, no models or services."""
import base64
import io
import unittest
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import patch

from app.extraction import extract, ocr_filename
from app.ocr_evidence import filter_ocr_text
from app.analysis_status import classify_analysis


class OCRRoutingTests(unittest.TestCase):
    def setUp(self):
        config = SimpleNamespace(max_objects=50, max_expanded_bytes=10*1024**2,
                                 max_archive_depth=3, max_message_bytes=10*1024**2,
                                 ocr_backend="rapidocr")
        self.addCleanup(patch.stopall)
        patch("app.extraction.settings", return_value=config).start()
        patch("app.unified_analysis.settings", return_value=config).start()
        patch("app.advanced_detectors.static_scan",
              return_value={"findings": [], "engines": {}}).start()

    @staticmethod
    def image():
        from PIL import Image
        stream = io.BytesIO()
        Image.new("RGB", (80, 60), "white").save(stream, format="PNG")
        return stream.getvalue()

    @staticmethod
    def recognized(text="same text", confidence=.2):
        return text, {"page": 1, "engine": "rapidocr",
                      "blocks": [{"text": text, "confidence": confidence}] if text else []}

    def test_plain_mail_does_not_call_ocr_even_when_enabled(self):
        from app.unified_analysis import analyze_message
        inner = EmailMessage()
        inner["Subject"] = "Forwarded"
        inner.set_content("Native body")
        inner.add_attachment(b"native attachment", maintype="text", subtype="plain", filename="note.txt")
        outer = EmailMessage()
        outer["Subject"] = "Outer"
        outer.set_content("Body")
        outer.add_attachment(inner, filename="forwarded.eml")
        payload = {"original": base64.b64encode(outer.as_bytes()).decode(), "ocr_enabled": True,
                   "configuration": {"settings": {"detectors": {"static_files": False, "secrets": False}}}}
        with patch("app.detection_evidence.analyze",
                   return_value={"findings": [], "engine_errors": [], "skipped_checks": []}), patch(
                "app.ocr.recognize", side_effect=AssertionError("OCR must not be used")) as recognize:
            def no_ocr(*args):
                self.fail("No OCR broker request for text-only EML")
            row = analyze_message(payload, no_ocr)["attachments"][0]
        recognize.assert_not_called()
        self.assertEqual(row["status"], "ANALYZED")
        self.assertEqual(row["details"]["ocr_state"], "not_required")
        self.assertEqual(filter_ocr_text(row["text"], row["details"], row["name"]), (row["text"], None))

    def test_short_native_pdf_and_blank_page_do_not_call_ocr(self):
        import pymupdf
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((50, 50), "OK")
            pdf.new_page()
            raw = pdf.tobytes()
        with patch("app.ocr.recognize") as recognize:
            for use_ocr in (False, True):
                text, status, details = extract(raw, "short.pdf", use_ocr=use_ocr)
                self.assertEqual(status, "ANALYZED")
                self.assertIn("OK", text)
                self.assertFalse(details["ocr_required"])
                self.assertEqual(filter_ocr_text(text, details, "short.pdf"), (text, None))
        recognize.assert_not_called()

    def test_mixed_pdf_only_raster_region_and_scan_are_recognized(self):
        import pymupdf
        from PIL import Image
        with pymupdf.open() as pdf:
            page = pdf.new_page(width=400, height=400)
            page.insert_text((30, 30), "Long native PDF text remains available")
            page.insert_image(pymupdf.Rect(100, 100, 180, 160), stream=self.image())
            pdf.new_page(width=400, height=400).insert_image(
                pymupdf.Rect(0, 0, 400, 400), stream=self.image(), keep_proportion=False)
            raw = pdf.tobytes()
        with patch("app.ocr.recognize", return_value=self.recognized("same text", .2)) as recognize:
            text, status, details = extract(raw, "mixed.pdf", use_ocr=False)
            self.assertTrue(details["ocr_required"])
            self.assertEqual(status, "PARTIAL")
            recognize.assert_not_called()
            text, status, details = extract(raw, "mixed.pdf")
        self.assertEqual(status, "ANALYZED")
        self.assertEqual(recognize.call_count, 2)
        sizes = [Image.open(io.BytesIO(c.args[0])).size for c in recognize.call_args_list]
        self.assertEqual(sizes, [(160, 120), (800, 800)])
        filtered, stats = filter_ocr_text(text, details, "mixed.pdf")
        self.assertIn("Long native PDF text", filtered)
        self.assertNotIn("same text", filtered)
        self.assertEqual(stats["skipped"], 2)

    def test_nested_mail_duplicate_ocr_never_masks_native_body(self):
        inner = EmailMessage()
        inner["Subject"] = "Forwarded"
        inner.set_content("same text")
        inner.add_attachment(self.image(), maintype="image", subtype="png")
        with patch("app.ocr.recognize", return_value=self.recognized()) as recognize:
            native, status, details = extract(inner.as_bytes(), "forwarded.eml", use_ocr=False)
            self.assertTrue(details["ocr_required"])
            self.assertEqual(status, "PARTIAL")
            recognize.assert_not_called()
            text, status, details = extract(inner.as_bytes(), "forwarded.eml")
        recognize.assert_called_once()
        self.assertEqual(status, "ANALYZED")
        self.assertEqual(text.count("same text"), 2)
        filtered, stats = filter_ocr_text(text, details, "forwarded.eml")
        self.assertEqual(filtered.count("same text"), 1)
        self.assertEqual(stats["reason"], "ocr_low_confidence")
        self.assertEqual(len(text), len(filtered))
        self.assertEqual(ocr_filename("inline", "image/bmp"), "inline.bmp")

    def test_empty_scan_and_failed_scan_preserve_native_text(self):
        inner = EmailMessage()
        inner["Subject"] = "Forwarded"
        inner.set_content("native body")
        inner.add_attachment(self.image(), maintype="image", subtype="png", filename="scan.png")
        with patch("app.ocr.recognize", return_value=self.recognized("")):
            text, status, details = extract(inner.as_bytes(), "forwarded.eml")
        self.assertEqual(status, "ANALYZED")
        self.assertEqual(filter_ocr_text(text, details, "forwarded.eml")[1]["reason"], "")
        with patch("app.ocr.recognize", side_effect=TimeoutError):
            text, status, details = extract(inner.as_bytes(), "forwarded.eml")
        self.assertEqual(status, "PARTIAL")
        self.assertEqual(classify_analysis([(status, details)], [], [], [])[0], "PARTIAL")
        filtered, stats = filter_ocr_text(text, details, "forwarded.eml")
        self.assertIn("native body", filtered)
        self.assertEqual(stats["reason"], "ocr_failed")

    def test_office_only_embedded_raster_images_require_ocr(self):
        from docx import Document
        document = Document()
        document.add_paragraph("Native Office text")
        plain = io.BytesIO()
        document.save(plain)
        document.add_picture(io.BytesIO(self.image()))
        mixed = io.BytesIO()
        document.save(mixed)
        with patch("app.ocr.recognize", return_value=self.recognized("image text", .9)) as recognize:
            text, status, details = extract(plain.getvalue(), "plain.docx")
            self.assertEqual(status, "ANALYZED")
            recognize.assert_not_called()
            text, status, details = extract(mixed.getvalue(), "mixed.docx", use_ocr=False)
            self.assertEqual(status, "PARTIAL")
            self.assertTrue(details["ocr_required"])
            recognize.assert_not_called()
            text, status, details = extract(mixed.getvalue(), "mixed.docx")
        recognize.assert_called_once()
        self.assertEqual(status, "ANALYZED")
        self.assertIn("Native Office text", text)
        self.assertIn("image text", text)
        self.assertEqual(filter_ocr_text(text, details, "mixed.docx")[0], text)


class LegacyOfficeRoutingTests(unittest.TestCase):
    def test_pdf_from_older_converter_still_yields_text(self):
        import base64
        import httpx
        import pymupdf
        from app.check_diagnostics import extraction_check
        from app.config import settings
        from app.legacy_office import convert

        with pymupdf.open() as document:
            document.new_page().insert_text((50, 50), "Legacy document text")
            pdf = document.tobytes()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=pdf))
        client = httpx.Client(transport=transport)
        with (patch.dict("os.environ", {"MICE_CONVERTER_URL": "http://converter:8091"}),
              patch("app.legacy_office.httpx.Client", return_value=client)):
            data, name = convert(b"original", "legacy.doc")
        self.assertEqual(name, "legacy.doc.pdf")
        limits = settings().model_copy(update={"max_objects": 1})
        with (patch("app.extraction.settings", return_value=limits),
              patch("app.analysis_ipc.helper_gateway", return_value={
                  "data": base64.b64encode(data).decode(), "name": name,
              })):
            text, status, details = extract(b"original", "legacy.doc", use_ocr=False)
        self.assertIn("Legacy document text", text)
        self.assertEqual(extraction_check(status, details)["reason_code"], "legacy_office_pdf_fallback")

    def test_nested_office_uses_private_relay_from_real_sandbox(self):
        import zipfile
        from docx import Document
        from app.sandbox import local_call
        document = Document()
        document.add_paragraph("native text from converted legacy document")
        converted = io.BytesIO()
        document.save(converted)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as stream:
            stream.writestr("legacy.doc", b"original legacy bytes")
        with patch("app.legacy_office.convert", return_value=(converted.getvalue(), "legacy.doc.docx")) as converter:
            result = local_call("extract_native", archive.getvalue(), "nested.zip", timeout=20)
        self.assertIn("native text from converted legacy document", result["text"])
        self.assertEqual(result["status"], "PARTIAL")
        self.assertIn({"name": "legacy.doc", "error": "static_scan_failed"}, result["details"]["child_errors"])
        converter.assert_called_once_with(b"original legacy bytes", "legacy.doc")

    def test_nested_conversion_failure_keeps_specific_reason(self):
        import zipfile
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as stream:
            stream.writestr("broken.xls", b"broken")
        with patch("app.analysis_ipc.helper_gateway", return_value={"error": "conversion_failed"}), patch(
                "app.advanced_detectors.static_scan", return_value={"findings": [], "engines": {}}):
            _, status, details = extract(archive.getvalue(), "nested.zip", use_ocr=False)
        self.assertEqual(status, "PARTIAL")
        self.assertEqual(details["child_errors"], [
            {"name": "broken.xls", "error": "legacy_office_conversion_failed"}])

    def test_xls_converts_then_extracts_cells_without_executing_original(self):
        from openpyxl import Workbook
        book = Workbook()
        book.active["A1"] = "legacy cell"
        converted = io.BytesIO()
        book.save(converted)
        config = SimpleNamespace(max_objects=50, max_expanded_bytes=10*1024**2,
                                 max_archive_depth=3, ocr_backend="disabled")
        with patch("app.extraction.settings", return_value=config), patch(
                "app.analysis_ipc.helper_gateway",
                return_value={"data": base64.b64encode(converted.getvalue()).decode(),
                              "name": "legacy.xls.xlsx"}) as helper:
            text, status, details = extract(b"original", "legacy.xls", use_ocr=False)
        helper.assert_called_once_with("legacy_office", b"original", "legacy.xls")
        self.assertIn("legacy cell", text)
        self.assertEqual(status, "ANALYZED")
        self.assertTrue(details["legacy_office_converted"])

    def test_legacy_failure_remains_partial(self):
        config = SimpleNamespace(max_objects=50, max_expanded_bytes=10*1024**2,
                                 max_archive_depth=3, ocr_backend="disabled")
        with patch("app.extraction.settings", return_value=config), patch(
                "app.analysis_ipc.helper_gateway", return_value={"error": "conversion_failed"}):
            _, status, details = extract(b"original", "legacy.xls", use_ocr=False)
        self.assertEqual(status, "PARTIAL")
        self.assertEqual(details["error"], "legacy_office_conversion_failed")
