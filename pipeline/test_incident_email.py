from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase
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
