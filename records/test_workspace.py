from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase

from records.incident_presentation import incident_overview
from records.workspace import access, message_reader_headers, original_message, update_investigation


class WorkspaceTests(SimpleTestCase):
    def test_originals_capability_is_independent(self):
        request = RequestFactory().get("/")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda value: value != "identity.view_originals")
        self.assertIsNone(access(request))
        self.assertEqual(original_message(request, "message").status_code, 403)

    def test_observer_cannot_mutate(self):
        request = RequestFactory().post("/")
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda value: value == "identity.access_mice")
        self.assertEqual(access(request, write=True).status_code, 403)

    def test_investigation_updates_are_atomic_and_audited(self):
        actor = SimpleNamespace(pk="actor", has_perm=lambda value: True)
        row = SimpleNamespace(pk="incident", status="NEW", assignee_ref_id=None, save=lambda **kwargs: None)
        with (
            patch("django.db.transaction.Atomic.__enter__"),
            patch("django.db.transaction.Atomic.__exit__"),
            patch("records.workspace.User.objects.select_for_update") as users,
            patch("records.workspace.Incident.objects.select_for_update") as locked,
            patch("records.workspace.Comment.objects.create") as comment,
            patch("records.workspace.Audit.objects.create") as audit,
        ):
            users.return_value.get.return_value = actor
            locked.return_value.get.return_value = row
            update_investigation(actor, "incident", status="REVIEW", comment=" review ")
        self.assertEqual(row.status, "REVIEW")
        comment.assert_called_once_with(incident=row, account_id="actor", text="review")
        self.assertEqual(audit.call_args.kwargs["details"]["before"]["status"], "NEW")

    def test_incident_template_hides_sensitive_findings(self):
        attachment = SimpleNamespace(pk="attachment", name="private-attachment")
        incident = SimpleNamespace(
            pk="incident", message_id="message", status="NEW", risk=70, findings=[],
            policy_hits=[{"name": "Policy", "active": True, "findings": [{"excerpt": "sensitive-evidence"}]}],
            message=SimpleNamespace(content=SimpleNamespace(text="<script>email</script>", analysis={})),
        )
        context = {"incident": incident, "overview": incident_overview(incident),
                   "processing": {"previous_evidence": True}, "incident_attachments": [attachment],
                   "perms": {"identity": {"view_originals": False}}}
        restricted = render_to_string("records/incident.html", context)
        for value in ("sensitive-evidence", "private-attachment", "email"):
            self.assertNotIn(value, restricted)
        context["perms"]["identity"]["view_originals"] = True
        with patch("policy_engine.templatetags.evidence_history.AnalysisRevision.objects.filter") as revisions, \
             patch("policy_engine.templatetags.evidence_history.CategoryRule.all_objects.filter"), \
             patch("policy_engine.templatetags.evidence_history.Setting.objects.filter") as settings:
            revisions.return_value.order_by.return_value = []
            settings.return_value.first.return_value = None
            incident.message.content_id = None
            html = render_to_string("records/incident.html", context)
        self.assertIn("sensitive-evidence", html)
        self.assertIn("&lt;script&gt;email&lt;/script&gt;", html)
        self.assertIn("private-attachment", html)
        self.assertIn("Сохранённое совпадение", html)
        self.assertNotIn("Сохранённое действующее совпадение", html)

    def test_reader_uses_date_header_not_receipt_timestamp(self):
        message = SimpleNamespace(sender="fallback@example.test", headers={
            "DATE": "Fri, 04 Dec 2026 17:30:00 +0300",
            "From": "Sender <sender@example.test>",
            "To": ["one@example.test", "two@example.test"],
            "Cc": "copy@example.test",
        })
        result = message_reader_headers(message)
        self.assertEqual(result["sent"], "04.12.2026 17:30:00 (UTC+03:00)")
        self.assertEqual(result["to"], "one@example.test, two@example.test")
        self.assertEqual(result["to_preview"], "one@example.test; two@example.test")
        self.assertEqual(result["cc"], "copy@example.test")
        self.assertEqual(result["from"], "Sender <sender@example.test>")

    def test_reader_recipient_preview_counts_remaining_only_above_four(self):
        for count in (0, 1, 2, 4, 5, 6, 105):
            addresses = [f"person{index}@example.test" for index in range(count)]
            with self.subTest(count=count):
                message = SimpleNamespace(sender="sender@example.test", headers={"To": ", ".join(addresses)},
                                          recipients=addresses)
                result = message_reader_headers(message)
                expected = "; ".join(addresses[:2] if count > 4 else addresses)
                if count > 4:
                    expected += f"; (+{count - 2})"
                self.assertEqual(result["to_preview"], expected)
                self.assertEqual(message.recipients, addresses)
                self.assertEqual(message.headers["To"], ", ".join(addresses))

    def test_reader_recipient_preview_parses_quoted_names_and_groups(self):
        message = SimpleNamespace(sender="sender@example.test", headers={"To": [
            '"Surname, Name" <one@example.test>',
            'Team: two@example.test, three@example.test, four@example.test, five@example.test;',
        ]}, recipients=[])
        self.assertEqual(message_reader_headers(message)["to_preview"], "one@example.test; two@example.test; (+3)")

    def test_reader_recipient_preview_falls_back_to_envelope_recipients(self):
        message = SimpleNamespace(sender="sender@example.test", headers={},
                                  recipients=[f"person{index}@example.test" for index in range(100)])
        self.assertEqual(message_reader_headers(message)["to_preview"], "person0@example.test; person1@example.test; (+98)")

    def test_reader_handles_absent_and_invalid_dates(self):
        message = SimpleNamespace(sender="fallback@example.test", headers={})
        self.assertEqual(message_reader_headers(message)["sent"], "")
        self.assertFalse(message_reader_headers(message)["date_invalid"])
        message.headers = {"Date": "invalid"}
        self.assertTrue(message_reader_headers(message)["date_invalid"])
        message.headers = {"Date": "Fri, 04 Dec 2026 17:30:00 -0000"}
        self.assertIn("часовой пояс не указан", message_reader_headers(message)["sent"])
