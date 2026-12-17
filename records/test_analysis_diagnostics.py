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

    def test_explicit_error_without_exception_is_not_missing_score(self):
        analysis = self.trace([{"id": "r", "kind": "regex", "check_status": "error",
                                "reason_code": "exact_error"}])
        self.assertEqual(detector_summary(analysis)[0]["result"], "Ошибка")

    def test_finding_does_not_duplicate_saved_detector_status(self):
        analysis = self.trace([{"id": "r", "kind": "keywords", "score": 1,
                                "threshold": 1, "match_count": 1}], "full", "diagnostic")
        step = analysis["grouped_detection"]["trace"][0]
        step.update(role="context", document_id="body")
        analysis["findings"] = [{"category": "test", "rule_id": "r", "document_id": "body"}]
        self.assertEqual(detector_summary(analysis)[0]["statuses"], {"Диагностический сигнал": 1})

    def test_zero_matches_and_zero_score_are_completed(self):
        analysis = self.trace([{"id": "r", "kind": "keywords", "match_count": 0},
                               {"id": "m", "kind": "ml", "score": 0, "threshold": .7}], "full", "negative")
        self.assertEqual(trace_sections(analysis["grouped_detection"]["trace"])[0]["completed"], 1)
        self.assertEqual(analysis_issues(analysis), [])

    def test_bound_model_diagnostics_distinguish_missing_category_and_failure(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from pipeline.grouped_detection import local_prediction
        rule = SimpleNamespace(id="r", kind="ml", config={"model_sha256": "sha"})
        category = SimpleNamespace(id="target")
        model = SimpleNamespace(category_id=None, engine="tfidf")
        with patch("pipeline.grouped_detection.enabled", return_value=True), patch(
                "app.ml_runtime.infer_models", return_value=([{"category": "other"}], [])):
            self.assertEqual(local_prediction(rule, "text", category, {"sha": model}, {})[
                "reason_code"], "category_not_in_model")
        model.category_id = "other"
        with patch("pipeline.grouped_detection.enabled", return_value=True), patch(
                "app.ml_runtime.infer_models") as infer:
            self.assertEqual(local_prediction(rule, "text", category, {"sha": model}, {})[
                "reason_code"], "model_category_mismatch")
            infer.assert_not_called()
        model.category_id = None
        with patch("pipeline.grouped_detection.enabled", return_value=True), patch(
                "app.ml_runtime.infer_models", return_value=([], [{"error": "RuntimeError"}])):
            result = local_prediction(rule, "text", category, {"sha": model}, {})
            self.assertEqual(result["reason_code"], "inference_error")
            self.assertEqual(result["error"], "RuntimeError")

    def test_manual_review_is_not_model_failure(self):
        analysis = self.trace([{"id": "r", "kind": "ml", "score": .8, "threshold": .7}], "full", "review")
        self.assertEqual(analysis_issues(analysis)[0]["kind"], "Требуется проверка")

    def test_exact_negative_error_and_disabled_are_saved_separately(self):
        from unittest.mock import patch
        from pipeline.grouped_detection import analyze
        from pipeline.parser_errors import ParserError
        rules = [{"id": "kw", "title": "Keywords", "kind": "keywords", "risk": 70,
                  "config": {"phrases": ["absent"]}},
                 {"id": "rx", "title": "Regex", "kind": "regex", "risk": 70,
                  "config": {"pattern": "absent"}}]
        config = {"settings": {}, "groups": [{"category": {"id": "test", "name": "Test",
            "base_risk": 70, "combination": {"groups": [{"title": "Exact", "role": "context",
            "mode": "any", "rules": ["kw", "rx"]}]}}, "rules": rules}]}
        with patch("pipeline.grouped_detection.ml_models", return_value={}), patch(
                "pipeline.grouped_detection.regex_spans", return_value=[]):
            result = analyze([("body", "", "ordinary text")], config)
        saved = result["trace"][0]["windows"][0]["rules"]
        self.assertEqual([r["check_status"] for r in saved], ["not_matched", "not_matched"])
        self.assertEqual([r["match_count"] for r in saved], [0, 0])
        with patch("pipeline.grouped_detection.ml_models", return_value={}), patch(
                "pipeline.grouped_detection.regex_spans", side_effect=ParserError("regex", "parser", "timeout")):
            result = analyze([("body", "", "ordinary text")], config)
        saved = result["trace"][0]["windows"][0]["rules"]
        self.assertEqual(saved[0]["check_status"], "not_matched")
        self.assertEqual(saved[1]["check_status"], "error")
        self.assertEqual(saved[1]["error"], "timeout")
        config["settings"] = {"detectors": {"regex": False}}
        with patch("pipeline.grouped_detection.ml_models", return_value={}):
            result = analyze([("body", "", "ordinary text")], config)
        self.assertEqual(result["trace"][0]["windows"][0]["rules"][1]["check_status"], "disabled")

    def test_unknown_legacy_partial_shows_fallback(self):
        self.assertEqual(len(analysis_issues({}, {"state": "PARTIAL", "reason": "Unknown"})), 1)

    def test_pure_review_display_uses_saved_diagnostics(self):
        from app.check_diagnostics import manual_review_only
        from records.dlp_completeness import classify_cycle
        analysis = self.trace([{"id": "r", "score": .8, "threshold": .7}], "full", "review")
        self.assertTrue(manual_review_only(analysis["grouped_detection"]["trace"]))
        from app.check_diagnostics import execution_diagnostics
        meta = {"analysis__execution_diagnostics": execution_diagnostics(analysis), "analysis__engine_errors":
                [{"engine": "grouped", "error": "incomplete_detection"}]}
        result = classify_cycle("PARTIAL", meta, [], None, None)
        self.assertEqual((result["state"], result["label"]), ("REVIEW", "Требуется проверка"))
        meta["analysis__execution_diagnostics"]["errors"].append("inference_error")
        self.assertEqual(classify_cycle("PARTIAL", meta, [], None, None)["label"], "Ошибка анализа")


    def test_ocr_quality_does_not_limit_group_coverage(self):
        from unittest.mock import patch
        from app.check_diagnostics import execution_diagnostics
        from pipeline.grouped_detection import analyze
        blocks = [{"text": "secret", "confidence": .95}, {"text": "noise", "confidence": .3}]
        config = {"settings": {}, "attachment_ocr": {"doc": {"ocr": [
            {"page": 1, "engine": "rapidocr", "blocks": blocks}]}}, "groups": [
            {"category": {"id": "test", "name": "Test", "base_risk": 70,
                "combination": {"groups": [{"title": "Exact", "role": "context",
                    "context_only": False, "mode": "any", "rules": ["kw"]}]}},
             "rules": [{"id": "kw", "title": "Keywords", "kind": "keywords", "risk": 70,
                        "config": {"phrases": ["secret"]}}]}]}
        for confidence, found in ((.95, True), (.2, False)):
            with self.subTest(confidence=confidence):
                blocks[0]["confidence"] = confidence
                with patch("pipeline.grouped_detection.ml_models", return_value={}):
                    result = analyze([("doc", "scan.png", "secret\nnoise")], config)
                self.assertEqual(bool(result["findings"]), found)
                self.assertEqual(result["trace"][0]["coverage"], "full")
                diagnostics = execution_diagnostics({"grouped_detection": result})
                self.assertFalse(diagnostics["errors"] or diagnostics["scope"] or diagnostics["unknown"])
                self.assertTrue(diagnostics["quality"])


    def test_explicit_scope_limits_require_all_selected_windows_to_finish(self):
        from copy import deepcopy
        from app.check_diagnostics import analysis_limit_summary
        step = {"document_id": "body", "coverage": "incomplete", "reason_code": "window_limit",
                "scope_limited": True, "windows_selected": 1, "windows_total": 3,
                "windows": [{"state": "review"}, {"state": "negative", "rules": [
                    {"check_status": "not_matched", "score": .1}]}]}
        self.assertEqual(analysis_limit_summary([step]), {"ocr": None, "scope": ["window_limit"]})
        for change in ({"scope_limited": False}, {"windows_selected": 0},
                       {"reason_code": "inference_error"}, {"windows": [{"state": "review"}]}):
            self.assertIsNone(analysis_limit_summary([{**step, **change}]))
        failed = deepcopy(step)
        failed["windows"][1]["rules"][0]["error"] = "timeout"
        self.assertIsNone(analysis_limit_summary([failed]))
        self.assertIsNone(analysis_limit_summary([step], [{"status": "error"}]))
        review = deepcopy(step)
        review["windows"][1]["state"] = "review"
        self.assertIsNone(analysis_limit_summary([review]))
        combined = {**step, "document_id": "attachment", "ocr_quality_limited": True,
                    "ocr": {"reason": "ocr_low_confidence", "accepted": 3, "skipped": 1}}
        self.assertEqual(analysis_limit_summary([combined]), {
            "ocr": {"documents": 1, "accepted": 3, "skipped": 1}, "scope": ["window_limit"]})
