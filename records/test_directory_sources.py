from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.test import SimpleTestCase, TestCase, override_settings
from django.template.loader import get_template

from records.ad_client import DirectoryConfig, DirectoryError, PAGING_OID, parse_people, read_directory
from records.directory_credentials import decrypt_password, encrypt_password
from records.directory_sources import SourceForm, source_config
from records.models import DirectorySource

SOURCE = "12345678-9abc-4def-8123-456789abcdef"
ENTRY = "11223344-5566-7788-99aa-bbccddeeff00"


class DirectorySourcesTests(SimpleTestCase):
    def config(self, protocol="starttls"):
        return DirectoryConfig(SOURCE, "ldap.example.org", "ou=people,dc=example,dc=org", "uid=reader",
                               "test-password", "", provider="openldap", protocol=protocol, port=389, revision=1)

    def test_generic_mapping_and_aliases(self):
        rows = [{"type": "searchResEntry", "raw_attributes": {
            "entryUUID": [ENTRY.encode()], "cn": [b"Employee"], "ou": [b"IT"],
            "mail": [b"one@example.org", b"two@example.org"], "uid": [b"login"], "title": [b"Engineer"],
        }}]
        person, = parse_people(rows, SOURCE, "openldap", web=True)
        self.assertEqual(person.key, SOURCE + ":" + ENTRY)
        self.assertEqual(person.addresses, ("one@example.org", "two@example.org"))
        self.assertEqual(person.primary, "one@example.org")
        self.assertEqual(person.login, "login")
        self.assertEqual(person.position, "Engineer")

    def test_starttls_failure_never_binds_plain(self):
        with patch("ldap3.Connection") as connector, patch("ldap3.Server"), patch("ldap3.Tls"):
            conn = connector.return_value
            conn.start_tls.return_value = False
            with self.assertRaises(DirectoryError):
                read_directory(self.config())
            conn.bind.assert_not_called()
            conn.unbind.assert_called_once()

    @override_settings(SECRET_KEY="isolated-test-key")
    def test_credentials_not_stored_as_plaintext(self):
        secret = "test-password-123"
        value = encrypt_password(secret)
        self.assertNotIn(secret, value)
        self.assertEqual(decrypt_password(value), secret)
        with override_settings(SECRET_KEY="a-different-key"):
            with self.assertRaises(DirectoryError):
                decrypt_password(value)

    def test_template(self):
        get_template("records/ad_directory.html")


class SourceDatabaseTests(TestCase):
    def test_plain_ldap_requires_explicit_confirmation(self):
        values = {"name": "LDAP test", "provider": "openldap", "host": "ldap.example.org", "protocol": "ldap",
                  "port": 389, "bind_dn": "uid=reader", "password": "test", "base_dn": "dc=example,dc=org",
                  "enabled": True, "interval_minutes": 60}
        form = SourceForm(data=values)
        self.assertFalse(form.is_valid())
        self.assertIn("allow_plain", form.errors)
        form = SourceForm(data={**values, "allow_plain": True})
        self.assertTrue(form.is_valid(), form.errors)

    def test_source_disappearance_requires_full_nonempty_preview(self):
        from records.ad_directory import read_plan, apply_plan, fingerprint
        from records.ad_client import Person
        source = DirectorySource.objects.create(id=UUID(SOURCE), name="One", host="ldap.example.org",
                                                bind_dn="reader", base_dn="dc=example,dc=org",
                                                encrypted_password=encrypt_password("isolated"))
        config = source_config(source)
        first = Person(SOURCE + ":" + ENTRY, "One", "IT", ("one@example.org",))
        second = Person(SOURCE + ":22334455-6677-8899-aabb-ccddeeff0011", "Two", "IT", ("two@example.org",))
        apply_plan(config, [first, second], fingerprint(config, read_plan([first, second], source=SOURCE)), "admin")
        with self.assertRaises(DirectoryError):
            read_plan([], source=SOURCE)
        plan = read_plan([first], source=SOURCE)
        self.assertEqual([row["action"] for row in plan].count("deactivate"), 1)
        apply_plan(config, [first], fingerprint(config, plan), "admin")
        self.assertEqual(source.employees.filter(active=False).count(), 1)
