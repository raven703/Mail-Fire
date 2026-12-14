from django.test import SimpleTestCase
from records.analysis_diagnostics import analysis_issues
from records.analysis_presentation import detector_summary
from policy_engine.trial_presentation import trace_sections


class DiagnosticReasonTests(SimpleTestCase):
    def trace(self, rules, coverage="incomplete", state="confirmed"):
        return {"grouped_detection": {"trace": [{"category": "test", "category_name": "Test",
            "group": "Neural", "role": "neural", "document": "Body", "coverage": coverage,
            "windows_total": 1, "windows_selected": 1,
            "windows": [{"state": state, "rules": rules}]}]}}

    def test_missing_model_does_not_make_successful_neighbor_partial(self):
        analysis = self.trace([
            {"id": "good", "kind": "ml", "title": "2HEAD", "score": .9, "threshold": .7},
            {"id": "bad", "kind": "ml", "title": "TF-IDF", "score": None, "threshold": None,
             "check_status": "error", "reason_code": "category_not_in_model", "error": "category_not_in_model"}])
        rows = {r["rule_id"]: r for r in detector_summary(analysis)}
        self.assertEqual(rows["good"]["result"], "Сработал")
        self.assertFalse(rows["good"]["partial_result"])
        self.assertEqual(rows["bad"]["result"], "Ошибка")
        self.assertEqual([i["rule"] for i in analysis_issues(analysis)], ["TF-IDF"])

    def test_historical_absence_is_not_negative(self):
        analysis = {"configuration_snapshot": {"groups": [
            {"category": {"id": "test", "mode": "label"}, "rules": [
                {"id": "r", "title": "Rule", "kind": "keywords", "config": {}}]}]}}
        self.assertEqual(detector_summary(analysis)[0]["result"], "Нет данных")

    def test_explicit_skip_not_an_error(self):
        analysis = {"rule_checks": [{"category": "test", "rule_id": "r", "title": "Rule",
                    "kind": "keywords", "document_id": "body", "status": "skipped",
                    "reason_code": "no_native_match"}]}
        self.assertEqual(detector_summary(analysis)[0]["result"], "Пропущен")
        self.assertEqual(analysis_issues(analysis), [])

    def test_zero_matches_and_zero_score_are_completed(self):
        analysis = self.trace([{"id": "r", "kind": "keywords", "match_count": 0},
                               {"id": "m", "kind": "ml", "score": 0, "threshold": .7}], "full", "negative")
        self.assertEqual(trace_sections(analysis["grouped_detection"]["trace"])[0]["completed"], 1)
        self.assertEqual(analysis_issues(analysis), [])

    def test_manual_review_is_not_model_failure(self):
        analysis = self.trace([{"id": "r", "kind": "ml", "score": .8, "threshold": .7}], "full", "review")
        self.assertEqual(analysis_issues(analysis)[0]["kind"], "Требуется проверка")

    def test_unknown_legacy_partial_shows_fallback(self):
        self.assertEqual(len(analysis_issues({}, {"state": "PARTIAL", "reason": "Unknown"})), 1)

    def test_pure_review_display_preserves_partial_state(self):
        from app.check_diagnostics import manual_review_only
        from records.dlp_completeness import classify_cycle
        analysis = self.trace([{"id": "r", "score": .8, "threshold": .7}], "full", "review")
        self.assertTrue(manual_review_only(analysis["grouped_detection"]["trace"]))
        meta = {"analysis__grouped_detection__review_only": True, "analysis__engine_errors":
                [{"engine": "grouped", "error": "incomplete_detection"}]}
        result = classify_cycle("PARTIAL", meta, [], None, None)
        self.assertEqual((result["state"], result["label"]), ("PARTIAL", "Требуется проверка"))
        meta["analysis__engine_errors"].append({"engine": "ml", "error": "RuntimeError"})
        self.assertEqual(classify_cycle("PARTIAL", meta, [], None, None)["label"], "Неполный анализ")
