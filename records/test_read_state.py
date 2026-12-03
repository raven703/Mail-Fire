"""Targeted list ordering and per-user read state regressions."""
from datetime import timedelta
import os
from pathlib import Path
import subprocess
from unittest import skipUnless

from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.utils import timezone

from identity.models import User
from records.models import Blob, Category, CategoryRule, Incident, MailEvent, Message, ReadReceipt


def make_incident(index):
    blob = Blob.objects.create(sha=f"{index:064x}", data=b"mail", size=4)
    message = Message.objects.create(
        original_sha_ref=blob, format="eml", status="ANALYZED",
        subject=f"Read state {index}", created_at=timezone.now() - timedelta(minutes=index),
    )
    event = MailEvent.objects.create(message=message, source="test", source_key=str(index))
    return Incident.objects.create(message=message, event=event, risk=75, findings=[], policy_hits=[],
                                   created_at=message.created_at)


class ReadStateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser("read-state-admin", "test-password-long", originals=True)
        cls.other = User.objects.create_superuser("read-state-other", "test-password-long", originals=True)
        cls.rows = [make_incident(index) for index in range(1, 53)]

    def login(self, user):
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()

    def test_sorting_filters_and_pagination(self):
        self.login(self.user)
        for path, target in (("/messages/", "message"), ("/incidents/", "incident")):
            newest = self.rows[0].message_id if target == "message" else self.rows[0].pk
            oldest = self.rows[-1].message_id if target == "message" else self.rows[-1].pk
            response = self.client.get(path, {"range": "24", "status": "", "page": "2"})
            self.assertEqual(len(response.context["page"]), 2)
            self.assertContains(response, "order=asc")
            self.assertNotIn("page=", response.context["date_sort"]["query"])
            response = self.client.get(path, {"range": "24", "status": "", "sort": "date", "order": "asc"})
            self.assertEqual(response.context["page"][0].pk, oldest)
            self.assertEqual(response.context["page"].paginator.count, 52)
            self.assertContains(response, 'aria-sort="ascending"')
            response = self.client.get(path, {"range": "24", "status": "", "q": "Read state 1"})
            self.assertEqual(response.context["page"][0].pk, newest)
            self.assertEqual(response.context["page"].paginator.count, 11)
            self.assertIn("q=Read+state+1", response.context["date_sort"]["query"])
            response = self.client.get(path, {"range": "24", "status": "", "sort": "date", "order": "asc", "page": "2"})
            self.assertEqual(response.context["page"][-1].pk, newest)

    def test_reading_is_persistent_personal_and_independent(self):
        self.login(self.user)
        row = self.rows[0]
        for path in ("/messages/", "/incidents/"):
            self.assertFalse(self.client.get(path).context["page"][0].is_read)
        self.assertEqual(self.client.get(f"/messages/{row.message_id}/").status_code, 200)
        self.assertTrue(self.client.get("/messages/").context["page"][0].is_read)
        self.assertFalse(self.client.get("/incidents/").context["page"][0].is_read)
        for _ in range(2):
            self.assertEqual(self.client.get(f"/incidents/{row.pk}/").status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.status, "NEW")
        self.assertEqual(ReadReceipt.objects.filter(user=self.user).count(), 2)
        self.client.logout()
        self.login(self.user)
        self.assertTrue(self.client.get("/incidents/").context["page"][0].is_read)
        self.login(self.other)
        self.assertFalse(self.client.get("/messages/").context["page"][0].is_read)
        self.assertFalse(self.client.get("/incidents/").context["page"][0].is_read)

    def test_anonymous_cannot_mark_read(self):
        row = self.rows[0]
        self.assertEqual(self.client.get(f"/messages/{row.message_id}/").status_code, 302)
        self.assertEqual(self.client.get(f"/incidents/{row.pk}/").status_code, 302)
        self.assertFalse(ReadReceipt.objects.exists())


@skipUnless(os.environ.get("MICE_LIST_BROWSER_TEST") == "1", "targeted browser opt-in")
class ListBrowserTests(StaticLiveServerTestCase):
    def test_changed_ui(self):
        User.objects.create_superuser("read-state-browser", "browser-test-password-long", originals=True)
        User.objects.create_superuser("read-state-browser-other", "browser-test-password-long", originals=True)
        rows = [make_incident(index) for index in range(1, 53)]
        category = Category.objects.create(pk="read-state-browser-category", name="Browser category", mode="custom")
        for index in range(12):
            CategoryRule.objects.create(category=category, title=f"Rule {index}", kind="keywords",
                                        config={"phrases": ["secret"]})
        root = Path(__file__).resolve().parents[1]
        subprocess.run(["python3", str(root / "scripts/check_read_state_browser.py"), self.live_server_url,
                        rows[0].message_id, rows[0].pk, category.pk], check=True, timeout=150)