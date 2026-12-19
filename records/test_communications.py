from django.test import SimpleTestCase, TestCase
from django.template.loader import get_template
from django.utils import timezone

from records.communications import activity, index_message, pairs
from records.models import Address, Blob, CommunicationEdge, Identity, Message


class CommunicationTests(SimpleTestCase):
    def test_pairs_normalize_deduplicate_and_never_connect_recipients(self):
        self.assertEqual(pairs("A@EXAMPLE.ORG", ["b@example.org", " B@EXAMPLE.ORG", "c@example.org", "invalid"]),
                         [("a@example.org", "b@example.org"), ("a@example.org", "c@example.org")])

    def test_templates(self):
        for name in ("catalog", "_catalog_card"):
            get_template("records/" + name + ".html")


class CommunicationDatabaseTests(TestCase):
    def test_reanalysis_alias_deduplication_and_retention(self):
        owner = Identity.objects.create(name="Сотрудник")
        Address.objects.create(email="one@example.org", identity=owner)
        Address.objects.create(email="two@example.org", identity=owner)
        blob = Blob.objects.create(sha="a" * 64, data=b"x", size=1)
        message = Message.objects.create(original_sha_ref=blob, format="eml", sender="outside@example.org",
                                         recipients=["one@example.org", "two@example.org"])
        self.assertTrue(index_message(message))
        self.assertFalse(index_message(message))
        self.assertEqual(CommunicationEdge.objects.count(), 2)
        report = activity(["one@example.org", "two@example.org"], now=timezone.now())
        self.assertEqual(report["incoming"], 1)
        self.assertEqual(report["top"][0]["count"], 1)
        message.recipients = ["one@example.org"]
        message.save(update_fields=["recipients"])
        self.assertTrue(index_message(message))
        self.assertEqual(CommunicationEdge.objects.count(), 1)
        message.delete()
        self.assertFalse(CommunicationEdge.objects.exists())
