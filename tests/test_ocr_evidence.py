import unittest

from app.ocr_evidence import display, evidence, filter_ocr_text


class OCREvidenceTests(unittest.TestCase):
    def test_states(self):
        for required, enabled, attempted, status, expected in [
            (False, True, False, "ANALYZED", "not_required"),
            (True, False, False, "PARTIAL", "skipped"),
            (True, True, False, "PARTIAL", "pending"),
            (True, True, True, "FAILED", "error"),
            (True, True, True, "PARTIAL", "unknown"),
        ]:
            with self.subTest(expected=expected):
                self.assertEqual(evidence({}, status, required=required,
                                          enabled=enabled, attempted=attempted)["ocr_state"], expected)

    def test_actual_engine_and_empty(self):
        for blocks, expected in [([], "empty"), ([{"text": "test"}], "done")]:
            details = {"ocr": [{"engine": "rapidocr", "blocks": blocks}]}
            meta = evidence(details, "ANALYZED", attempted=True)
            self.assertEqual(meta["ocr_state"], expected)
            self.assertEqual(display(meta, "ANALYZED")[1], "RapidOCR")

    def test_legacy_unknown(self):
        self.assertEqual(display({}, "ANALYZED")[0], "Нет данных")

    def test_legacy_and_incomplete_metadata(self):
        for details in (None, {}, {"ocr": None}, {"ocr": [None]}):
            self.assertEqual(display(details, "ANALYZED")[0], "Нет данных")
        details = {"ocr": [{"backend": "surya", "blocks": [{"text": "saved"}]}]}
        self.assertEqual(display(details, "ANALYZED"), ("Выполнен", "Surya"))
        self.assertEqual(display(details, "FAILED"), ("Ошибка", "Surya"))

    def test_reanalysis_does_not_inherit_engine_or_state(self):
        details = evidence({}, "PARTIAL", required=True, enabled=False)
        self.assertEqual(display(details, "PARTIAL"), ("Пропущен", "—"))
        self.assertEqual(details["ocr_engines"], [])


    def test_native_text_never_requires_ocr_filtering(self):
        text = "Ordinary forwarded mail"
        details = {"text_provenance_version": 1, "native_text_ranges": [[0, len(text)]],
                   "ocr": [], "ocr_state": "not_required"}
        self.assertEqual(filter_ocr_text(text, details, "forwarded.eml"), (text, None))

    def test_duplicate_text_uses_exact_offsets_and_preserves_native(self):
        text = "same text\nsame text\ntrusted"
        details = {"text_provenance_version": 1, "native_text_ranges": [[0, 9]],
                   "ocr": [{"text_start": 10, "text_end": len(text), "engine": "rapidocr",
                            "blocks": [{"text": "same text", "confidence": .2},
                                       {"text": "trusted", "confidence": .9}]}]}
        filtered, stats = filter_ocr_text(text, details, "forwarded.eml")
        self.assertEqual(filtered, "same text\n         \ntrusted")
        self.assertEqual(stats, {"reason": "ocr_low_confidence", "accepted": 1, "skipped": 1})
        self.assertEqual(len(filtered), len(text))

    def test_invalid_ocr_alignment_masks_only_unverified_text(self):
        text = "native\nunknown\ntrusted"
        details = {"text_provenance_version": 1, "native_text_ranges": [[0, 6]],
                   "ocr": [{"text_start": 7, "text_end": 14, "blocks": [{"text": "different", "confidence": 1}]},
                           {"text_start": 15, "text_end": len(text), "blocks": [{"text": "trusted", "confidence": .9}]}]}
        filtered, stats = filter_ocr_text(text, details, "forwarded.eml")
        self.assertEqual(filtered, "native\n       \ntrusted")
        self.assertEqual(stats["reason"], "ocr_alignment_unknown")
        self.assertEqual(stats["accepted"], 1)
        self.assertEqual(len(filtered), len(text))

    def test_empty_ocr_is_success_and_does_not_remove_native_text(self):
        for text in ("", "native"):
            details = {"text_provenance_version": 1,
                       "native_text_ranges": [[0, len(text)]] if text else [],
                       "ocr": [{"text_start": len(text), "text_end": len(text), "blocks": []}],
                       "ocr_state": "empty"}
            filtered, stats = filter_ocr_text(text, details, "scan.pdf")
            self.assertEqual(filtered, text)
            self.assertEqual(stats["reason"], "" if text else "ocr_empty")

    def test_actual_ocr_failure_remains_incomplete_with_native_text(self):
        details = {"text_provenance_version": 1, "native_text_ranges": [[0, 6]],
                   "ocr_failed": True, "ocr_required": True, "error": "OCR failed"}
        self.assertEqual(evidence(details, "PARTIAL", attempted=True)["ocr_state"], "error")
        self.assertEqual(filter_ocr_text("native", details, "forwarded.eml"),
                         ("native", {"reason": "ocr_failed", "accepted": 0, "skipped": 0}))
        self.assertEqual(filter_ocr_text("legacy OCR", {}, "scan.png")[0], "")

    def test_diagnostics_group_ocr_by_attachment_and_keep_real_errors(self):
        from records.analysis_diagnostics import analysis_issues
        doc = "2f47fb20-3c08-4423-a3a7-b277a9f98f9b"
        steps = [{"category": key, "category_name": name, "document_id": doc,
                  "document": "forwarded.eml", "coverage": "incomplete", "windows": [],
                  "ocr": {"reason": "ocr_alignment_unknown", "accepted": 0, "skipped": 0}}
                 for key, name in (("a", "Category A"), ("b", "Category B"))]
        checks = [{"category": "a", "document_id": doc, "title": f"Rule {i}",
                   "status": "incomplete", "reason_code": "ocr_unavailable"} for i in range(6)]
        checks.append({"category": "b", "document_id": doc, "title": "Model",
                       "status": "error", "reason_code": "inference_error", "error": "timeout"})
        analysis = {"grouped_detection": {"trace": steps * 2, "rule_checks": checks}}
        issues = analysis_issues(analysis)
        self.assertEqual(len(issues), 2)
        ocr = next(item for item in issues if item["rule"] == "OCR")
        self.assertEqual(ocr["document"], "forwarded.eml")
        self.assertEqual(ocr["category"], "Category A, Category B")
        self.assertIn("сопоставить", ocr["reason"])
        self.assertEqual(next(item for item in issues if item["rule"] == "Model")["error"], "timeout")
