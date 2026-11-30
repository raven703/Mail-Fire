from unittest.mock import patch
from types import SimpleNamespace
from django.test import SimpleTestCase
from app.llm_analyzer import DEFAULTS, valid_base_url
from pipeline.llm_control import configured, current_matches, fingerprint, run_probe


class LLMControlTests(SimpleTestCase):
    def test_incomplete_or_disabled_configuration(self):
        self.assertFalse(configured(DEFAULTS))
        options = DEFAULTS | {"enabled": True, "allow_external_content": True,
            "base_url": "https://llm.test/v1", "model": "test", "routing": "selected"}
        self.assertFalse(configured(options))
        self.assertTrue(configured(options | {"categories": ["category"]}))
        self.assertFalse(valid_base_url("http://llm.test/v1"))
        self.assertFalse(valid_base_url("https://user:pass@llm.test/v1"))

    @patch("pipeline.llm_control.deployment_allowed", return_value=True)
    @patch("pipeline.llm_control.configuration")
    def test_revocation_and_endpoint_change(self, config, gate):
        options = DEFAULTS | {"enabled": True, "allow_external_content": True,
            "base_url": "https://llm.test/v1", "model": "test", "routing": "uncertain"}
        config.return_value = options
        self.assertTrue(current_matches(options))
        config.return_value = options | {"allow_external_content": False}
        self.assertFalse(current_matches(options))
        config.return_value = options | {"base_url": "https://other.test/v1"}
        self.assertFalse(current_matches(options))

    @patch("pipeline.llm_control.finish")
    @patch("pipeline.llm_control.analyze_configured", return_value=([], []))
    @patch("pipeline.llm_control.deployment_allowed", return_value=True)
    @patch("pipeline.llm_control.configuration")
    def test_probe_uses_only_synthetic_data_even_when_analysis_disabled(self, config, gate, analyze, finish):
        options = DEFAULTS | {"base_url": "https://llm.test/v1", "model": "test"}
        config.return_value = options
        job = SimpleNamespace(pk="job", token="token", payload={"fingerprint": fingerprint(options)})
        run_probe(job)
        self.assertIn("Synthetic connectivity check", analyze.call_args.args[0])
        self.assertEqual(analyze.call_args.args[1], [])
        finish.assert_called_once_with("job", "token", {"status": "OK", "error": ""})
        analyze.reset_mock()
        config.return_value = options | {"model": "changed"}
        run_probe(job)
        analyze.assert_not_called()
