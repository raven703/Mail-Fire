from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase
from django.urls import reverse

from policy_engine.templatetags.dlp_ui import dlp_overview, dlp_score_bar


class DlpUiTests(SimpleTestCase):
    def test_score_bar_bounds(self):
        self.assertEqual(dlp_score_bar(.8599, .2913), {"score": 86, "threshold": 29})
        for score in (None, float("nan"), -1, 2, "0.5"):
            self.assertIsNone(dlp_score_bar(score, .7))

    def test_current_decisions_use_saved_basis_and_separate_historical_risk(self):
        message = SimpleNamespace(content_id=None)
        active = {"policy_id": "p", "name": "Policy", "active": True, "risk": 45, "findings": []}
        old = {"policy_id": "old", "name": "Old", "active": False, "risk": 95}
        incident = SimpleNamespace(pk="i", risk=95, policy_hits=[active, old])
        evaluation = SimpleNamespace(
            hits=[active],
            policy_snapshot=[{"id": "off", "enabled": False}],
            decisions=[
                {"policy_id": "p", "name": "Policy", "matched": True, "reason": "Текущее основание",
                 "risk_filter_enabled": True, "min_risk": 40},
                {"policy_id": "off", "name": "Off", "matched": False},
                {"policy_id": "negative", "name": "Negative", "matched": False},
            ],
        )
        result = dlp_overview(message, [incident], {"evaluation": evaluation}, {})
        self.assertEqual(len(result["active_policies"]), 1)
        self.assertEqual(result["active_policies"][0]["reason"], "Текущее основание")
        self.assertEqual(result["active_policies"][0]["incident_id"], "i")
        self.assertEqual([row["status"] for row in result["decisions"]], ["disabled", "not_matched"])
        self.assertEqual(len(result["historical_policies"]), 1)
        self.assertEqual((result["current_risk"], result["risk"]), (45, 95))

    def test_previous_results_are_not_current(self):
        message = SimpleNamespace(content_id=None)
        incident = SimpleNamespace(pk="i", risk=95, policy_hits=[{"active": True, "risk": 95}])
        result = dlp_overview(message, [incident], {"evaluation": object()}, {"previous_evidence": True})
        self.assertEqual(result["active_policies"], [])
        self.assertEqual(len(result["historical_policies"]), 1)
        self.assertIsNone(result["current_risk"])

    def test_empty_is_not_negative_evidence(self):
        result = dlp_overview(SimpleNamespace(content_id=None), [], {"pending": True}, {})
        self.assertIsNone(result["risk"])
        self.assertFalse(result["current_decisions"])
        self.assertEqual(result["incident_count"], 0)

    def test_partial_and_negative_evidence_are_visible_only_with_original_access(self):
        analysis = {
            "engine_errors": [{"engine": "semantic", "error": "timeout"}],
            "skipped_checks": ["llm"],
            "ml_predictions": [
                {"category": "pricing", "confidence": .2, "threshold": .7,
                 "matched": False, "fragments": [{"score": .2, "excerpt": "sensitive-fragment"}]},
                {"category": "pricing", "confidence": None},
            ],
        }
        message = SimpleNamespace(content_id="content", content=SimpleNamespace(analysis=analysis))
        incident = SimpleNamespace(pk="i", risk=90, status="NEW", display_number="№ 1",
                                   policy=None, policy_hits=[{"name": "Old", "active": False, "risk": 90}])
        user = Mock()
        user.has_perm.return_value = True
        context = {"message": message, "incidents": [incident], "request": SimpleNamespace(user=user),
                   "processing": {"state": "PARTIAL", "label": "Неполный анализ"},
                   "perms": {"identity": {"view_originals": True}}}
        with patch("policy_engine.templatetags.evidence_history.Evaluation.objects.filter") as evaluations:
            evaluations.return_value.select_related.return_value.order_by.return_value.first.return_value = None
            html = render_to_string("records/_dlp_results.html", context)
        for text in ("Неполный анализ", "Не сработало", "Оценка недоступна", "Ошибка проверки",
                     "Пропущено", "sensitive-fragment", "Историческое совпадение"):
            self.assertIn(text, html)
        context["perms"]["identity"]["view_originals"] = False
        user.has_perm.return_value = False
        html = render_to_string("records/_dlp_results.html", context)
        self.assertNotIn("sensitive-fragment", html)
        self.assertNotIn("Историческое совпадение", html)
        self.assertIn(reverse("incident-detail", args=["i"]), html)


class AnalystPolicyGroupingTests(SimpleTestCase):
    def test_identical_policy_sets_share_heading_without_duplicate_categories(self):
        from policy_engine.templatetags.dlp_ui import analyst_policy_groups
        a = {"policy_id": "p1", "name": "Policy one"}
        b = {"policy_id": "p2", "name": "Policy two"}
        categories = [{"category": key} for key in ("first", "second", "shared", "other")]
        groups = analyst_policy_groups(categories, {"first": [a], "second": [a], "shared": [a, b]})
        self.assertEqual([[c["category"] for c in g["categories"]] for g in groups],
                         [["first", "second"], ["shared"], ["other"]])
        self.assertEqual(groups[1]["policies"], [a, b])
        self.assertEqual(groups[2]["policies"], [])

    def test_all_evidence_is_rendered_once_with_shared_policy_headings(self):
        from copy import deepcopy
        findings = [
            {"category": "first", "rule_id": "r1", "source": "custom-regex", "risk": 60,
             "excerpt": "evidence-alpha", "document_id": "message", "start": 0, "end": 14},
            {"category": "first", "rule_id": "r1", "source": "custom-regex", "risk": 60,
             "excerpt": "evidence-beta", "document_id": "attachment", "start": 20, "end": 33},
            {"category": "first", "rule_id": "r2", "source": "custom-ml", "risk": 70,
             "excerpt": "evidence-gamma", "confidence": .8, "threshold": .7},
            {"category": "second", "rule_id": "r3", "source": "custom-keywords", "risk": 40,
             "excerpt": "evidence-delta"},
            {"category": "unconfirmed", "source": "builtin", "risk": 20,
             "excerpt": "evidence-epsilon"},
        ]
        original = deepcopy(findings)
        policy = {"policy_id": "p1", "name": "Saved policy"}
        context = {"findings": findings, "dlp": True, "compact_detectors": True,
                   "show_message_policy": True,
                   "category_policies": {"first": [policy], "second": [policy]},
                   "detector_analysis": {"findings": findings}}
        for technical in (False, True):
            with self.subTest(technical=technical):
                html = render_to_string("records/_evidence.html", {**context, "technical_evidence": technical})
                self.assertEqual(html.count('class="evidence-match"'), len(findings))
                for finding in findings:
                    self.assertEqual(html.count(finding["excerpt"]), 1)
                if not technical:
                    self.assertEqual(html.count("Saved policy"), 1)
                    self.assertIn("Связь с действующей политикой не подтверждена", html)
                    self.assertLess(html.index("Saved policy"), html.index("Категория"))
                    self.assertLess(html.index("Правила"), html.index("Доказательства"))
        self.assertEqual(findings, original)

    def test_historical_and_active_incident_evidence_preserved(self):
        finding = {"category": "old", "rule_id": "deleted", "source": "custom-regex",
                   "historical_rule": {"title": "Saved deleted rule"},
                   "historical_category": "Saved category", "risk": 55, "excerpt": "retained-evidence"}
        for active in (True, False):
            hit = {"policy_id": "old-policy", "name": "Saved policy", "risk": 55,
                   "active": active, "findings": [finding]}
            for compact in (True, False):
                with self.subTest(active=active, compact=compact):
                    html = render_to_string("records/_incident_policy_evidence.html", {
                        "hit": hit, "compact_detectors": compact,
                        "perms": {"identity": {"view_originals": True}}})
                    self.assertEqual(html.count("retained-evidence"), 1)
                    self.assertIn("Saved deleted rule", html)
                    self.assertIn("Saved category", html)
                    self.assertIn("55", html)
            html = render_to_string("records/_incident_policy_evidence.html", {
                "hit": hit, "compact_detectors": True, "perms": {"identity": {"view_originals": False}}})
            self.assertNotIn("retained-evidence", html)
