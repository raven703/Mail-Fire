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

    def test_many_single_page_office_images_share_one_sample(self):
        images = [{"pages": 1, "required": None}] * 23
        targets = list(page_targets(images, "adaptive", False))
        self.assertEqual(len(targets), 7)
        self.assertEqual((targets[0], targets[-1]), ((0, 1), (22, 1)))
        self.assertEqual(list(page_targets(images, "adaptive", True)), targets)
        self.assertEqual(len(list(page_targets(images, "full", True))), 23)

    def test_secret_batch_preserves_member_boundaries(self):
        from unittest.mock import patch
        from app.secret_scan import scan_batch
        with patch("app.secret_scan.scan", side_effect=lambda data: data):
            self.assertEqual(scan_batch(b"\0\0\0\1a\0\0\0\2bc")["results"], [b"a", b"bc"])
            with self.assertRaises(ValueError):
                scan_batch(b"\0\0\0\2a")
