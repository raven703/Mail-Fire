import unittest

from app.ml_multitask import IGNORE, token_targets
from app.span_review import digest, training_mode, validate_review


class SpanReviewTests(unittest.TestCase):
    def test_partial_unicode(self):
        text = "🙂 два слова"
        row = dict(text=text, **validate_review(text, True, "partial", [{"start": 2, "end": 5}]))
        self.assertEqual(text[2:5], "два")
        self.assertEqual(token_targets([(0, 1), (2, 4), (4, 5), (6, 11)], row), [IGNORE, 1, 2, IGNORE])

    def test_safe_needs_confirmation(self):
        for status, label in [("unannotated", IGNORE), ("complete", 0)]:
            row = dict(text="текст", **validate_review("текст", False, status, []))
            self.assertEqual(token_targets([(0, 5)], row), [label])

    def test_invalid_reviews(self):
        for positive, status, spans in [
            (False, "partial", [(0, 2)]), (True, "complete", []), (True, "partial", []),
            (True, "unannotated", [(0, 1)]), (True, "partial", [(0, 2), (1, 4)]),
            (True, "complete", [(0, 9)]), (True, "partial", [(True, 3)])]:
            with self.assertRaises(ValueError):
                validate_review("текст", positive, status, [dict(start=a, end=b) for a, b in spans])

    def test_modes(self):
        rows = [validate_review("текст", False, "complete", [])]
        self.assertEqual(training_mode("auto", True, rows), "classification")
        for mode, parent in [("both", True), ("auto", False), ("classification", False)]:
            with self.assertRaises(ValueError):
                training_mode(mode, parent, rows)
        rows.append(validate_review("текст", True, "complete", [dict(start=0, end=5)]))
        self.assertEqual(training_mode("auto", True, rows), "both")
        self.assertEqual(training_mode("both", False, rows), "both")
        self.assertEqual(training_mode("classification", True, rows), "classification")

    def test_snapshot(self):
        self.assertNotEqual(digest(["текст", []]), digest(["текст", [dict(start=0, end=2)]]))
