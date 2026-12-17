import unittest
from unittest.mock import patch

from app import native_rules


class NativeRuleTests(unittest.TestCase):
    def test_inn_lengths_and_checksum(self):
        text = "7707083893 500100732259 7707083894"
        self.assertEqual(len(native_rules.matches(text, {"detector": "INN"})), 2)
        hits = native_rules.matches(text, {"detector": "INN", "inn_lengths": [12]})
        self.assertEqual([h["excerpt"] for h in hits], ["500100732259"])

    def test_snils_preserves_suspected_and_supports_confirmed_only(self):
        text = "СНИЛС 112-233-445 95, СНИЛС 112-233-445 94"
        self.assertEqual(len(native_rules.matches(text, {"detector": "RU_SNILS"})), 2)
        hits = native_rules.matches(text, {"detector": "RU_SNILS", "confirmed_only": True})
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0]["checksum_valid"])

    def test_passport_requires_existing_context(self):
        self.assertFalse(native_rules.matches("12 34 567890", {"detector": "RU_PASSPORT"}))
        self.assertEqual(len(native_rules.matches("Паспорт 12 34 567890", {"detector": "RU_PASSPORT"})), 1)

    def test_phone_prefixes(self):
        text = "+7 999 123-45-67; 8 999 123-45-67"
        hits = native_rules.matches(text, {"detector": "PHONE", "phone_prefixes": ["8"]})
        self.assertEqual([h["excerpt"] for h in hits], ["8 999 123-45-67"])

    def test_email_domains_are_label_bounded(self):
        text = "a@example.org b@sub.example.org c@badexample.org d@blocked.example.org"
        hits = native_rules.matches(text, {"detector": "EMAIL", "email_domains": ["example.org"],
                                         "exclude_domains": ["blocked.example.org"]})
        self.assertEqual([h["excerpt"] for h in hits], ["a@example.org", "b@sub.example.org"])

    def test_cache_reuses_raw_results_without_mutating_them(self):
        text = "a@example.org b@other.org"
        cache = {}
        with patch.object(native_rules, "_raw_matches", wraps=native_rules._raw_matches) as raw:
            first = native_rules.matches(text, {"detector": "EMAIL", "email_domains": ["example.org"]}, cache=cache)
            first[0]["excerpt"] = "changed"
            second = native_rules.matches(text, {"detector": "EMAIL"}, cache=cache)
            self.assertEqual(raw.call_count, 1)
        self.assertEqual([h["excerpt"] for h in second], ["a@example.org", "b@other.org"])

    def test_invalid_settings_rejected(self):
        for config in ({"detector": "unknown"}, {"detector": "INN", "inn_lengths": [11]},
                       {"detector": "RU_SNILS", "confirmed_only": 1},
                       {"detector": "EMAIL", "email_domains": ["*.org"]},
                       {"detector": "RU_PASSPORT", "require_context": False}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                native_rules.validate(config)
