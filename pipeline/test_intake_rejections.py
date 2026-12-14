import asyncio
import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from pipeline.rejections import SMTP_PREFIX, UPLOAD_PREFIX, ZIP_PREFIX, record_rejection, smtp_rejections
from records.models import ImportRecord, MailEvent, Message


class RejectionRecordsTests(TestCase):
    def test_refusals_are_not_deliveries_and_are_idempotent_when_scoped(self):
        for _ in range(2):
            record_rejection(UPLOAD_PREFIX, "bad.eml", "too large", identity="batch:1")
        record_rejection(SMTP_PREFIX, "SMTP", "552")
        record_rejection(SMTP_PREFIX, "SMTP", "552")
        self.assertEqual(ImportRecord.objects.filter(status="REJECTED").count(), 3)
        self.assertEqual(smtp_rejections().count(), 2)
        self.assertFalse(Message.objects.exists())
        self.assertFalse(MailEvent.objects.exists())

    def test_live_counts_size_refusals_separately(self):
        from records.analytics_dashboard import snapshot
        record_rejection(SMTP_PREFIX, "SMTP", "552")
        record_rejection(UPLOAD_PREFIX, "bad.eml", "too large")
        data = snapshot(timezone.now())["activity"]
        self.assertEqual(data["smtp_rejected"], 1)
        self.assertEqual(data["smtp_receipts"], 0)
        self.assertEqual(data["received"], 0)


class ArchiveAcceptanceTests(SimpleTestCase):
    def test_valid_members_and_refusals_persist_in_same_job(self):
        from pipeline.bundles import expand_bundle
        job = SimpleNamespace(pk=uuid4(), token=uuid4(), payload={
            "blob_sha": "blob", "name": "mail.zip", "source_key": "test"})
        report = {"members": [["good.eml", base64.b64encode(b"mail").decode()]],
                  "rejected": [{"name": "large.eml", "size": 20, "reason": "message_size"}],
                  "archive_error": ""}
        with patch("pipeline.bundles.Blob.objects.get", return_value=SimpleNamespace(data=b"zip")), \
             patch("pipeline.bundles.call", return_value=report) as call, \
             patch("pipeline.bundles.transaction.atomic"), patch("pipeline.bundles.locked_current"), \
             patch("pipeline.bundles.accept", return_value=SimpleNamespace(message_id="saved")) as accept, \
             patch("pipeline.bundles.record_rejection") as rejected, patch("pipeline.bundles.finish") as finish:
            expand_bundle(job)
            self.assertEqual(call.call_args.args[0], "upload_members_partial")
            accept.assert_called_once()
            rejected.assert_called_once()
            self.assertEqual(finish.call_args.args[2], {"message_ids": ["saved"], "accepted": 1, "rejected": 1})

    def test_invalid_archive_creates_no_message(self):
        from pipeline.bundles import expand_bundle
        job = SimpleNamespace(pk=uuid4(), token=uuid4(), payload={
            "blob_sha": "blob", "name": "mail.zip", "source_key": "test"})
        report = {"members": [], "rejected": [], "archive_error": "unsafe_path"}
        with patch("pipeline.bundles.Blob.objects.get", return_value=SimpleNamespace(data=b"zip")), \
             patch("pipeline.bundles.call", return_value=report), \
             patch("pipeline.bundles.transaction.atomic"), patch("pipeline.bundles.locked_current"), \
             patch("pipeline.bundles.accept") as accept, patch("pipeline.bundles.record_rejection") as reject, \
             patch("pipeline.bundles.finish") as finish:
            expand_bundle(job)
            accept.assert_not_called()
            reject.assert_called_once()
            self.assertEqual(finish.call_args.args[2]["archive_error"], "unsafe_path")


class SMTPProtocolTests(SimpleTestCase):
    @override_settings(MICE_MAX_MESSAGE_BYTES=128)
    def test_declared_size_and_data_size_are_refused_once_and_next_mail_accepted(self):
        # Actual loopback protocol, not just direct handle_DATA calls. No DB
        # or production SMTP traffic; storage and refusal log are mocked.
        import socket
        import smtplib
        from pipeline.smtp import Collector
        from pipeline.smtp_protocol import IntakeController

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        controller = IntakeController(Collector("127.0.0.1"), hostname="127.0.0.1",
                                      port=port, data_size_limit=128, decode_data=False)
        with patch("pipeline.smtp_protocol.record_rejection") as reject, patch("pipeline.smtp.accept") as accept:
            controller.start()
            try:
                with smtplib.SMTP("127.0.0.1", port, timeout=5) as client:
                    client.ehlo()
                    self.assertEqual(client.mail("test@example.invalid", options=["SIZE=200"])[0], 552)
                    self.assertEqual(client.mail("test@example.invalid")[0], 250)
                    self.assertEqual(client.rcpt("bcc@example.invalid")[0], 250)
                    code, _ = client.data(b"Subject: test\r\n\r\n" + b"x"*180)
                    self.assertEqual(code, 552)
                    self.assertEqual(client.mail("test@example.invalid")[0], 250)
                    self.assertEqual(client.rcpt("bcc@example.invalid")[0], 250)
                    self.assertEqual(client.data(b"Subject: test\r\n\r\nBody")[0], 250)
            finally:
                controller.stop()
            self.assertEqual(reject.call_count, 2)
            self.assertIn("MAIL", reject.call_args_list[0].args[2])
            self.assertIn("DATA", reject.call_args_list[1].args[2])
            accept.assert_called_once()
