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
