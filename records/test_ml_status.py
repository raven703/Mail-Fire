from unittest.mock import patch

from django.test import SimpleTestCase
from django.template.loader import render_to_string
from django.urls import reverse

from records.ml_status import classify_ml_status, ml_status


class MLStatusTests(SimpleTestCase):
    def test_enabled_ui_is_not_a_health_confirmation(self):
        row = {"id": "ml", "name": "ML", "enabled": True, "status_label": "Включён",
               "inference_enabled": True, "total_count": 3, "assigned_count": 3,
               "assigned_models": [{"name": "model", "engine_label": "SetFit"}]}
        html = render_to_string("records/detectors.html", {"rows": [row], "selected": row})
        self.assertIn(reverse("models-page"), html)
        self.assertIn("SetFit", html)
        self.assertIn("Включён (конфигурация)", html)
        self.assertIn("Статус не подтверждает успешную загрузку моделей", html)
        self.assertNotIn('class="badge OK"', html)

    def test_assignments_and_gate(self):
        for total, published, gate, expected in [
            (0, 0, False, "Нет модели"),
            (0, 0, True, "Нет модели"),
            (2, 0, True, "Нет назначений"),
            (2, 0, False, "Нет назначений"),
            (2, 1, False, "Отключён"),
            (2, 1, True, "Включён"),
        ]:
            with self.subTest(total=total, published=published, gate=gate):
                self.assertEqual(classify_ml_status(total, published, gate), expected)

    @patch("records.ml_status.enabled", return_value=False)
    @patch("records.ml_status.CategoryRule.objects")
    @patch("records.ml_status.MLModel.objects")
    def test_assignment_does_not_enable_inference(self, objects, rules, gate):
        objects.values.return_value = [{"artifact_sha256": "a", "name": "v1", "engine": "tfidf"}]
        rules.filter.return_value.values_list.return_value = [{"model_sha256": "a"}]
        status = ml_status()
        self.assertTrue(status["available"])
        self.assertFalse(status["enabled"])
        self.assertEqual(status["status_label"], "Отключён")
        gate.assert_called_once_with("ml")

    @patch("records.ml_status.enabled", return_value=True)
    @patch("records.ml_status.CategoryRule.objects")
    @patch("records.ml_status.MLModel.objects")
    def test_all_supported_engines_are_displayed_without_loading(self, objects, rules, gate):
        objects.values.return_value = [
            {"artifact_sha256": engine, "name": engine, "engine": engine}
            for engine in ("tfidf", "setfit", "rubert", "rubert-multitask")
        ]
        rules.filter.return_value.values_list.return_value = [
            {"model_sha256": "tfidf"}, {"legacy_model_sha256s": ["setfit", "rubert"]},
        ]
        status = ml_status()
        self.assertEqual(status["status_label"], "Включён")
        self.assertEqual(status["total_count"], 4)
        self.assertEqual(status["assigned_count"], 3)
        self.assertEqual([m["engine_label"] for m in status["assigned_models"]],
                         ["TF-IDF / Logistic Regression", "SetFit", "RuBERT-tiny2"])
