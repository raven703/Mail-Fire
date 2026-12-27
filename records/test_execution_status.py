"""Compact common-contract tests; no database, models or inference services."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.template.loader import get_template

from app.check_diagnostics import execution_diagnostics, extraction_check, retained_risk
from records.analysis_diagnostics import analysis_issues
from records.dlp_completeness import classify_cycle, status_message_ids
from records.processing_status import describe


class ExecutionStatusTests(SimpleTestCase):
    def test_attachment_format_and_extraction_limits_are_scope(self):
        samples = [
            ("UNSUPPORTED", {}, "unsupported_attachment_format"),
            ("PARTIAL", {"error": "Превышен лимит текста XLSX", "ocr_state": "sampled"}, "document_limit"),
            ("PARTIAL", {"error": "attachment_expansion_limit"}, "attachment_expansion_limit"),
            ("FAILED", {"error": "BadZipFile"}, "parser_failure"),
            ("PARTIAL", {"error": "legacy_office_conversion_failed"}, "legacy_office_conversion_failed"),
            ("PARTIAL", {"error": "Превышен лимит текста XLSX", "ocr_state": "error"}, "ocr_failed"),
        ]
        policy = {"pk": "p", "status": "DONE"}
        evaluation = {"job_id": "p", "decisions_present": True, "incomplete": True}
        for status, details, code in samples:
            with self.subTest(code=code):
                check = extraction_check(status, details)
                self.assertEqual(check["reason_code"], code)
                diagnostics = execution_diagnostics({"extraction_checks": [check]})
                scope = code in {"unsupported_attachment_format", "document_limit", "attachment_expansion_limit"}
                self.assertEqual(diagnostics["scope"], [code] if scope else [])
                self.assertEqual(diagnostics["errors"], [] if scope else [code])
                meta = {"analysis__execution_diagnostics": diagnostics}
                cycle = classify_cycle("PARTIAL", meta, [], policy, evaluation)
                self.assertEqual(cycle["state"], "PARTIAL" if scope else "FAILED")
        self.assertEqual(execution_diagnostics({
            "engine_errors": [{"engine": "visual", "error": "unsupported_visual"}],
        })["scope"], ["unsupported_visual"])

    def test_common_contract(self):
        cases = [
            ({"status": "not_matched", "match_count": 0}, "ANALYZED"),
            ({"status": "not_applicable"}, "ANALYZED"),
            ({"status": "disabled"}, "ANALYZED"),
            ({"status": "unavailable", "optional_omission": True}, "ANALYZED"),
            ({"status": "incomplete", "reason_code": "window_limit"}, "PARTIAL"),
            ({"status": "error", "reason_code": "inference_error"}, "FAILED"),
            ({"status": "disabled", "required": True}, "FAILED"),
        ]
        policy = {"pk": "p", "status": "DONE"}
        evaluation = {"job_id": "p", "decisions_present": True, "incomplete": False}
        for row, expected in cases:
            with self.subTest(row=row):
                analysis = {"rule_checks": [row]}
                diagnostics = execution_diagnostics(analysis)
                meta = {"analysis__execution_diagnostics": diagnostics}
                cycle = classify_cycle("PARTIAL", meta, [], policy, evaluation)
                self.assertEqual(cycle["state"], expected)
                self.assertEqual(describe(SimpleNamespace(status="PARTIAL", content_id="c"), cycle=cycle)["state"], expected)
        for accepted, skipped, reason in [(0, 0, "ocr_empty"), (0, 4, "ocr_low_confidence"), (3, 2, "ocr_low_confidence")]:
            with self.subTest(accepted=accepted, skipped=skipped):
                analysis = {"grouped_detection": {"trace": [{"coverage": "full", "document_id": "a",
                    "ocr": {"reason": reason, "accepted": accepted, "skipped": skipped}, "windows": []}]}}
                diagnostics = execution_diagnostics(analysis)
                self.assertEqual(classify_cycle("ANALYZED", {"analysis__execution_diagnostics": diagnostics}, [], policy, evaluation)["state"],
                                 "PARTIAL" if skipped else "ANALYZED")
        analysis = {"grouped_detection": {"trace": [{"coverage": "full", "windows": [{"state": "review",
            "rules": [{"score": .4, "check_status": "not_matched"}]}]}]}}
        diagnostics = execution_diagnostics(analysis)
        self.assertEqual(classify_cycle("PARTIAL", {"analysis__execution_diagnostics": diagnostics}, [], policy, evaluation)["state"], "REVIEW")
        analysis["engine_errors"] = [{"engine": "regex", "error": "RuntimeError"}, {"engine": "visual", "error": "visual_page_limit"}]
        diagnostics = execution_diagnostics(analysis)
        self.assertTrue(diagnostics["review"])
        self.assertTrue(diagnostics["scope"])
        self.assertEqual(classify_cycle("PARTIAL", {"analysis__execution_diagnostics": diagnostics}, [], policy, evaluation)["state"], "FAILED")
        self.assertEqual(classify_cycle("PARTIAL", {"analysis__execution_diagnostics": diagnostics}, [], {"status": "RUNNING"}, None)["state"], "PROCESSING")
        self.assertEqual(classify_cycle("ANALYZED", {}, [], policy, evaluation)["state"], "UNKNOWN")

    def test_saved_findings_and_quality_are_not_execution_errors(self):
        analysis = {"findings": [{"risk": 90, "finding_count": 2, "object_count": 1}],
                    "rule_checks": [{"status": "error", "reason_code": "model_not_found", "required": True}],
                    "grouped_detection": {"trace": [{"coverage": "full", "document_id": "a", "windows": [],
                        "ocr": {"reason": "ocr_low_confidence", "accepted": 0, "skipped": 4}}]}}
        before = deepcopy(analysis)
        analysis["execution_diagnostics"] = execution_diagnostics(analysis)
        self.assertEqual(analysis["findings"], before["findings"])
        self.assertEqual(analysis["rule_checks"], before["rule_checks"])
        self.assertEqual(retained_risk(0, 90, bool(analysis["execution_diagnostics"]["errors"])), 90)
        self.assertEqual(retained_risk(95, 90, True), 95)
        issues = analysis_issues(analysis)
        self.assertTrue(any(row["kind"] == "Техническая ошибка" for row in issues))
        self.assertTrue(any(row["kind"] == "Предупреждение о качестве" for row in issues))
        self.assertTrue(any(row["kind"] == "Ограничение охвата" for row in issues))
        self.assertEqual(extraction_check("PARTIAL", {"ocr_required": True})["status"], "unavailable")
        pending = extraction_check("PARTIAL", {"ocr_required": True, "ocr_state": "pending"})
        self.assertEqual(pending, {"status": "pending", "reason_code": "ocr_pending"})
        self.assertEqual(execution_diagnostics({"extraction_checks": [pending]})["errors"], [])
        self.assertEqual(extraction_check("PARTIAL", {"error": "page limit"})["reason_code"], "document_limit")

    def test_filter_and_templates_use_common_status(self):
        message = SimpleNamespace(pk="m", status="PARTIAL", content_id="c")
        rows = SimpleNamespace(only=lambda *args: SimpleNamespace(iterator=lambda **kwargs: iter([message])))
        with patch("records.dlp_completeness.cycle_states", return_value={"m": {"state": "REVIEW", "label": "Требуется проверка", "reason": ""}}), patch("records.processing_status.latest_jobs", return_value={}):
            self.assertEqual(status_message_ids(rows, {"REVIEW"}), ["m"])
            self.assertEqual(status_message_ids(rows, {"PARTIAL"}), [])
        get_template("records/messages.html")
