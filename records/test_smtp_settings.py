from django.test import TestCase
from identity.models import User
from records.models import Setting, Audit


class SMTPSettingsTests(TestCase):
    def setUp(self):
        user = User.objects.create_superuser("smtp-admin", "long-test-password")
        self.client.force_login(user)
        session = self.client.session
        session["mice_access_version"] = user.access_version
        session.save()

    def test_save_and_reject_open_network(self):
        data = {"enabled": "on", "networks": "192.0.2.1\n2001:db8::/64",
                "max_bytes": "1048576", "starttls": "on"}
        self.assertEqual(self.client.post("/settings/mail-intake/", data).status_code, 302)
        value = Setting.objects.get(pk="smtp_intake").value
        self.assertEqual(value["networks"], "192.0.2.1/32, 2001:db8::/64")
        self.assertTrue(value["starttls"])
        self.assertTrue(Audit.objects.filter(action="smtp_intake_configuration").exists())
        self.client.post("/settings/mail-intake/", data | {"networks": "0.0.0.0/0"})
        self.assertEqual(Setting.objects.get(pk="smtp_intake").value, value)

    def test_requires_admin(self):
        self.client.logout()
        self.assertIn(self.client.get("/settings/mail-intake/").status_code, (302, 403))
