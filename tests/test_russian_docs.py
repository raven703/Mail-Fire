"""Isolated decision, coverage and routing regressions (no model download)."""
import unittest
from unittest.mock import patch

from app.russian_docs import candidate_boxes, nearest, recognize, rule_accepts


class RussianDocsTests(unittest.TestCase):
    def test_separated_documents_override_whole_page_class(self):
        from PIL import Image, ImageDraw
        image = Image.new('RGB', (500, 700), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 20, 470, 280), fill='gray')
        draw.rectangle((30, 410, 470, 680), fill='gray')
        with patch('app.russian_docs.classify', side_effect=[('INTPASSPORT_2011', .9), ('SNILS_1996', .8)]):
            hits = recognize(image, allowed={'passport_ru', 'snils'})
        self.assertEqual({h['doc_type'] for h in hits}, {'passport_ru', 'snils'})
        self.assertLess(hits[0]['box'][3], hits[1]['box'][1])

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

    def test_known_other_document_does_not_become_passport_crop(self):
        from PIL import Image
        with patch('app.russian_docs.classify', side_effect=[('BIRTHCERT_2018', .98),
                ('INTPASSPORT_2011', .94)]) as classify:
            self.assertEqual(recognize(Image.new('RGB', (400, 600)), allowed={'passport_ru'}), [])
            self.assertEqual(classify.call_count, 1)

    def test_diagnostics_observe_rejected_class_without_extra_inference(self):
        from PIL import Image
        im = Image.new("RGB", (400, 600))
        seen = []
        with patch("app.russian_docs.classify", return_value=("BIRTHCERT_2018", .98)) as classify:
            hits = recognize(im, allowed={"passport_ru"}, observe=lambda *args: seen.append(args))
        self.assertEqual(hits, [])
        self.assertEqual(seen, [("BIRTHCERT_2018", "birth_certificate", .98)])
        self.assertEqual(classify.call_count, 1)

    def test_evidence_and_objects_are_separate_for_three_methods(self):
        from app.evidence import evidence_count, object_count
        text = {'category': 'RU_PASSPORT', 'source': 'custom-native', 'document_id': 'file',
                'start': 10, 'end': 20, 'risk': 75}
        vector = {**text, 'source': 'visual-reference', 'start': 0, 'end': 0,
                  'visual': {'page_index': 0, 'part': 'scan', 'box': [0, 0, 1, 1]}}
        classifier = {**vector, 'visual': {**vector['visual'], 'method': 'russian_docs'}}
        self.assertEqual(evidence_count([text, vector, classifier]), 3)
        self.assertEqual(object_count([text, vector, classifier]), 1)


if __name__ == "__main__":
    unittest.main()
