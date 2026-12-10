"""Short pure-Python checks for category projection, independent of Docker/ML."""
import unittest
from app.rule_groups import staged_groups, validate_staged_groups


class StageContractTests(unittest.TestCase):
    def setUp(self):
        self.rules = [{"id": "e", "kind": "regex", "enabled": True},
                      {"id": "m", "kind": "ml", "enabled": True},
                      {"id": "h", "kind": "horizon", "enabled": False}]

    def test_new_category_has_optional_stages(self):
        groups = staged_groups({"id": "new", "combination": {"groups": []}}, self.rules)
        self.assertEqual([g["role"] for g in groups], ["context", "neural"])
        self.assertTrue(groups[0]["context_only"])
        self.assertEqual(groups[0]["rules"], ["e"])
        self.assertEqual(groups[1]["rules"], ["m", "h"])
        self.assertEqual(validate_staged_groups(groups, self.rules), groups)
        self.assertEqual(validate_staged_groups([], []), [])

    def test_mixed_and_preserves_membership_and_document_scope(self):
        groups = staged_groups({"id": "old", "match_mode": "all", "combination": {}}, self.rules)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["role"], "neural")
        self.assertEqual(groups[0]["scope"], "document")
        self.assertEqual(groups[0]["mode"], "all")
        self.assertEqual(groups[0]["rules"], ["e", "m", "h"])
        self.assertEqual(validate_staged_groups(groups, self.rules), groups)

    def test_priority_preserves_old_thresholds(self):
        thresholds = {"leader": "m", "supporter": "e", "upper": .91, "lower": 0, "support_threshold": .63}
        groups = staged_groups({"id": "old", "match_mode": "priority", "combination": thresholds}, self.rules)
        self.assertTrue(groups[0]["legacy_priority"])
        for key, value in thresholds.items():
            self.assertEqual(groups[0][key], value)
        self.assertEqual(validate_staged_groups(groups, self.rules), groups)

    def test_exact_only_migration_preserves_existing_detection(self):
        rules = self.rules[:1]
        groups = staged_groups({"id": "old", "match_mode": "any", "combination": {}}, rules)
        self.assertEqual(groups[0]["role"], "context")
        self.assertFalse(groups[0]["context_only"])
        self.assertEqual(validate_staged_groups(groups, rules), groups)

    def test_reject_neural_rule_in_context_column(self):
        with self.assertRaises(ValueError):
            validate_staged_groups([{"title": "Context", "role": "context", "mode": "any",
                                     "rules": ["e", "m", "h"]}], self.rules)
