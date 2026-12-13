import unittest

from app.ml_dual import candidates, confirm


class DualThresholdTests(unittest.TestCase):
    def test_primary_and_below_threshold_do_not_repeat(self):
        for score, decision in ((.8, "primary_confirmed"), (.0001, "below_model_threshold")):
            result = confirm("ordinary example", {"confidence": score}, .001, .7,
                             lambda text: self.fail("unexpected inference"))
            self.assertEqual(result["dual_threshold"]["decision"], decision)

    def test_labelled_content_and_primary_evidence(self):
        text = "Metadata: automated notice\nСообщение: Example sentence contains important evidence."
        result = confirm(text, {"confidence": .02, "threat_spans": []}, .001, .7,
                         lambda part: {"confidence": .9})
        self.assertEqual(result["confidence"], .9)
        self.assertEqual(result["dual_threshold"]["primary_score"], .02)
        row = result["confirmed_context"]
        self.assertEqual(text[row["start"]:row["end"]], "Example sentence contains important evidence.")

    def test_context_retains_negation_and_word_boundaries(self):
        text = "First sentence. This is not a dangerous situation. Last sentence.\n" + "x" * 1700
        start = text.index("dangerous") + 2
        rows = candidates(text, [{"start": start, "end": start + 3}])
        self.assertTrue(rows)
        part = text[rows[0]["start"]:rows[0]["end"]]
        self.assertIn("not a dangerous situation", part)

    def test_no_confirmation_by_fragment_alone(self):
        result = confirm("abc", {"confidence": .02, "threat_spans": [{"start": 0, "end": 3}]},
                         .001, .7, lambda part: self.fail("too short"))
        self.assertEqual(result["dual_threshold"]["decision"], "unconfirmed")

    def test_failed_local_check_is_incomplete(self):
        def fail(part):
            raise RuntimeError("local error")
        result = confirm("Header\nMessage: A useful local example", {"confidence": .02}, .001, .7, fail)
        self.assertEqual(result["coverage"], "incomplete")
        self.assertEqual(result["dual_threshold"]["decision"], "incomplete")

    def test_invalid_threshold_order(self):
        with self.assertRaises(ValueError):
            confirm("Example", {"confidence": .2}, .7, .1, lambda part: {})

    def test_bounded_and_unique(self):
        text = "\n".join("Message: Example content number " + str(i) for i in range(10))
        rows = candidates(text, [])
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({text[r["start"]:r["end"]] for r in rows}), 3)
