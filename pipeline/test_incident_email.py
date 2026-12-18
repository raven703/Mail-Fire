from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.db import IntegrityError, transaction
from django.template.loader import get_template

from pipeline import incident_email as email
from records import incident_email as views


class IncidentEmailTests(SimpleTestCase):
    @patch.object(email, "internal_domains", return_value="corp.example, other.example")
    def test_internal_address_only(self, domains):
        self.assertEqual(email.internal_mailbox("soc@Dept.Corp.Example"), "soc@dept.corp.example")
        with self.assertRaises(ValueError):
            email.internal_mailbox("soc@notcorp.example")
        with self.assertRaises(ValueError):
            email.internal_mailbox("soc@corp.example\r\nBcc: other@corp.example")

    def test_origin_requires_https_and_no_credentials_or_tail(self):
        self.assertEqual(email._origin("https://mice.corp.example:8443/"), "https://mice.corp.example:8443")
        for value in ("http://mice.corp.example", "https://other@mice.corp.example",
                      "https://mice.corp.example/a", "https://mice.corp.example?q=1",
                      "https://mice.corp.example\\evil.example"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                email._origin(value)

    @patch.object(email, "enqueue")
    @patch.object(email.Outbox.objects, "get_or_create")
    @patch.object(email.Category.objects, "filter")
    @patch.object(email, "internal_domains", return_value="corp.example")
    @patch.object(email, "configuration")
    def test_severity_and_minimal_snapshot(self, config, domains, category, outbox, enqueue):
        config.return_value = {"enabled": True, "minimum": "HIGH", "recipient": "soc@corp.example"}
        category.return_value.values_list.return_value = [("passport", "Паспорт РФ")]
        outbox.return_value = (SimpleNamespace(pk="outbox"), True)
        incident = SimpleNamespace(pk="incident", risk=69, display_number="INC-000001",
                                   created_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
                                   findings=[{"category": "passport", "source": "visual-reference",
                                              "excerpt": "sensitive", "filename": "private.pdf", "reason": "raw"}])
        email.incident_notice(incident)
        outbox.assert_not_called()
        incident.risk = 70
        email.incident_notice(incident)
        self.assertEqual(outbox.call_args.kwargs["destination"], "mailto:soc@corp.example")
        self.assertEqual(outbox.call_args.kwargs["defaults"]["payload"], {
            "incident_id": "incident", "incident_number": "INC-000001", "severity": "HIGH",
            "time": "2026-12-18T00:00:00+00:00",
            "categories": [{"name": "Паспорт РФ", "methods": ["визуальный детектор"]}],
        })
        enqueue.assert_called_once_with("notifications.deliver", {"outbox_id": "outbox"},
                                        "notification:outbox", max_attempts=8)

    @patch.object(email, "_send")
    @patch.object(email, "_current_recipient")
    def test_notice_cancels_stale_recipient_and_uses_configured_https_origin(self, allowed, send):
        row = SimpleNamespace(pk="outbox", destination="mailto:soc@corp.example", payload={
            "incident_id": "incident", "incident_number": "INC-000001", "severity": "HIGH",
            "time": "2026-12-18T00:00:00+00:00",
            "categories": [{"name": "Паспорт РФ", "methods": ["визуальный детектор"]}],
        })
        allowed.return_value = False
        self.assertFalse(email.deliver_notice(row))
        send.assert_not_called()
        allowed.return_value = True
        with patch.dict(email.os.environ, {"MICE_INCIDENT_BASE_URL": "https://mice.corp.example"}):
            self.assertTrue(email.deliver_notice(row))
        address, subject, body, identity = send.call_args.args
        self.assertEqual((address, subject, identity), ("soc@corp.example", "INC-000001 · HIGH", "outbox"))
        self.assertIn("Паспорт РФ: визуальный детектор", body)
        self.assertIn("https://mice.corp.example/incidents/incident/", body)

    @patch.object(email, "_transport", return_value=("smtp.corp.example", 587, "starttls", "mice@corp.example", "user"))
    @patch.object(email, "PASSWORD_PATH")
    @patch.object(email.smtplib, "SMTP")
    def test_starttls_before_login_and_one_recipient(self, smtp, password, transport):
        password.open.return_value.__enter__.return_value.read.return_value = "mock-secret\n"
        email._send("soc@corp.example", "INC-000001 · HIGH", "metadata", "stable")
        transport = smtp.return_value
        self.assertEqual([call[0] for call in transport.method_calls],
                         ["ehlo", "starttls", "ehlo", "login", "send_message", "close"])
        self.assertTrue(transport.starttls.call_args.kwargs["context"].check_hostname)
        message = transport.send_message.call_args.args[0]
        self.assertEqual(message["Message-ID"], "<mice-stable@corp.example>")
        self.assertEqual(transport.send_message.call_args.kwargs["to_addrs"], ["soc@corp.example"])

    @patch.object(email, "_transport", return_value=("smtp.corp.example", 587, "starttls", "mice@corp.example", ""))
    @patch.object(email.smtplib, "SMTP")
    def test_failed_tls_never_sends_plaintext(self, smtp, transport):
        smtp.return_value.starttls.side_effect = email.ssl.SSLCertVerificationError("test")
        with self.assertRaises(email.ssl.SSLCertVerificationError):
            email._send("soc@corp.example", "INC-000001 · HIGH", "metadata", "stable")
        smtp.return_value.login.assert_not_called()
        smtp.return_value.send_message.assert_not_called()

    def test_settings_template_and_admin_guard(self):
        get_template("records/incident_email.html")
        request = RequestFactory().get("/settings/incident-email/")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda _: False)
        self.assertEqual(views.page(request).status_code, 403)

    @patch.object(views.transaction, "atomic")
    @patch.object(views.Audit.objects, "create")
    @patch.object(views, "enqueue", return_value=SimpleNamespace(pk="test"))
    @patch.object(email, "internal_domains", return_value="corp.example")
    @patch.object(views, "configuration",
                  return_value={"enabled": False, "minimum": "HIGH", "recipient": "soc@corp.example"})
    def test_test_action_queues_only_saved_recipient(self, config, domains, enqueue, audit, atomic):
        request = RequestFactory().post("/settings/incident-email/", {"action": "test", "recipient": "other@outside.example"})
        request.user = SimpleNamespace(is_authenticated=True, pk="admin", has_perm=lambda _: True)
        self.assertEqual(views.page(request).status_code, 302)
        self.assertEqual(enqueue.call_args.args[:2], (email.TEST_KIND, {"recipient": "soc@corp.example"}))


class IncidentEmailDatabaseTests(TestCase):
    def setUp(self):
        from records.models import Blob, Incident, MailEvent, Message, Setting

        blob = Blob.objects.create(sha="a" * 64, data=b"fixture", size=7)
        message = Message.objects.create(original_sha_ref=blob, format="eml")
        event = MailEvent.objects.create(message=message, source="test", source_key="email-notice")
        self.incident = Incident.objects.create(message=message, event=event, risk=70, findings=[])
        Setting.objects.update_or_create(pk=email.KEY, defaults={"value": {
            "enabled": True, "minimum": "HIGH", "recipient": "soc@corp.example"}})

    @patch.object(email, "internal_domains", return_value="corp.example")
    def test_outbox_and_queue_are_unique_on_repeated_notice(self, domains):
        from pipeline.models import WorkItem

        email.incident_notice(self.incident)
        email.incident_notice(self.incident)
        row = email.Outbox.objects.get(incident=self.incident)
        self.assertEqual(WorkItem.objects.filter(kind="notifications.deliver").count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            email.Outbox.objects.create(incident=self.incident, destination=row.destination, payload={})

    @patch.object(email, "internal_domains", return_value="corp.example")
    @patch.object(email, "_send")
    def test_sent_outbox_is_not_delivered_again(self, send, domains):
        from pipeline import notifications
        from pipeline.models import WorkItem
        from pipeline.services import claim

        email.incident_notice(self.incident)
        job = claim(WorkItem.objects.get(kind="notifications.deliver").pk, "test")
        with patch.dict(email.os.environ, {"MICE_INCIDENT_BASE_URL": "https://mice.corp.example"}):
            notifications.deliver(job)
            with patch.object(notifications, "locked_current"), patch.object(notifications, "finish"):
                notifications.deliver(job)
        send.assert_called_once()
        self.assertEqual(email.Outbox.objects.get(incident=self.incident).status, "SENT")
