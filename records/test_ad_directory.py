import ssl
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.template.loader import get_template

from records.ad_client import DirectoryConfig, DirectoryError, PAGING_OID, Person, parse_people, read_directory
from records.ad_directory import apply_plan, build_plan, fingerprint, page, read_plan, summarize

SOURCE = "12345678-9abc-4def-8123-456789abcdef"
GUID = UUID("11223344-5566-7788-99aa-bbccddeeff00")
CONFIG = DirectoryConfig(SOURCE, "ldap.example.org", "OU=Staff,DC=example,DC=org",
                         "CN=ReadOnly", "local-test-value", "/tmp/unused-ca.pem")
PERSON = Person(SOURCE + ":" + str(GUID), "Сотрудник", "ИТ", ("alias@example.org", "person@example.org"))


def ldap_row(**other):
    values = {"objectGUID": [GUID.bytes_le], "displayName": ["Сотрудник".encode()],
              "department": ["ИТ".encode()], "mail": [b"person@EXAMPLE.ORG"],
              "proxyAddresses": [b"smtp:alias@example.org", b"SMTP:person@example.org", b"SIP:ignored@example.org"]}
    return {"type": "searchResEntry", "raw_attributes": {**values, **other}}


class DirectoryTests(SimpleTestCase):
    def test_map_guid_and_smtp_aliases_not_sip(self):
        self.assertEqual(parse_people([ldap_row()], SOURCE), [PERSON])
        self.assertNotIn(CONFIG.password, repr(CONFIG))

    def test_shared_duplicate_and_partial_directory_objects(self):
        self.assertEqual(parse_people([ldap_row(msExchRecipientTypeDetails=[b"4"])], SOURCE), [])
        with self.assertRaises(DirectoryError):
            parse_people([ldap_row(), ldap_row()], SOURCE)
        with self.assertRaises(DirectoryError):
            parse_people([ldap_row(**{"proxyAddresses;range=0-999": [b"smtp:alias@example.org"]})], SOURCE)

    def test_ldaps_read_only_and_result_must_finish(self):
        with patch("ldap3.Connection") as connector, patch("ldap3.Server") as server, patch("ldap3.Tls") as tls:
            conn = connector.return_value
            conn.bind.return_value = True
            conn.result = {"result": 0, "controls": {PAGING_OID: {"value": {"cookie": b""}}}}
            conn.response = [ldap_row()]
            self.assertEqual(read_directory(CONFIG), [PERSON])
            self.assertTrue(server.call_args.kwargs["use_ssl"])
            self.assertEqual(server.call_args.kwargs["port"], 636)
            self.assertEqual(tls.call_args.kwargs["ca_certs_file"], CONFIG.ca_file)
            self.assertEqual(tls.call_args.kwargs["sni"], CONFIG.host)
            self.assertEqual(tls.call_args.kwargs["validate"], ssl.CERT_REQUIRED)
            self.assertTrue(connector.call_args.kwargs["read_only"])
            self.assertFalse(connector.call_args.kwargs["auto_referrals"])
            conn.unbind.assert_called_once()
            conn.result["controls"] = {}
            with self.assertRaises(DirectoryError):
                read_directory(CONFIG)

    def test_preserves_manual_ownership_and_reports_colliding_alias(self):
        other = Person(SOURCE + ":other", "Other", "", ("alias@example.org",))
        manual = {"id": "address-id", "identity_id": "manual", "kind": "internal"}
        plan = build_plan([PERSON, other], {}, {"person@example.org": [manual]})
        for row in plan:
            self.assertEqual(row["action"], "conflict")
            self.assertEqual({addr["action"] for addr in row["addresses"]}, {"conflict"})

    def test_existing_guid_rename_does_not_replace_identity(self):
        existing = {PERSON.key: {"id": "stable-id", "name": "Old", "department": "ИТ"}}
        plan = build_plan([PERSON], existing, {"person@example.org": [
            {"id": "existing-address", "identity_id": "stable-id", "kind": "internal"},
        ]})
        self.assertEqual(summarize(plan), {
            "employees_added": 0, "employees_updated": 1, "addresses_added": 1, "conflicts": 0,
        })
        self.assertNotEqual(fingerprint(CONFIG, plan), fingerprint(CONFIG, build_plan([PERSON], {}, {})))

    def test_apply_refuses_to_write_changed_plan(self):
        with patch("records.ad_directory.connection"), patch(
            "records.ad_directory.read_plan", return_value=build_plan([PERSON], {}, {})
        ), patch("records.ad_directory.Identity.objects.create") as write:
            with self.assertRaises(DirectoryError):
                apply_plan.__wrapped__(CONFIG, [PERSON], "different", "admin")
            write.assert_not_called()

    def test_permissions_are_checked_before_any_bind(self):
        request = RequestFactory().post("/settings/active-directory/", {"action": "preview"})
        request.user = SimpleNamespace(is_authenticated=True, has_perm=lambda _: False)
        with patch("records.ad_directory.read_directory") as client:
            self.assertEqual(page(request).status_code, 403)
            client.assert_not_called()

    def test_templates_compile(self):
        for name in ("ad_directory", "settings_base", "_directory_contact", "_recipients",
                     "_incident_mail_context", "_message_tabs"):
            get_template("records/" + name + ".html")


class DirectoryDatabaseTests(TestCase):
    def test_preview_matches_import_and_preserves_manual_conflicts(self):
        from records.models import Address, DirectoryEmployee, Identity

        owner = Identity.objects.create(name="Manual", department="Original")
        manual = Address.objects.create(email="person@example.org", identity=owner, kind="internal")
        other = Person(SOURCE + ":other", "Other", "", ("shared@example.org",))
        person = Person(PERSON.key, PERSON.name, PERSON.department,
                        (*PERSON.addresses, "shared@example.org"))
        people = [person, other]
        plan = read_plan(people)
        self.assertEqual(summarize(plan), {
            "employees_added": 1, "employees_updated": 0, "addresses_added": 1, "conflicts": 3})
        apply_plan(CONFIG, people, fingerprint(CONFIG, plan), "admin")
        binding = DirectoryEmployee.objects.get(pk=PERSON.key)
        self.assertEqual(Address.objects.get(email="alias@example.org").identity_id, binding.identity_id)
        manual.refresh_from_db()
        owner.refresh_from_db()
        self.assertEqual(manual.identity_id, owner.pk)
        self.assertEqual((owner.name, owner.department), ("Manual", "Original"))
        self.assertFalse(Address.objects.filter(email="shared@example.org").exists())
        self.assertFalse(DirectoryEmployee.objects.filter(pk=other.key).exists())
        self.assertEqual(summarize(read_plan(people))["addresses_added"], 0)
        with self.assertRaises(DirectoryError):
            apply_plan(CONFIG, people, fingerprint(CONFIG, plan), "admin")

    def test_failed_ldaps_apply_leaves_database_unchanged(self):
        from django.core import signing
        from records.ad_directory import SIGNING_SALT, STATUS_KEY
        from records.models import Address, Audit, DirectoryEmployee, Identity, Setting

        Setting.objects.create(pk=STATUS_KEY, value={"time": "previous success"})
        models = (Address, Audit, DirectoryEmployee, Identity, Setting)
        before = [list(model.objects.order_by("pk").values()) for model in models]
        token = signing.dumps({"actor": "admin", "digest": fingerprint(CONFIG, read_plan([PERSON]))},
                              salt=SIGNING_SALT)
        request = RequestFactory().post("/settings/active-directory/", {
            "action": "apply", "preview_token": token})
        request.user = SimpleNamespace(is_authenticated=True, pk="admin", has_perm=lambda _: True)
        with patch("records.ad_directory.load_config", return_value=CONFIG), patch(
            "records.ad_directory.read_directory", side_effect=DirectoryError("LDAPS unavailable")
        ):
            self.assertEqual(page(request).status_code, 400)
        self.assertEqual(before, [list(model.objects.order_by("pk").values()) for model in models])
