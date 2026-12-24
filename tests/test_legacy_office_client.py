import unittest
from unittest.mock import patch, MagicMock

from app.legacy_office import convert, failure


class LegacyOfficeClientTests(unittest.TestCase):
    @patch.dict("os.environ", {"MICE_CONVERTER_URL": "http://converter:8091"})
    @patch("app.legacy_office.httpx.Client")
    def test_modern_conversion_preserves_route_and_rejects_non_zip(self, client):
        response = MagicMock()
        client.return_value.__enter__.return_value.stream.return_value.__enter__.return_value = response
        response.iter_bytes.return_value = [b"PKconverted"]
        self.assertEqual(convert(b"original", "example.XLS"), (b"PKconverted", "example.XLS.xlsx"))
        response.iter_bytes.return_value = [b"%PDF-not-modern"]
        with self.assertRaises(ValueError):
            convert(b"original", "example.XLS")
        with self.assertRaises(ValueError):
            convert(b"original", "example.exe")

    def test_failure_is_not_complete(self):
        self.assertEqual(failure()["status"], "PARTIAL")
        self.assertEqual(failure()["details"]["error"], "legacy_office_conversion_failed")

    def test_private_relay_converts_and_rejects_other_operations(self):
        import base64
        import socket
        import threading
        from app.analysis_ipc import receive, send
        from app.legacy_office import serve_helper
        parent, child = socket.socketpair()
        with parent, child, patch("app.legacy_office.convert", return_value=(b"PKconverted", "a.xls.xlsx")) as convert:
            thread = threading.Thread(target=serve_helper, args=(parent,))
            thread.start()
            send(child, {"operation": "legacy_office", "data": base64.b64encode(b"original").decode(), "name": "a.xls"})
            result = receive(child)
            self.assertEqual(base64.b64decode(result["data"]), b"PKconverted")
            send(child, {"operation": "not_allowed"})
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            convert.assert_called_once_with(b"original", "a.xls")

    def test_private_relay_exits_when_owner_shuts_down_channel(self):
        import socket
        import threading
        from app.legacy_office import serve_helper

        parent, child = socket.socketpair()
        with parent, child:
            thread = threading.Thread(target=serve_helper, args=(parent,), daemon=True)
            thread.start()
            parent.shutdown(socket.SHUT_RDWR)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
