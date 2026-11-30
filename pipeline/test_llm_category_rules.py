from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase
from app.categories import evaluate_groups
from app.evidence import evidence_count
from app.llm_analyzer import validate_rule, DEFAULTS
from pipeline.llm_control import has_rules, connection_options
from pipeline.llm_detection import collect


class LLMCategoryRules(SimpleTestCase):
    def test_any_all_priority_and_individual_risk(self):
        category = SimpleNamespace(id="cat", name="Category", mode="custom", match_mode="any")
        keyword = SimpleNamespace(id="kw", kind="keywords", title="Keyword", risk=40,
                                  config={"phrases": ["secret"]})
        llm = SimpleNamespace(id="llm-id", kind="llm", title="LLM", risk=83,
                              config={"criterion": "financial information", "min_confidence": .8})
        groups = [{"category": category, "rules": [keyword, llm]}]
        scores = {"llm:llm-id": {"confidence": .9, "reason": "evidence", "model": "test"}}
        def evaluate(text="secret", values=None):
            return evaluate_groups(groups, text, ml_scores=scores if values is None else values,
                                   available_engines={"keywords", "llm"})
        hits = evaluate()
        self.assertEqual({h["rule_id"] for h in hits}, {"kw", "llm-id"})
        self.assertEqual(next(h for h in hits if h["source"] == "custom-llm")["risk"], 83)
        self.assertEqual(evidence_count(hits), 1)
        category.match_mode = "all"
        self.assertEqual(len(evaluate()), 2)
        self.assertEqual(evaluate(values={}), [])
        self.assertEqual(evaluate("public"), [])
        category.match_mode = "priority"
        category.combination = {"leader": "llm-id", "supporter": "kw", "upper": .85,
                                "lower": .4, "support_threshold": .5}
        self.assertEqual(len(evaluate("public")), 1)
        mid = {"llm:llm-id": {"confidence": .6}}
        self.assertEqual(len(evaluate(values=mid)), 2)
        self.assertEqual(evaluate("public", mid), [])

    def test_rule_validation_and_routing(self):
        self.assertEqual(validate_rule({"criterion": " test ", "min_confidence": .9})["criterion"], "test")
        for value in ("", "x" * 2001):
            with self.assertRaises(ValueError):
                validate_rule({"criterion": value})
        self.assertFalse(has_rules({"groups": []}))
        self.assertTrue(has_rules({"groups": [{"category": {"mode": "custom"},
                             "rules": [{"kind": "llm", "id": "r"}]}]}))
        self.assertFalse(has_rules({"groups": [{"category": {"mode": "builtin"},
                             "rules": [{"kind": "llm", "id": "r"}]}]}))
        self.assertEqual(connection_options({"categories": ["old"], "routing": "both",
                                             "min_confidence": .8}), DEFAULTS)

    @patch("pipeline.llm_detection.score_rules")
    @patch("pipeline.llm_detection.authorized", return_value=False)
    def test_no_external_transfer_on_revocation(self, authorize, score):
        rule = {"id": "r", "kind": "llm", "config": {"criterion": "Financial plan"}}
        source = SimpleNamespace(analysis={"configuration_snapshot": {"groups": [
            {"category": {"id": "cat", "mode": "custom", "name": "Name"}, "rules": [rule]}]}})
        predictions, errors = collect(SimpleNamespace(), source, [("body", "", "text")], DEFAULTS)
        self.assertEqual(predictions, {"body": {}})
        self.assertEqual(errors[0]["error"], "configuration_changed_or_disabled")
        score.assert_not_called()
