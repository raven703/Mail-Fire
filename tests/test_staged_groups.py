"""Short pure-Python checks for category projection, independent of Docker/ML."""
import unittest
from app.rule_groups import staged_groups, validate_staged_groups, fixed_groups, validate_fixed_groups, effective_groups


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


class FixedStageTests(unittest.TestCase):
    def setUp(self):
        self.rules = [{"id": "e", "kind": "regex", "enabled": True},
                      {"id": "m", "kind": "ml", "enabled": True},
                      {"id": "h", "kind": "horizon", "enabled": False}]
    def test_new_rules_default_left_and_can_move_both_ways(self):
        category = {"combination": {"groups": []}}
        groups = fixed_groups(category, self.rules)
        self.assertEqual([g["role"] for g in groups], ["context", "neural"])
        self.assertEqual(groups[0]["rules"], ["e", "m", "h"])
        self.assertEqual(groups[1]["rules"], [])
        groups[0]["rules"].remove("m")
        groups[1]["rules"].append("m")
        saved = validate_fixed_groups(groups, self.rules)
        reopened = fixed_groups({"combination": {"groups": saved}}, self.rules)
        self.assertEqual(reopened, saved)
        reopened[1]["rules"].remove("m")
        reopened[0]["rules"].append("m")
        self.assertEqual(validate_fixed_groups(reopened, self.rules), reopened)

    def test_existing_mixed_group_keeps_scope_membership_and_thresholds(self):
        category = {"id": "old", "match_mode": "priority", "combination": {
            "leader": "m", "supporter": "e", "upper": .91, "lower": 0, "support_threshold": .63}}
        before = effective_groups(category, self.rules)
        saved = validate_fixed_groups(fixed_groups(category, self.rules), self.rules)
        self.assertEqual(saved[0]["rules"], [])
        self.assertEqual(saved[1]["rules"], ["e", "m", "h"])
        self.assertEqual(effective_groups({"combination": {"groups": saved}}, self.rules), before)

    def test_a_disabled_only_stage_does_not_change_runtime_scope(self):
        category = {"combination": {"groups": [
            {"title": "Context", "role": "context", "mode": "any", "context_only": True, "rules": ["h"]},
            {"title": "Document", "role": "neural", "mode": "all",
             "scope": "document", "rules": ["e", "m"]},
        ]}}
        stored = fixed_groups(category, self.rules)
        self.assertEqual(stored[0]["rules"], ["h"])
        self.assertEqual(effective_groups(category, self.rules), [stored[1]])
        self.rules[-1]["enabled"] = True
        self.assertEqual(effective_groups(category, self.rules), stored)

    def test_incompatible_multiple_groups_not_silently_combined(self):
        group = {"title": "A", "role": "context", "mode": "any", "rules": ["e"]}
        other = {"title": "B", "role": "context", "mode": "all", "rules": ["m"]}
        with self.assertRaises(ValueError):
            fixed_groups({"combination": {"groups": [group, other]}}, self.rules)
        with self.assertRaises(ValueError):
            validate_fixed_groups([group, other], self.rules)
