"""Targeted Django/PostgreSQL checks for the new module only."""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.template.loader import get_template
from django.utils import timezone

from records.models import Address, Blob, Identity, Message, UebaDaily, UebaDay, UebaProfile
from records.ueba import collect, inbound_spam, scoped_entity, step
from records.ueba_config import defaults


class UebaScopeTests(SimpleTestCase):
    def test_trust_and_scope(self):
        config = {**defaults(), "enabled": True, "domains": ["example.org"]}
        self.assertIsNone(scoped_entity("x@external.org", [], config))
        self.assertIsNone(scoped_entity("x@sub.example.org", [], config))
        self.assertEqual(scoped_entity("x@example.org", [], config)["kind"], "address")
        self.assertFalse(inbound_spam({"X-Spam-Status": "Yes, score=12"}, False))
        self.assertTrue(inbound_spam({"X-Spam-Status": "Yes, score=12"}, True))
        self.assertFalse(inbound_spam({"X-Spam-Status": ["Yes", "No"]}, True))
        with patch("records.ueba.next_day") as work:
            self.assertEqual(step({**config, "enabled": False}), {"status": "disabled"})
            self.assertEqual(step({**config, "domains": []}), {"status": "disabled"})
            work.assert_not_called()

    def test_new_templates_compile(self):
        for name in ("ueba", "ueba_profile", "ueba_settings", "_ueba_reason", "_ueba_message_context"):
            get_template("records/" + name + ".html")


class UebaDatabaseTests(TestCase):
    def test_scoped_deduplicated_aliases_checkpoint_and_external_sender(self):
        person = Identity.objects.create(name="Сотрудник", department="ИТ")
        Address.objects.create(email="a@example.org", identity=person, kind="internal")
        Address.objects.create(email="alias@example.org", identity=person, kind="internal")
        for idx, (sender, recipients) in enumerate([
            ("outside@example.net", ["a@example.org", "alias@example.org", "a@example.org"]),
            ("a@example.org", ["external@example.net", "external@example.net"]),
            ("outside@example.net", ["other@example.net"]),
        ]):
            blob = Blob.objects.create(sha=str(idx) * 64, data=b"x", size=1)
            Message.objects.create(original_sha_ref=blob, format="eml", sender=sender, recipients=recipients, status="ANALYZED")
        day = UebaDay.objects.create(generation=1, date=timezone.now().date())
        config = {**defaults(), "enabled": True, "domains": ["example.org"]}
        self.assertEqual(collect(day, config), 3)
        row = UebaDaily.objects.get(day=day)
        self.assertEqual(row.profile.identity_id, person.pk)
        self.assertEqual(row.values["incoming"], 1)
        self.assertEqual(row.values["outgoing"], 1)
        self.assertEqual(row.values["external_contacts"], 1)
        self.assertEqual(UebaProfile.objects.count(), 1)
        self.assertEqual(collect(day, config), 0)
        row.refresh_from_db()
        self.assertEqual(row.values["outgoing"], 1)
