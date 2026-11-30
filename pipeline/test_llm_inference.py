import json
from unittest.mock import patch
from django.test import SimpleTestCase
from app.llm_analyzer import DEFAULTS, score_rules
from app.text_normalizer import DEFAULTS as NORMALIZER_DEFAULTS


class LLMInferenceTests(SimpleTestCase):
    def test_explicit_rule_scores_include_negative_and_missing_is_unknown(self):
        options = DEFAULTS | {"enabled": True, "base_url": "https://provider.test/v1",
                              "model": "local", "allow_external_content": True}
        rules = [{"id": k, "category": "Name", "criterion": "criterion"} for k in ("a", "b", "c")]
        with patch("app.llm_analyzer.httpx.Client") as client:
            response = client.return_value.__enter__.return_value.post.return_value
            response.json.return_value = {"choices": [{"message": {"content": json.dumps({"scores": [
                {"rule_id": "a", "confidence": .9}, {"rule_id": "b", "confidence": .1},
            ]})}}]}
            scores, errors = score_rules("email", rules, options, NORMALIZER_DEFAULTS)
            self.assertEqual(set(scores), {"a", "b"})
            self.assertEqual(scores["b"]["confidence"], .1)
            self.assertEqual(errors, ["llm_incomplete_rule_scores"])
            client.assert_called_once_with(timeout=30, follow_redirects=False, trust_env=False)

    def test_transfer_requires_explicit_authorization(self):
        with patch("app.llm_analyzer.httpx.Client") as client:
            scores, errors = score_rules("email", [{"id": "a"}], DEFAULTS, NORMALIZER_DEFAULTS)
            self.assertEqual(scores, {})
            self.assertEqual(errors, ["llm_external_transfer_not_authorized"])
            client.assert_not_called()
