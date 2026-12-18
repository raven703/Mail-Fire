from copy import deepcopy
from types import SimpleNamespace

from django.template.loader import get_template, render_to_string
from django.test import SimpleTestCase

from records.analysis_presentation import detector_summary


class AnalysisPresentationTests(SimpleTestCase):
    def test_saved_ml_result_colors_and_scores(self):
        analysis = {"ml_predictions": [
            {"category": "test", "confidence": .8, "threshold": .7, "matched": True},
            {"category": "test", "confidence": .2, "threshold": .7, "matched": False},
            {"category": "test", "confidence": None, "matched": None},
        ]}
        html = render_to_string("records/_dlp_additional_checks.html", {"analysis": analysis})
        self.assertIn('badge HIGH">Сработало', html)
        self.assertIn('badge dlp-positive">Не сработало', html)
        self.assertIn('badge WARNING">Оценка недоступна', html)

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
                                           "Оценка не получена": 1})
        self.assertTrue(rule["coverage"])
        self.assertEqual(len([r for r in rows if r["title"] == "Старое правило"]), 1)
        self.assertIn("Нет данных", rows[1]["statuses"])
        self.assertEqual(self.analysis, original)

    def test_context_and_independent_matches_and_benign_omissions(self):
        for independent, expected in ((True, "Сработал"), (False, "Контекст")):
            analysis = {"grouped_detection": {"trace": [{
                "category": "c", "document_id": "body", "role": "context", "mode": "any",
                "windows": [{"state": "diagnostic", "rules": [
                    {"id": "r", "kind": "regex", "match_count": 1,
                     "independent_detection": independent},
                ]}, {"state": "not_applicable", "rules": [
                    {"id": "r", "kind": "regex", "check_status": "skipped", "reason_code": "no_text"},
                ]}, {"state": "not_applicable", "rules": [
                    {"id": "r", "kind": "regex", "check_status": "skipped", "reason_code": "ml_excluded_text"},
                ]}]}]}}
            row = detector_summary(analysis)[0]
            self.assertEqual(row["statuses"], {expected: 1, "Нет текста": 1, "Исключён": 1})
            self.assertFalse(row["partial_result"])

    def test_analysis_help_has_unique_target(self):
        html = render_to_string("records/_analysis_dialog.html", {
            "dialog_id": "analysis-test", "perms": {"identity": {"view_originals": True}},
        })
        self.assertIn('data-page-help="analysis-test-help"', html)
        self.assertIn('id="analysis-test-help"', html)

    def test_priority_omission_is_not_presented_as_review_or_negative_match(self):
        analysis = {'grouped_detection': {'trace': [{
            'category': 'c', 'document_id': 'body', 'role': 'neural', 'mode': 'priority',
            'coverage': 'full', 'windows': [{'state': 'not_applicable', 'rules': [
                {'id': 'e', 'kind': 'keywords', 'score': 1., 'threshold': .5, 'match_count': 1},
                {'id': 'm', 'kind': 'ml', 'check_status': 'skipped',
                 'reason_code': 'ml_excluded_text', 'optional_omission': True},
            ]}]}]}}
        rows = detector_summary(analysis)
        self.assertEqual([row['result'] for row in rows], ['Контекст', 'Исключён'])
        self.assertFalse(any(row['partial_result'] for row in rows))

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

    def test_message_tabs_do_not_leak_engine_errors_without_original_access(self):
        html = render_to_string("records/_message_tabs.html", {
            "message": SimpleNamespace(pk="m", content=SimpleNamespace(analysis=self.analysis)),
            "perms": {"identity": {"view_originals": False}},
        })
        self.assertNotIn("secret-error", html)
        self.assertNotIn("horizon", html)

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
            {"id": "quiet", "title": "Quiet keyword", "kind": "regex", "match_count": 0, "score": 0, "threshold": 1},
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

    def test_incident_summary_requires_matching_saved_provenance(self):
        from policy_engine.templatetags.dlp_ui import category_detector_rows
        finding = {"category": "c", "rule_id": "r", "document_id": "body", "start": 1,
                   "end": 5, "source": "custom-regex", "configuration_sha256": "saved-config",
                   "confidence": .9, "threshold": .7, "model_sha256": "saved-model", "excerpt": "saved"}
        self.analysis["findings"] = [finding]
        groups = [{"matches": [deepcopy(finding)]}]
        self.assertTrue(category_detector_rows(self.analysis, "c", groups, True)["total"])
        groups[0]["matches"][0]["rule_version"] = ""
        self.assertTrue(category_detector_rows(self.analysis, "c", groups, True)["total"])
        for field, value in (("threshold", .8), ("model_sha256", "new-model"),
                             ("excerpt", "other text"), ("configuration_sha256", None)):
            with self.subTest(field=field):
                changed = [{"matches": [{**finding, field: value}]}]
                self.assertTrue(category_detector_rows(self.analysis, "c", changed, True)["evidence_only"])
        self.analysis["findings"] = [{k: v for k, v in finding.items() if k != "configuration_sha256"}]
        self.assertTrue(category_detector_rows(self.analysis, "c", [{"matches": self.analysis["findings"]}], True)["evidence_only"])

    def test_old_and_new_models_show_saved_scores_and_thresholds_together(self):
        self.analysis["grouped_detection"]["trace"][0]["coverage"] = "full"
        self.analysis["grouped_detection"]["trace"][0]["windows"] = [{"rules": [
            {"id": "old", "title": "Старая RuBERT", "kind": "ml", "score": .91, "threshold": .8},
            {"id": "new", "title": "2HEAD", "kind": "ml", "score": .0008, "threshold": .7},
        ]}]
        html = render_to_string("records/_category_detector_rows.html", {"analysis": self.analysis, "category_id": "c"})
        for text in ("Старая RuBERT", "2HEAD", "0,910000 / 0,800000", "0,000800 / 0,700000", "Не сработал", "Сработал"):
            self.assertIn(text, html)

    def test_different_thresholds_are_not_presented_as_one_threshold(self):
        self.analysis["grouped_detection"]["trace"][0]["windows"] = [
            {"rules": [{"id": "ml", "title": "ML", "kind": "ml", "score": .8, "threshold": .7}]},
            {"rules": [{"id": "ml", "title": "ML", "kind": "ml", "score": .9, "threshold": .95}]},
        ]
        html = render_to_string("records/_category_detector_rows.html", {"analysis": self.analysis, "category_id": "c"})
        self.assertIn("см. подробности", html)
        self.assertNotIn("Не сработал", html)
        self.assertIn("Сработал", html)

    def test_modal_groups_categories_without_findings(self):
        self.analysis["configuration_snapshot"]["groups"].append({
            "category": {"id": "quiet-category", "name": "Категория без находок"},
            "rules": [{"id": "quiet", "kind": "regex", "title": "Только в подробностях"}],
        })
        html = render_to_string("records/_analysis_dialog.html", {
            "message": SimpleNamespace(content=SimpleNamespace(analysis=self.analysis)),
            "perms": {"identity": {"view_originals": True}}, "dialog_id": "message-dialog",
        })
        self.assertIn("<h3>Категория без находок</h3>", html)
        self.assertIn("Только в подробностях", html)

    def test_positive_step_marker_is_local(self):
        from policy_engine.trial_presentation import trace_sections
        sections = trace_sections([{"role": "neural", "document": "Тема", "windows": [{"state": "negative"}]},
                                   {"role": "neural", "document": "Тело", "windows": [{"state": "confirmed"}]}])
        self.assertEqual([s["positive"] for s in sections[0]["steps"]], [0, 1])


    def test_message_policy_mapping_uses_saved_findings_not_category_alone(self):
        from policy_engine.templatetags.dlp_ui import message_policy_categories
        finding = {"category": "c", "rule_id": "r", "excerpt": "synthetic example"}
        accepted = {**finding, "risk": 95, "risk_source": "category"}
        unrelated = {**finding, "rule_id": "other"}
        overview = {"active_policies": [
            {"policy_id": "p1", "name": "First", "findings": [accepted]},
            {"policy_id": "p2", "name": "Second", "findings": [accepted]},
            {"policy_id": "p3", "name": "Unrelated", "findings": [unrelated]},
        ]}
        result = message_policy_categories(overview, [finding, {"category": "other"}])
        self.assertEqual([p["policy_id"] for p in result["c"]], ["p1", "p2"])
        self.assertEqual(result["other"], [])
        self.assertEqual(message_policy_categories({}, [finding]), {"c": []})

    def test_compact_evidence_has_category_and_rule_labels(self):
        html = render_to_string("records/_evidence.html", {
            "findings": [{"category": "c", "rule_id": "r", "risk": 30,
                          "source": "custom-regex", "excerpt": "synthetic example"}],
            "dlp": True, "compact_detectors": True, "show_message_policy": True,
            "category_policies": {"c": [{"policy_id": "p1", "name": "Saved policy"}]},
            "detector_analysis": self.analysis,
        })
        for label in ("Политика", "Saved policy", "Категория", "Правила"):
            self.assertIn(label, html)
