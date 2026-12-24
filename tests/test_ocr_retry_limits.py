import os
import unittest
from unittest.mock import patch

from app.ocr_limits import retry_page_limits


class RetryLimitsTests(unittest.TestCase):
    @patch.dict(os.environ, {"MICE_OCR_RAPIDOCR_WALL_SECONDS": "120"})
    def test_timeout_retry_only_background_and_lower_raster_on_third_attempt(self):
        first = {"attempts": 1, "error": "sandbox_timeout"}
        second = {"attempts": 2, "error": "sandbox_timeout"}
        self.assertEqual(retry_page_limits("rapidocr", 30, 4_000_000, first, False), (30, 4_000_000))
        self.assertEqual(retry_page_limits("rapidocr", 30, 4_000_000, first, True), (60, 4_000_000))
        self.assertEqual(retry_page_limits("rapidocr", 30, 4_000_000, second, True), (60, 2_000_000))
        self.assertEqual(retry_page_limits("rapidocr", 30, 4_000_000, {"error": "busy"}, True), (30, 4_000_000))

    @patch.dict(os.environ, {"MICE_OCR_RAPIDOCR_WALL_SECONDS": "40"})
    def test_caps_and_memory_retry(self):
        previous = {"attempts": 1, "error": "sandbox_memory_limit"}
        self.assertEqual(retry_page_limits("rapidocr", 30, 4_000_000, previous, True), (40, 2_000_000))
        self.assertEqual(retry_page_limits("rapidocr", 30, 1_000_000, previous, True), (40, 1_000_000))
