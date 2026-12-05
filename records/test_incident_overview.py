from copy import deepcopy
from types import SimpleNamespace
from django.test import SimpleTestCase
from records.incident_presentation import incident_overview


class IncidentOverviewTests(SimpleTestCase):
    def test_orders_policies_and_deduplicates_without_mutation(self):
        finding = {"category": "threat", "risk": 95, "risk_source": "category",
                   "category_risk": 95, "original_risk": 70}
        other = {"category": "phone", "risk": 30}
        extra = {"category": "legacy", "risk": 40}
        incident = SimpleNamespace(findings=[finding, other, extra], policy_hits=[
            {"name": "Phone", "active": True, "risk": 30, "findings": [other]},
            {"name": "Threat", "active": True, "risk": 95, "findings": [finding]},
            {"name": "Old", "active": False, "risk": 100, "findings": [finding]},
        ])
        original = deepcopy(incident)
        result = incident_overview(incident)
        self.assertEqual([row["name"] for row in result["active"]], ["Threat", "Phone"])
        self.assertEqual(result["active_risk"], 95)
        self.assertEqual(result["highest_hits"][0]["name"], "Threat")
        self.assertEqual(result["finding_count"], 3)
        self.assertEqual(result["category_count"], 3)
        self.assertEqual(result["unmatched"], [extra])
        self.assertEqual(result["historical"][0]["risk"], 100)
        self.assertEqual(result["active"][0]["risk_findings"][0]["original_risk"], 70)
        self.assertEqual(incident, original)

    def test_missing_current_evidence_is_not_a_zero_risk(self):
        result = incident_overview(SimpleNamespace(findings=[], policy_hits=[
            {"name": "Historical", "active": False, "risk": 95}
        ]))
        self.assertIsNone(result["active_risk"])
        self.assertEqual(result["active"], [])
        self.assertEqual(result["highest_hits"], [])
        self.assertEqual(result["historical"][0]["risk"], 95)
