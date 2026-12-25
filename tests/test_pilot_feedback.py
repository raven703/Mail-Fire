import unittest
from time import monotonic

from app.check_diagnostics import execution_diagnostics, unavailable, retained_risk
from app.inference_diagnostics import InferenceLimit, failure
from app.ml_dual import confirm


class PilotFeedbackTests(unittest.TestCase):
    def test_tiny_only_not_error_and_real_failure_retained(self):
        tiny = {"engine": "visual", "error": "image_too_small"}
        self.assertEqual(execution_diagnostics({"engine_errors": [tiny]})["errors"], [])
        self.assertEqual(execution_diagnostics({"engine_errors": [tiny,
            {"engine": "visual", "error": "invalid_image_or_document:ValueError"}]})["errors"],
            ["invalid_image_or_document:ValueError"])

    def test_quality_does_not_hide_real_failure_or_prove_full_coverage(self):
        analysis = {"grouped_detection": {"trace": [{"coverage": "incomplete",
            "ocr": {"reason": "ocr_low_confidence", "accepted": 0, "skipped": 4}}]}}
        diag = execution_diagnostics(analysis)
        self.assertEqual(diag["quality"], ["ocr_low_confidence"])
        self.assertEqual(diag["scope"], ["ocr_quality_coverage"])
        self.assertEqual(diag["errors"], [])
        analysis["engine_errors"] = [{"engine": "ml", "reason_code": "inference_memory"}]
        self.assertEqual(execution_diagnostics(analysis)["errors"], ["inference_memory"])
        self.assertEqual(retained_risk(10, 90, True), 90)

    def test_model_diagnostics_distinguish_budget_timeout_and_oom(self):
        errors = [failure(exc, "private text", monotonic()) for exc in (
            InferenceLimit("window_limit", token_count=120000, windows_total=300, window_limit=256),
            TimeoutError("private message"), MemoryError("private message"))]
        self.assertEqual([e["reason_code"] for e in errors],
                         ["window_limit", "inference_timeout", "inference_memory"])
        self.assertNotIn("private", str(errors))
        limited = unavailable("inference_error", errors[:1])
        self.assertEqual(limited["reason_code"], "window_limit")
        self.assertEqual(limited["inference_diagnostics"]["token_count"], 120000)
        self.assertEqual(unavailable("inference_error", errors)["reason_code"], "inference_error")

    def test_threat_word_is_not_a_context_confirmation(self):
        word = "Пулково"
        result = confirm(word, {"confidence": .2, "threat_spans": [{"start": 0, "end": len(word)}]},
                         .1, .7, lambda _: self.fail("A single word is not a contextual confirmation"))
        self.assertFalse(result["matched"])
        self.assertEqual(result["dual_threshold"]["primary_word_count"], 1)
        # No blacklist and no threshold suppression. Reproduce the actual
        # model separately if its primary score already exceeds the upper cutoff.
        high = confirm(word, {"confidence": .9}, .1, .7, lambda _: self.fail("unexpected second pass"))
        self.assertTrue(high["matched"])

    def test_incomplete_dual_pass_cannot_confirm_or_be_negative(self):
        for coverage in ("sampled", "incomplete"):
            with self.subTest(coverage=coverage):
                result = confirm("example", {"confidence": .9, "coverage": coverage}, .1, .7,
                                 lambda _: self.fail("unexpected second pass"))
                self.assertIsNone(result["matched"])
                self.assertEqual(result["coverage"], "incomplete")
        result = confirm("Header\nMessage: A complete contextual assertion", {"confidence": .2},
                         .1, .7, lambda _: {"confidence": .9, "coverage": "incomplete"})
        self.assertIsNone(result["matched"])

        def beyond_window(_):
            raise InferenceLimit("inference_token_limit", token_count=513, model_token_limit=512)

        result = confirm("Header\nMessage: A complete contextual assertion", {"confidence": .2},
                         .1, .7, beyond_window)
        self.assertIsNone(result["matched"])
        self.assertEqual(result["reason_code"], "inference_token_limit")
        self.assertEqual(result["inference_diagnostics"]["token_count"], 513)


if __name__ == "__main__":
    unittest.main()
