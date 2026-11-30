import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from pipeline.smtp import Collector
from pipeline.smtp_config import validate


class SMTPPolicyTests(SimpleTestCase):
    def test_live_policy_denies_disabled_plaintext_and_oversize(self):
        collector = Collector()
        session = SimpleNamespace(peer=("192.0.2.1", 1), ssl=None)
        envelope = SimpleNamespace(original_content=b"long", rcpt_tos=[], mail_from="a@example.org")
        base = {"enabled": True, "networks": "192.0.2.1", "max_bytes": 2, "starttls": True}
        from pipeline.smtp_config import parse_networks
        with patch.object(collector, "policy") as policy, patch("pipeline.smtp.accept") as accept:
            policy.return_value = (base | {"enabled": False}, parse_networks(base["networks"]))
            self.assertTrue(asyncio.run(collector.handle_DATA(None, session, envelope)).startswith("451"))
            policy.return_value = (base, parse_networks(base["networks"]))
            self.assertTrue(asyncio.run(collector.handle_DATA(None, session, envelope)).startswith("530"))
            session.ssl = {"cipher": "test"}
            self.assertTrue(asyncio.run(collector.handle_DATA(None, session, envelope)).startswith("552"))
            accept.assert_not_called()

    def test_validation(self):
        for networks in ("", "0.0.0.0/0", "::/0", "bad"):
            with self.assertRaises(ValueError):
                validate({"enabled": True, "networks": networks})
