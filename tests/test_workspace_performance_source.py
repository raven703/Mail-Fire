"""Isolated source checks, intentionally no Django, DB, Redis or model imports."""
import io
import unittest
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
from scripts.deployment_bundle import workspace_overlay
from records.workspace_cursor import seek_plan
from records.workspace_cache import encode_command, read_reply, redis_request


class WorkspaceSourceTests(unittest.TestCase):
    def test_optional_overlay_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            root = Path(temp)
            self.assertEqual(workspace_overlay(root), [])
            (root / '.env').write_text('MICE_WORKSPACE_REDIS_ENABLED="false"\n')
            self.assertEqual(workspace_overlay(root), [])
            (root / '.env').write_text('MICE_WORKSPACE_REDIS_ENABLED="true" # optional\n')
            with self.assertRaises(ValueError):
                workspace_overlay(root)
            overlay = root / 'compose.workspace-cache.yaml'
            overlay.write_text('services: {}\n')
            self.assertEqual(workspace_overlay(root), ['-f', overlay])
            (root / 'compose.yaml').write_text('{"services":{"workspace-cache":{}}}')
            self.assertEqual(workspace_overlay(root), [])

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
