"""Synthetic nested-mail coverage; no real messages or model artifacts."""
import asyncio
import base64
from contextlib import nullcontext
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.test import SimpleTestCase, TransactionTestCase, override_settings

from app.unified_analysis import analyze_message


def nested_eml():
    outer = EmailMessage()
    outer["Subject"] = "Synthetic notification"
    outer["From"] = "sender@example.invalid"
    outer["To"] = "recipient@example.invalid"
    outer.set_content("Synthetic outer body")
    for index in (1, 2):
        inner = EmailMessage()
        inner["Subject"] = f"Synthetic original {index}"
        inner.set_content(f"Synthetic inner body {index}")
        inner.add_attachment(f"Synthetic attachment {index}".encode(),
                             maintype="text", subtype="plain", filename=f"note-{index}.txt")
        outer.add_attachment(inner, filename=f"original-{index}.eml")
    return outer.as_bytes()


class NestedMailExtractionTests(SimpleTestCase):
    def analyze(self, raw):
        def detect(payload):
            self.documents = payload["documents"]
            return {"findings": [], "engine_errors": [], "skipped_checks": []}

        limits = SimpleNamespace(max_message_bytes=1024**2, max_objects=20,
                                 max_expanded_bytes=1024**2, max_archive_depth=3, ocr_backend="disabled")
        with patch("app.detection_evidence.analyze", side_effect=detect), patch(
                "app.unified_analysis.settings", return_value=limits), patch(
                "app.extraction.settings", return_value=limits), patch(
                "app.advanced_detectors.static_scan", return_value={"findings": [], "engines": {}}):
            return analyze_message({"original": base64.b64encode(raw).decode(), "ocr_enabled": False,
                "configuration": {"settings": {"detectors": {"static_files": False, "secrets": False}}}},
                lambda *args: self.fail("Native text must not require OCR"))

    def assert_coverage(self, result):
        self.assertEqual(len(result["attachments"]), 2)
        self.assertEqual(len(self.documents), 3)
        self.assertIn("Synthetic outer body", self.documents[0]["text"])
        for index, row in enumerate(result["attachments"], 1):
            self.assertEqual(row["status"], "ANALYZED")
            self.assertIn(f"Synthetic inner body {index}", row["text"])
            self.assertIn(f"Synthetic attachment {index}", row["text"])
            self.assertEqual(row["details"]["children"], ["ANALYZED"])
            self.assertEqual(self.documents[index]["text"], row["text"])

    def test_eml_with_two_nested_emls_and_their_attachments(self):
        self.assert_coverage(self.analyze(nested_eml()))

    def test_msg_adapter_passes_both_emls_to_recursive_extraction(self):
        # The existing reader has no MSG writer. Mock only the third-party
        # container reader; recursive EML parsing/extraction remains real.
        from app.mail import parse_mail
        attachments = parse_mail(nested_eml())["attachments"]
        msg = SimpleNamespace(subject="Synthetic notification", sender="sender@example.invalid",
            to="recipient@example.invalid", cc="", bcc="", header=None, body="Synthetic outer body",
            attachments=[SimpleNamespace(data=data, longFilename=name, shortFilename=None)
                         for name, _, data in attachments])
        with patch("extract_msg.openMsg", return_value=nullcontext(msg)):
            self.assert_coverage(self.analyze(bytes.fromhex("d0cf11e0a1b11ae1") + b"synthetic reader fixture"))


@override_settings(MICE_UNIFIED_ANALYSIS_ENABLED=True)
class NestedMailSmtpTests(TransactionTestCase):
    def test_smtp_data_accepts_nested_eml_without_altering_original(self):
        from pipeline.smtp import Collector
        from records.models import Message
        raw = nested_eml()

        collector = Collector(networks="127.0.0.0/8")
        collector.authorize = AsyncMock(return_value=(None, {"max_bytes": 1024**2}))
        response = asyncio.run(collector.handle_DATA(None, SimpleNamespace(peer=("127.0.0.1", 12345)),
            SimpleNamespace(original_content=raw, mail_from="sender@example.invalid",
                            rcpt_tos=["recipient@example.invalid"])))
        self.assertEqual(response, "250 Stored")
        message = Message.objects.select_related("original_sha_ref").get()
        self.assertEqual(bytes(message.original_sha_ref.data), raw)
        from pipeline.models import WorkItem
        self.assertTrue(WorkItem.objects.filter(payload__message_id=message.pk, kind="analysis.analyze").exists())