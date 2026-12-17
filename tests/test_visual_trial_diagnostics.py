import unittest

from app.visual_trial_diagnostics import diagnostic, observe_vector, observe_classifier


class VisualTrialDiagnosticsTests(unittest.TestCase):
    def row(self, method, threshold=.85):
        return diagnostic({"id": "r", "config": {"method": method, "min_similarity": threshold}}, "scan.pdf")

    def test_below_threshold_keeps_best_score_and_page(self):
        row = self.row("vector")
        self.assertFalse(observe_vector(row, .7, 1))
        self.assertFalse(observe_vector(row, .8, 2))
        self.assertEqual((row["best_score"], row["best_page"], row["below_threshold"], row["matches"]), (.8, 2, 2, 0))

    def test_opencv_rejection_and_match(self):
        row = self.row("combined")
        self.assertFalse(observe_vector(row, .8, 1))
        self.assertFalse(observe_vector(row, .96, 2, {"confirmed": False, "inliers": 3}))
        self.assertFalse(observe_vector(row, .93, 3, {"confirmed": True, "inliers": 8, "inlier_ratio": .2}))
        self.assertTrue(observe_vector(row, .9, 4, {"confirmed": True, "inliers": 10, "inlier_ratio": .5}))
        self.assertEqual((row["cv_checked"], row["cv_rejected"], row["matches"]), (3, 2, 1))
        self.assertEqual(row["best_cv"]["page"], 2)

    def test_classifier_diagnostic_does_not_count_rejected_as_match(self):
        row = self.row("russian_docs", .2)
        observe_classifier(row, ["passport_ru"], "NONE", None, 0, 1)
        observe_classifier(row, ["passport_ru"], "SNILS_1996", "snils", .9, 2)
        observe_classifier(row, ["passport_ru"], "INTPASSPORT_2011", "passport_ru", .1, 3)
        self.assertEqual((row["unknown_class"], row["other_class"], row["below_threshold"], row["matches"]), (1, 1, 1, 0))
        self.assertEqual(row["best_score"], .1)
        self.assertEqual(row["other_label"], "SNILS_1996")
