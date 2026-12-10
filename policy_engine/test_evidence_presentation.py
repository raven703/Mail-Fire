from unittest import TestCase
from django.template.loader import render_to_string

from policy_engine.evidence_presentation import (
    combination_display, exact_excerpt_parts, highlighted_body, reader_body_parts, prediction_display,
)


class EvidencePresentationTests(TestCase):
    def test_literal_and_context_are_escaped_in_rendered_evidence(self):
        finding = {'source': 'custom-regex', 'excerpt': '<script>alert(1)</script>',
                   'original_excerpt': '<script>', 'document_id': 'body'}
        html = render_to_string('records/_evidence.html', {'findings': [finding]})
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>', html)
        self.assertIn('<mark class="evidence-highlight">', html)
        finding['source'] = 'custom-ml'
        html = render_to_string('records/_evidence.html', {'findings': [finding]})
        self.assertNotIn('<mark', html)

    def test_priority_uses_historical_names_and_explains_thresholds(self):
        finding = {"combination": {
            "mode": "priority",
            "config": {"leader": "a", "supporter": "b", "upper": .9, "lower": .4, "support_threshold": .6},
            "scores": {"a": .95}, "reason": "leading_above_upper",
        }}
        result = combination_display(finding, {"a": {"title": "Старое название", "kind": "ml"},
                                               "b": {"title": "Проверка слов", "kind": "keywords"}})
        self.assertIn("не требуется", result["reason"])
        self.assertEqual(result["rows"][0]["title"], "Старое название")
        self.assertEqual(result["rows"][0]["score"], "0,95")
        self.assertEqual(result["rows"][1]["score"], "—")
        self.assertEqual(result["rows"][1]["status"], "Не требуется / нет оценки")

    def test_boolean_rules_distinguish_zero_missing_and_unavailable(self):
        result = combination_display({"combination": {"mode": "any", "reason": "any_detector_matched",
            "scores": {"a": {"available": True, "matched": False, "score": 0},
                       "b": {"available": False, "matched": False},
                       "c": {"available": True, "matched": True, "score": 1}}}})
        self.assertEqual([r["score"] for r in result["rows"]], ["0", "—", "1"])
        self.assertEqual([r["status"] for r in result["rows"]], ["Не сработало", "Недоступно", "Сработало"])

    def test_context_marks_only_literal_and_not_ml(self):
        row = {"source": "custom-keywords", "excerpt": "До секрет после", "original_excerpt": "секрет"}
        self.assertEqual([p["text"] for p in exact_excerpt_parts(row) if p["marked"]], ["секрет"])
        row["source"] = "custom-ml"
        self.assertFalse(any(p["marked"] for p in exact_excerpt_parts(row)))
        row = {"source": "custom-ml", "fragments": [{"excerpt": "lower", "score": .1}, {"excerpt": "higher", "score": .9}]}
        self.assertEqual(exact_excerpt_parts(row), [{"text": "higher", "marked": False}])

    def test_body_validates_coordinates_document_and_exact_text(self):
        text = "abc secret xyz secret"
        finding = {"document_id": "body", "source": "custom-regex", "start": 4, "end": 10, "original_excerpt": "secret"}
        analysis = {"semantic_body_length": 14, "findings": [finding,
                    {**finding, "document_id": "attachment-id"},
                    {**finding, "start": 15, "end": 21},
                    {**finding, "start": 0, "end": 3},
                    {**finding, "source": "custom-horizon", "start": 0, "end": 3, "original_excerpt": "abc"}]}
        parts = highlighted_body(text, analysis)
        self.assertEqual("".join(p["text"] for p in parts), text)
        self.assertEqual([p["text"] for p in parts if p["marked"]], ["secret"])

    def test_reader_only_body_and_long_body_expansion(self):
        text = "a" * 2998 + "secret" + "b" * 6996
        combined = text + "\nEXTRACTED_ATTACHMENT"
        analysis = {"semantic_body_length": len(text), "findings": [
            {"document_id": "body", "source": "custom-regex", "start": 2998,
             "end": 3004, "excerpt": "secret"}]}
        result = reader_body_parts(combined, analysis, True)
        self.assertEqual(len("".join(p["text"] for p in result["preview"])), 3000)
        self.assertEqual("".join(p["text"] for p in result["preview"] + result["rest"]), text)
        self.assertEqual("".join(p["text"] for p in result["preview"] + result["rest"] if p["marked"]), "secret")
        self.assertTrue(reader_body_parts(combined, {}, True)["boundary_missing"])
        self.assertEqual(reader_body_parts("short", {}, False)["rest"], [])

    def test_prediction_uses_snapshot_titles(self):
        analysis = {"configuration_snapshot": {"groups": [
            {"category": {"id": "c", "name": "Категория"}, "rules": [{"id": "r", "title": "Правило"}]}]},
            "ml_predictions": [{"category": "c", "rule_id": "r", "engine": "rubert",
                                "confidence": .81, "threshold": .7, "document_id": "body"}]}
        row = prediction_display(analysis)[0]
        self.assertEqual((row["category_title"], row["rule_title"], row["engine_title"]), ("Категория", "Правило", "RuBERT"))
        self.assertEqual(row["score_text"], "0,81")
