"""Isolated decision, coverage and routing regressions (no model download)."""
import unittest
from unittest.mock import patch

from app.russian_docs import candidate_boxes, nearest, recognize, rule_accepts


class RussianDocsTests(unittest.TestCase):
    def test_metric_rejects_outside_center(self):
        import numpy as np
        c = np.array([[1., 0.], [0., 1.]])
        self.assertEqual(nearest([1., 0.], ["INTPASSPORT_2011", "SNILS_2019"], c, [.2, .2], "cosine"), ("INTPASSPORT_2011", 1.))
        self.assertEqual(nearest([-1., -1.], ["A", "B"], c, [.2, .2], "cosine"), ("NONE", 0.))
        self.assertEqual(nearest([1.5, 0.], ["A", "B"], c, [.5, .5], "euclidean"), ("NONE", 0.))

    def test_rules_do_not_require_reference(self):
        from policy_engine.rule_config import validate_config
        cfg = validate_config("visual", {"method": "russian_docs", "doc_types": ["passport_ru"], "min_similarity": .2})
        self.assertEqual(cfg["reference_ids"], [])
        self.assertTrue(rule_accepts(cfg, {"doc_type": "passport_ru", "score": .3}))
        self.assertFalse(rule_accepts(cfg, {"doc_type": "snils", "score": .9}))
        self.assertFalse(rule_accepts(cfg, {"doc_type": "passport_ru", "score": .1}))
        with self.assertRaises(ValueError):
            validate_config("visual", {"method": "russian_docs", "doc_types": ["bad"]})
        with self.assertRaises(ValueError):
            validate_config("visual", {"method": "vector", "reference_ids": []})

    def test_bounded_crops_and_dedup(self):
        from PIL import Image
        im = Image.new("RGB", (320, 427))
        self.assertEqual(len(candidate_boxes(im)), 14)
        with patch("app.russian_docs.classify", return_value=("INTPASSPORT_2011", .8)):
            hits = recognize(im, allowed={"passport_ru"})
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["box"], [0., 0., 1., 1.])
        with patch("app.russian_docs.classify", return_value=("NONE", 0.)):
            self.assertEqual(recognize(im, threshold=0.), [])


if __name__ == "__main__":
    unittest.main()
