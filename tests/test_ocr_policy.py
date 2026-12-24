import unittest

from app.ocr_policy import coverage, page_key, page_targets, sample_complete


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.docs = [{"pages": 50, "required": None}]
        self.values = {"mode": "adaptive", "sample_limit": 15}
        self.targets = list(page_targets(self.docs, "adaptive", False))
        self.progress = {"documents": self.docs, "pages": {
            page_key(pair): {"state": "done"} for pair in self.targets
        }}

    def test_background_does_not_expand_sample(self):
        self.assertEqual(len(self.targets), 7)
        self.assertEqual(list(page_targets(self.docs, "adaptive", True)), self.targets)
        self.assertTrue(sample_complete(self.progress, self.values))
        self.assertEqual(coverage(self.progress), (7, 50, False))
        self.assertFalse(sample_complete(self.progress, self.values | {"mode": "full"}))
        self.assertEqual(set(page_targets(self.docs, "full", True)), {(0, i) for i in range(1, 51)})

    def test_errors_and_missing_pages_are_not_successes(self):
        for state in ("failed", "retry"):
            self.progress["pages"]["0:1"]["state"] = state
            self.assertFalse(sample_complete(self.progress, self.values))
        del self.progress["pages"]["0:1"]
        self.assertFalse(sample_complete(self.progress, self.values))

    def test_limit_applies_to_each_leaf(self):
        self.assertEqual(list(page_targets(self.docs * 2, "adaptive", True, 2)),
                         [(0, 1), (0, 50), (1, 1), (1, 50)])
