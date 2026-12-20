"""Run only on a disposable Django test PostgreSQL database, never on live data.

python manage.py test tools.test-lab.test_directory --noinput
"""

from dataclasses import replace
from unittest.mock import patch
from uuid import uuid5, NAMESPACE_DNS

from django.test import TestCase

from records.ad_client import DirectoryConfig, read_directory
from records.ad_directory import apply_plan, fingerprint, read_plan
from records.models import Address, DirectorySource, Identity


class TestLabDirectoryTests(TestCase):
    def test_two_sources_resync_changes_aliases(self):
        from ldap3 import Connection, MOCK_SYNC, NONE, Server

        for provider in ("ad", "openldap"):
            source = DirectorySource.objects.create(name=f"Test Lab {provider}", provider=provider,
                host="directory.lab.invalid", base_dn="dc=lab,dc=invalid", bind_dn="cn=reader",
                encrypted_password="not-used-by-mock")
            config = DirectoryConfig(str(source.pk), source.host, source.base_dn, "", "", "",
                                     provider=provider, protocol="ldap", revision=1)

            def connection_factory(*args, **kwargs):
                conn = Connection(Server("mock.lab.invalid", get_info=NONE), client_strategy=MOCK_SYNC)
                for i in range(50):
                    number = i + (50 if provider == "openldap" else 0)
                    email = f"employee{number:03d}@lab.invalid"
                    alias = f"alias{number:03d}@lab.invalid"
                    key = uuid5(NAMESPACE_DNS, f"lab-employee-{number}")
                    attributes = {"objectClass": ["inetOrgPerson"], "entryUUID": str(key),
                                  "cn": f"Тестов{number:03d} Синтетик Учебнович", "ou": "IT",
                                  "uid": f"employee{number:03d}", "title": "Специалист", "mail": [email, alias]}
                    if provider == "ad":
                        attributes.update(objectClass=["user"], objectCategory="person", objectGUID=key.bytes_le,
                            displayName=attributes["cn"], department="IT", sAMAccountName=attributes["uid"],
                            proxyAddresses=["SMTP:" + email, "smtp:" + alias], userAccountControl=512)
                    conn.strategy.add_entry(f"uid=employee{number:03d}," + config.base_dn, attributes)
                return conn

            with patch("ldap3.Connection", side_effect=connection_factory):
                people = read_directory(config)
                self.assertEqual(len(people), 50)
                plan = read_plan(people, source=config.source)
                result = apply_plan(config, people, fingerprint(config, plan), "test-lab")
                self.assertEqual(result["employees_added"], 50)
                people = read_directory(config)
                plan = read_plan(people, source=config.source)
                result = apply_plan(config, people, fingerprint(config, plan), "test-lab")
                self.assertEqual(result["employees_added"], 0)
                self.assertEqual(result["employees_updated"], 0)
            changed = replace(people[0], department="Финансы", position="Руководитель",
                              addresses=tuple(sorted((*people[0].addresses, f"changed-{provider}@lab.invalid"))))
            # Change the directory response, not the import business logic.
            def updated_connection(*args, **kwargs):
                conn = connection_factory()
                login = changed.login
                dn = f"uid={login}," + config.base_dn
                for name, value in (("department" if provider == "ad" else "ou", "Финансы"),
                                    ("title", "Руководитель"),
                                    ("proxyAddresses" if provider == "ad" else "mail",
                                     [("SMTP:" if a == changed.primary else "smtp:") + a for a in changed.addresses]
                                     if provider == "ad" else list(changed.addresses))):
                    from ldap3 import MODIFY_REPLACE
                    conn.bind()
                    self.assertTrue(conn.modify(dn, {name: [(MODIFY_REPLACE, value if isinstance(value, list) else [value])]}))
                    conn.unbind()
                return conn
            with patch("ldap3.Connection", side_effect=updated_connection):
                people = read_directory(config)
                plan = read_plan(people, source=config.source)
                result = apply_plan(config, people, fingerprint(config, plan), "test-lab")
                self.assertEqual(result["employees_updated"], 1)
            self.assertTrue(Address.objects.filter(email=f"changed-{provider}@lab.invalid", identity__department="Финансы").exists())
        self.assertEqual(Identity.objects.count(), 100)
        self.assertEqual(DirectorySource.objects.count(), 2)
        self.assertEqual(Address.objects.filter(email__startswith="alias").count(), 100)