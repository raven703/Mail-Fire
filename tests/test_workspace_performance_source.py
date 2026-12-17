"""Isolated source checks, intentionally no Django, DB, Redis or model imports."""
import io
import unittest
from pathlib import Path
from scripts.deployment_bundle import compose
from records.workspace_cursor import seek_plan
from records.workspace_cache import encode_command, read_reply, redis_request


class WorkspaceSourceTests(unittest.TestCase):
    def test_cache_uses_primary_compose_only(self):
        root = Path('/installation')
        args = compose(root, 'mice')
        self.assertEqual(args.count('-f'), 1)
        self.assertEqual(args[-1], root / 'compose.yaml')
        source = (Path(__file__).resolve().parents[1] / 'compose.yaml').read_text()
        self.assertIn('image: redis:7.4.12-alpine3.22', source)
        self.assertNotIn('MICE_WORKSPACE_REDIS_ENABLED', source)

    def test_seek_order(self):
        self.assertEqual(seek_plan("desc", False), ("lt", "gt", "-created_at", "pk"))
        self.assertEqual(seek_plan("desc", True), ("gt", "lt", "created_at", "-pk"))
        self.assertEqual(seek_plan("asc", False), ("gt", "gt", "created_at", "pk"))
        self.assertEqual(seek_plan("asc", True), ("lt", "lt", "-created_at", "-pk"))

    def test_redis_wire(self):
        self.assertEqual(encode_command("GET", "abc"), b"*2\r\n$3\r\nGET\r\n$3\r\nabc\r\n")
        self.assertEqual(read_reply(io.BytesIO(b"$3\r\n123\r\n")), b"123")
        self.assertIsNone(read_reply(io.BytesIO(b"$-1\r\n")))
        self.assertEqual(read_reply(io.BytesIO(b"+OK\r\n")), b"OK")

    def test_bad_reply(self):
        for raw in (b"$70000\r\n", b"$3\r\n12", b"-ERR\r\n", b"$-2\r\n"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                read_reply(io.BytesIO(raw))

    def test_external_address_rejected(self):
        for url in ("redis://localhost:6379/0", "redis://workspace-cache:6379/1",
                    "redis://user:pass@workspace-cache:6379/0"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                redis_request(url, "INFO")
