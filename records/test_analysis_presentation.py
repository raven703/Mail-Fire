from copy import deepcopy
from types import SimpleNamespace

from django.template.loader import get_template, render_to_string
from django.test import SimpleTestCase

from records.analysis_presentation import detector_summary


class AnalysisPresentationTests(SimpleTestCase):
    def setUp(self):
        self.analysis = {
            "configuration_snapshot": {"groups": [{
                "category": {"id": "c", "name": "Историческая категория"},
                "rules": [{"id": "r", "kind": "regex", "title": "Старое правило"},
                          {"id": "missing", "kind": "ml", "title": "Без результата"}],
            }]},
            "grouped_detection": {"trace": [{
                "category": "c", "document_id": "body", "document": "Тело письма",
                "coverage": "targeted", "windows": [
                    {"rules": [{"id": "r", "title": "Старое правило", "kind": "regex", "match_count": 0}]},
                    {"rules": [{"id": "r", "title": "Старое правило", "kind": "regex", "match_count": 2}]},
                    {"rules": [{"id": "r", "title": "Старое правило", "kind": "regex", "score": None}]},
                ],
            }]},
            "engine_errors": [{"engine": "horizon", "error": "secret-error"}],
            "skipped_checks": ["llm"],
        }

    def test_aggregates_windows_without_losing_mixed_statuses_or_mutating(self):
        original = deepcopy(self.analysis)
        rows = detector_summary(self.analysis)
        rule = rows[0]
        self.assertEqual(rule["category"], "Историческая категория")
        self.assertEqual(rule["statuses"], {"Не сработал": 1, "Сработал": 1,
                                           "Результат не сохранён / недоступен": 1})
        self.assertTrue(rule["coverage"])
        self.assertEqual(len([r for r in rows if r["title"] == "Старое правило"]), 1)
        self.assertIn("Результат не сохранён / участие не подтверждено", rows[1]["statuses"])
        self.assertEqual(self.analysis, original)

    def test_predictions_do_not_duplicate_trace(self):
        self.analysis["ml_predictions"] = [{"category": "c", "rule_id": "r", "document_id": "body",
                                            "engine": "rubert", "matched": False}]
        self.assertEqual(len(detector_summary(self.analysis)), 4)

    def test_errors_skips_and_unavailable_are_not_negatives(self):
        rows = detector_summary(self.analysis)
        self.assertEqual(list(rows[-2]["statuses"]), ["Ошибка"])
        self.assertEqual(list(rows[-1]["statuses"]), ["Пропущен"])
        self.assertEqual(detector_summary({}), [])

    def test_summary_renders_once_and_escapes_titles(self):
        self.analysis["grouped_detection"]["trace"][0]["windows"][0]["rules"][0]["title"] = "<script>alert(1)</script>"
        html = render_to_string("records/_analysis_detector_summary.html", {"analysis": self.analysis})
        self.assertEqual(html.count("analyst-detector-row"), 4)
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_incident_never_falls_back_to_current_message_analysis(self):
        html = render_to_string("records/_incident_detector_summary.html", {
            "incident": SimpleNamespace(message=SimpleNamespace(content=SimpleNamespace(analysis=self.analysis))),
        })
        self.assertIn("Связь с историческим запуском анализа не сохранена", html)
        self.assertNotIn("Старое правило", html)

    def test_dialog_requires_original_access(self):
        html = render_to_string("records/_analysis_dialog.html", {
            "perms": {"identity": {"view_originals": False}}, "incident_mode": True,
            "incident_analysis": self.analysis,
        })
        self.assertNotIn("secret-error", html)
        self.assertNotIn("<dialog", html)

    def test_incident_dialog_uses_saved_revision_not_current_message(self):
        html = render_to_string("records/_analysis_dialog.html", {
            "perms": {"identity": {"view_originals": True}}, "incident_mode": True,
            "incident_analysis": self.analysis, "dialog_id": "saved-dialog",
            "message": SimpleNamespace(content=SimpleNamespace(analysis={
                "engine_errors": [{"engine": "new-analysis", "error": "wrong-run"}]})),
            "risk_history": [{"analysis_id": "revision-123", "analysis": {}, "risk": 80,
                              "decisions": [{"name": "Saved policy", "matched": True,
                                             "reason": "Saved reason", "risk_filter_enabled": True,
                                             "min_risk": 40}]}],
        })
        self.assertIn("secret-error", html)
        self.assertIn("revision-123", html)
        self.assertIn("Saved reason", html)
        self.assertNotIn("wrong-run", html)

    def test_card_templates_compile(self):
        for name in ("message", "incident", "_analysis_dialog", "_analysis_detector_summary",
                     "_incident_detector_summary", "_dlp_results", "_evidence"):
            get_template(f"records/{name}.html")
        get_template("policy_engine/_diagnostic_cards.html")

    def test_category_card_hides_quiet_local_rules_and_other_categories(self):
        from records.analysis_presentation import category_detector_summary
        self.analysis["grouped_detection"]["trace"][0]["windows"].append({"rules": [
            {"id": "quiet", "title": "Quiet keyword", "kind": "regex", "match_count": 0},
            {"id": "c2", "title": "2HEAD", "kind": "ml", "score": 0.0008, "threshold": 0.7},
        ]})
        self.analysis["grouped_detection"]["trace"].append({"category": "unrelated", "windows": [
            {"rules": [{"id": "other", "title": "Unrelated hit", "match_count": 1}]}
        ]})
        summary = category_detector_summary(self.analysis, "c")
        self.assertEqual(summary["quiet_count"], 1)
        self.assertEqual(summary["other_count"], 1)
        self.assertEqual([r["title"] for r in summary["visible"]], ["Старое правило", "2HEAD"])
        self.assertEqual(summary["visible"][1]["max_score"], 0.0008)
        self.assertEqual(summary["visible"][1]["threshold"], 0.7)
        html = render_to_string("records/_category_detector_rows.html", {"analysis": self.analysis, "category_id": "c"})
        self.assertIn("2HEAD", html)
        self.assertNotIn("Quiet keyword", html)
        self.assertNotIn("Unrelated hit", html)
        self.assertIn("Другие правила без совпадений: 1", html)
