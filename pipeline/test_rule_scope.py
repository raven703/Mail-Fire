from unittest import TestCase

from app.rule_scope import omission, rule_allowed, with_direction, validate_directions
from pipeline.ocr_cache_stats import record_attempt


class RuleScopeTests(TestCase):
    def setUp(self):
        self.cat = {"mail_directions": ["INBOUND", "UNKNOWN"]}
        self.rule = {"kind": "ml", "config": {"max_attachment_chars": 10}}

    def test_existing_defaults_and_explicit_override(self):
        self.assertTrue(rule_allowed({}, {"config": {}}, "OUTBOUND"))
        self.assertFalse(rule_allowed(self.cat, self.rule, "INTERNAL"))
        self.assertTrue(rule_allowed(self.cat, {**self.rule, "config": {"mail_directions": ["INTERNAL"]}}, "INTERNAL"))
        self.assertTrue(rule_allowed(self.cat, self.rule, "UNKNOWN"))
        self.assertTrue(rule_allowed(self.cat, self.rule, None))
        with self.assertRaises(ValueError):
            validate_directions(["BAD"])

    def test_scope_and_length(self):
        self.assertEqual(omission(self.cat, self.rule, "INTERNAL", "body", "text"), "mail_direction_excluded")
        self.assertEqual(omission(self.cat, self.rule, "INBOUND", "attachment", "x" * 11), "attachment_rule_limit")
        for identifier in ("subject", "body", "attachment"):
            text = "x" * (10 if identifier == "attachment" else 11)
            self.assertEqual(omission(self.cat, self.rule, "INBOUND", identifier, text), "")
        self.assertEqual(omission(self.cat, {**self.rule, "kind": "regex"}, "INBOUND", "attachment", "x" * 11), "")

    def test_direction_native_and_mixed_recipients(self):
        config = {"internal_domains": "corp.test", "builtin_mail_directions": {"FIN": ["OUTBOUND"]}}
        inbound = with_direction(config, "external@outside.test", ["employee@corp.test"])
        self.assertEqual(inbound["mail_direction"], "INBOUND")
        self.assertEqual(inbound["inactive_categories"], ["FIN"])
        mixed = with_direction(config, "employee@corp.test", ["peer@corp.test", "other@outside.test"])
        self.assertEqual(mixed["mail_direction"], "OUTBOUND")
        self.assertEqual(mixed["inactive_categories"], [])
        self.assertEqual(with_direction(config, "unknown", [])["mail_direction"], "UNKNOWN")

    def test_header_bcc_counts_and_smtp_collector_does_not(self):
        from app.mail import parse_mail

        config = {"internal_domains": "corp.test"}
        headers = (
            b"From: employee@corp.test\r\nTo: peer@corp.test\r\n"
            b"Cc: colleague@sub.corp.test\r\nDelivered-To: collector@archive.test\r\n"
        )
        for bcc, expected in ((b"", "INTERNAL"), (b"Bcc: hidden@outside.test\r\n", "OUTBOUND")):
            parsed = parse_mail(headers + bcc + b"\r\ntext")
            self.assertNotIn("collector@archive.test", parsed["recipients"])
            self.assertEqual("hidden@outside.test" in parsed["recipients"], bool(bcc))
            self.assertEqual(with_direction(config, parsed["sender"], parsed["recipients"])["mail_direction"], expected)

        parsed = parse_mail(b"From: partner@outside.test\r\nTo: peer@outside.test\r\n"
                            b"Bcc: employee@corp.test\r\n\r\ntext")
        self.assertEqual(with_direction(config, parsed["sender"], parsed["recipients"])["mail_direction"], "INBOUND")


class OCRCacheCounterTests(TestCase):
    def test_logical_attempts_and_parser_calls(self):
        output = {"existing": True}
        record_attempt(output, eligible=True, hit=True, called=False)
        record_attempt(output, eligible=True, hit=False, called=True)
        record_attempt(output, eligible=False, hit=False, called=True)
        record_attempt(output, eligible=True, hit=False, called=False)
        self.assertEqual(output, {"existing": True, "ocr_cache_requests": 3,
            "ocr_cache_hits": 1, "ocr_cache_misses": 2, "ocr_parser_calls": 2})
