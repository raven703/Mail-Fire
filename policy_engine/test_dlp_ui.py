from django.test import SimpleTestCase
from types import SimpleNamespace
from policy_engine.templatetags.dlp_ui import dlp_score_bar, dlp_overview


class DlpUiTests(SimpleTestCase):
    def test_score_bar_bounds(self):
        self.assertEqual(dlp_score_bar(.8599, .2913), {"score": 86, "threshold": 29})
        for score in (None, float("nan"), -1, 2, "0.5"):
            self.assertIsNone(dlp_score_bar(score, .7))

    def test_history_is_not_active(self):
        msg = SimpleNamespace(content_id=None)
        incident = SimpleNamespace(pk="i", risk=95, policy_hits=[
            {"name": "Policy", "active": False, "risk": 95, "findings": []}
        ])
        result = dlp_overview(msg, [incident])
        self.assertEqual(result["active_policies"], [])
        self.assertEqual(len(result["historical_policies"]), 1)
        self.assertEqual(result["risk"], 95)

    def test_empty_is_not_negative_evidence(self):
        result = dlp_overview(SimpleNamespace(content_id=None), [])
        self.assertIsNone(result["risk"])
        self.assertEqual(result["incident_count"], 0)
