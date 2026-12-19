from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.template.loader import get_template

from records.ad_client import DirectoryConfig, DirectoryError, PAGING_OID, parse_people, read_directory
from records.directory_credentials import decrypt_password, encrypt_password
from records.directory_sources import SourceForm, source_config
from records.models import DirectorySource

SOURCE = "12345678-9abc-4def-8123-456789abcdef"
ENTRY = "11223344-5566-7788-99aa-bbccddeeff00"


class DirectorySourcesTests(SimpleTestCase):
    def test_real_ldap3_mock_ad_and_openldap_schemas(self):
        from ldap3 import Connection, MOCK_SYNC, NONE, Server
        from dataclasses import replace

        for provider in ("ad", "openldap"):
            config = replace(self.config("ldap"), provider=provider)
            conn = Connection(Server("synthetic", get_info=NONE), client_strategy=MOCK_SYNC)
            attrs = {"objectClass": ["inetOrgPerson"], "entryUUID": ENTRY, "cn": "Synthetic",
                     "mail": ["one@example.org", "alias@example.org", "other@example.org"]}
            if provider == "ad":
                attrs.update(objectClass=["user"], objectCategory="person", objectGUID=UUID(ENTRY).bytes_le,
                             displayName="Synthetic", proxyAddresses=["SMTP:one@example.org", "smtp:alias@example.org"])
            conn.strategy.add_entry("cn=Synthetic," + config.base_dn, attrs)
            with patch("ldap3.Connection", return_value=conn):
                people = read_directory(config)
            self.assertEqual(len(people), 1)
            self.assertEqual(len(people[0].addresses), 3)

    def test_tls_system_ca_and_certificate_failure_are_fail_closed(self):
        import ssl
        for protocol in ("ldaps", "starttls"):
            with patch("ldap3.Connection") as connector, patch("ldap3.Server"), patch("ldap3.Tls") as tls:
                conn = connector.return_value
                if protocol == "ldaps":
                    conn.bind.side_effect = ssl.SSLCertVerificationError("synthetic wrong CA/hostname")
                else:
                    conn.start_tls.side_effect = ssl.SSLCertVerificationError("synthetic wrong CA/hostname")
                with self.assertRaises(DirectoryError):
                    read_directory(self.config(protocol))
                self.assertEqual(tls.call_args.kwargs["validate"], ssl.CERT_REQUIRED)
                self.assertIsNone(tls.call_args.kwargs["ca_certs_file"])
                self.assertEqual(tls.call_args.kwargs["sni"], "ldap.example.org")
                if protocol == "starttls":
                    conn.bind.assert_not_called()
                conn.unbind.assert_called_once()

    def test_missing_cryptography_fails_without_plaintext_fallback(self):
        import sys
        with patch.dict(sys.modules, {"cryptography.fernet": None}):
            with self.assertRaises(DirectoryError):
                encrypt_password("synthetic")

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
        with override_settings(SECRET_KEY="new-key", SECRET_KEY_FALLBACKS=["isolated-test-key"]):
            self.assertEqual(decrypt_password(value), secret)
        with override_settings(SECRET_KEY="a-different-key"):
            with self.assertRaises(DirectoryError):
                decrypt_password(value)

    def test_template(self):
        get_template("records/ad_directory.html")


class SourceDatabaseTests(TestCase):
    def test_explicit_legacy_adoption_keeps_namespace_and_manual_profile(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from dataclasses import replace
        from records.ad_client import Person
        from records.ad_directory import apply_plan, fingerprint, read_plan
        from records.directory_sources import adopt_local
        from records.models import DirectoryEmployee, Identity
        from records.test_ad_directory import CONFIG

        identity = Identity.objects.create(name="Existing", phone="Manual phone")
        DirectoryEmployee.objects.create(source_key=SOURCE + ":" + ENTRY, identity=identity)
        with TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("synthetic-public-ca")
            with patch("records.ad_client.load_config", return_value=replace(CONFIG, ca_file=str(ca))), \
                 patch("records.directory_sources.ssl.create_default_context"):
                source = adopt_local("admin")
        self.assertEqual(str(source.pk), SOURCE)
        self.assertEqual(source.employees.get().identity_id, identity.pk)
        config = source_config(source)
        person = Person(SOURCE + ":" + ENTRY, "Renamed", "IT", ("renamed@example.org",), active=False)
        plan = read_plan([person], source=SOURCE)
        apply_plan(config, [person], fingerprint(config, plan), "admin")
        identity.refresh_from_db()
        self.assertEqual(identity.phone, "Manual phone")
        self.assertEqual(identity.name, "Renamed")
        self.assertFalse(identity.active)

    def test_durable_preview_apply_replay_and_profile_change(self):
        from django.core import signing
        from identity.models import User
        from pipeline.models import WorkItem
        from pipeline.services import claim
        from records.ad_client import Person
        from records.ad_directory import page
        from records.directory_jobs import SALT, run, submit
        from records.models import Identity

        actor = User.objects.create_user("directory-admin", role="admin")
        source = DirectorySource.objects.create(name="Synthetic", host="ldap.example.org", bind_dn="reader",
            base_dn="dc=example,dc=org", encrypted_password=encrypt_password("isolated"))
        people = [Person(str(source.pk) + ":" + ENTRY, "One", "IT", ("one@example.org",))]
        request = RequestFactory().post("/?source=" + str(source.pk), {"action": "preview"})
        request.user = actor
        with patch("records.directory_jobs.read_directory") as ldap:
            response = page(request)
        self.assertEqual(response.status_code, 302)
        ldap.assert_not_called()
        operation = WorkItem.objects.get(kind="maintenance.directory_operation")
        with self.assertRaises(DirectoryError):
            submit(source, actor.pk, "test")
        with patch("records.directory_jobs.read_directory", return_value=people):
            run(claim(operation.pk, "test"))
        operation.refresh_from_db()
        self.assertEqual(operation.output["summary"]["employees_added"], 1)
        self.assertNotIn("isolated", str(operation.payload))
        token = signing.dumps({"job": str(operation.pk)}, salt=SALT)
        applied = submit(source, actor.pk, "apply", token)
        with patch("records.directory_jobs.read_directory", return_value=people):
            run(claim(applied.pk, "test"))
        self.assertEqual(Identity.objects.filter(name="One").count(), 1)
        with self.assertRaises(DirectoryError):
            submit(source, actor.pk, "apply", token)
        changed = submit(source, actor.pk, "preview")
        DirectorySource.objects.filter(pk=source.pk).update(revision=2)
        with patch("records.directory_jobs.read_directory") as ldap:
            run(claim(changed.pk, "test"))
        ldap.assert_not_called()
        changed.refresh_from_db()
        self.assertEqual(changed.output["status"], "error")

    def test_5000_openldap_people_repeat_import_alias_conflicts(self):
        from time import perf_counter
        from records.ad_directory import apply_plan, fingerprint, read_plan
        from records.models import Address, Identity

        source = DirectorySource.objects.create(name="Synthetic OpenLDAP", provider="openldap", host="ldap.example.org",
            bind_dn="reader", base_dn="dc=example,dc=org", encrypted_password=encrypt_password("isolated"))
        rows = [{"type": "searchResEntry", "raw_attributes": {
            "entryUUID": [str(UUID(int=i + 1)).encode()], "cn": [f"Synthetic {i}".encode()],
            "mail": [f"person{i}@example.org".encode(), f"alias{i}@example.org".encode(), f"other{i}@example.org".encode()]
        }} for i in range(5000)]
        people = parse_people(rows, str(source.pk), "openldap", web=True)
        manual = Identity.objects.create(name="Manual")
        Address.objects.create(email="alias0@example.org", identity=manual)
        config = source_config(source)
        started = perf_counter()
        plan = read_plan(people, source=config.source)
        result = apply_plan(config, people, fingerprint(config, plan), "admin")
        first = perf_counter() - started
        self.assertEqual(result["employees_added"], 5000)
        self.assertEqual(result["conflicts"], 1)
        started = perf_counter()
        plan = read_plan(people, source=config.source)
        result = apply_plan(config, people, fingerprint(config, plan), "admin")
        self.assertEqual(result["employees_added"], 0)
        self.assertEqual(result["addresses_added"], 0)
        self.assertEqual(Address.objects.get(email="alias0@example.org").identity_id, manual.pk)
        self.assertEqual(source.employees.count(), 5000)
        print(f"OpenLDAP synthetic 5000/15000 aliases: first={first:.3f}s repeat={perf_counter()-started:.3f}s")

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
