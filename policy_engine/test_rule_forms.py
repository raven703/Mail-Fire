from unittest.mock import patch

from django.test import SimpleTestCase

from policy_engine.rule_forms import StructuredRuleForm
from records.models import CategoryRule


class StructuredRuleTests(SimpleTestCase):
    def test_ml_guidance_uses_plain_language(self):
        from django.template.loader import render_to_string
        html = render_to_string('policy_engine/_rule_editor.html', {'rule': self.form(kind='ml')})
        self.assertIn('Для работы правила ML-анализ должен быть включён в настройках развёртывания.', html)
        self.assertIn('Размер фрагмента не должен превышать лимит модели.', html)
        self.assertIn('После изменения разбиения текста проверьте порог уверенности на контрольных примерах.', html)
        self.assertNotIn('ML inference', html)

    def test_text_splitting_label_and_tooltip(self):
        form = self.form(kind='ml')
        field = form['configure_context']
        self.assertEqual(field.label,
            'Настроить разбиение текста (иначе — один вход с обрезкой до лимита модели)')
        self.assertIn('title="Без галочки текст передаётся модели одним входом;', str(field))
        self.assertIn('После изменения разбиения проверьте порог уверенности', str(field))

    def test_new_rule_offers_models_before_switching_kind_to_ml(self):
        from types import SimpleNamespace
        model = SimpleNamespace(name='Imported RuBERT', engine='rubert', artifact_sha256='a' * 64,
                                metrics={'artifact_sha256': 'a' * 64})
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [model]
            form = StructuredRuleForm()
        self.assertIn('a' * 64, dict(form.fields['model_sha256'].choices))

    def test_category_method_respects_deployment_gate(self):
        from types import SimpleNamespace
        from policy_engine.templatetags.category_ui import detection_method
        category = SimpleNamespace(mode='ml')
        with patch.dict('os.environ', {'MICE_ML_INFERENCE_ENABLED': 'true'}):
            self.assertEqual(detection_method(category), 'ML')
        with patch.dict('os.environ', {'MICE_ML_INFERENCE_ENABLED': 'false'}):
            self.assertIn('выключен', detection_method(category))

    def form(self, **values):
        with patch("policy_engine.rule_forms.Reference.objects") as refs, patch('policy_engine.rule_forms.MLModel.objects') as models:
            models.defer.return_value.order_by.return_value = []
            refs.order_by.return_value.values_list.return_value = [("ref", "Reference")]
            return StructuredRuleForm({"title": "Rule", "risk": 70, "priority": 100, "enabled": "on", **values})

    def test_all_engine_configs_without_json(self):
        cases = [({"kind": "keywords", "phrases": "secret phrase", "match_type": "word"}, "phrases"),
                 ({"kind": "regex", "pattern": "secret"}, "pattern"),
                 ({"kind": "reference", "reference_ids": ["ref"], "min_similarity": .8}, "reference_ids"),
                 ({"kind": "ml", "min_confidence": 0}, "min_confidence"),
                 ({"kind": "llm", "llm_criterion": "Financial plan", "llm_threshold": .8}, "criterion"),
                 ({"kind": "keywords", "match_type": "flexible", "term_0_text": "secret", "term_0_weight": 4,
                   "term_0_required": "on", "min_score": 3, "window": 12}, "terms")]
        for values, key in cases:
            form = self.form(**values)
            # Model uniqueness is unrelated to configuration validation.
            with patch.object(CategoryRule, "validate_unique"):
                self.assertTrue(form.is_valid(), form.errors)
            self.assertIn(key, form.save(commit=False).config)
            self.assertNotIn("config", form.fields)

    def test_original_validator_rejects_unsafe_regex(self):
        form = self.form(kind="regex", pattern="(secret)+")
        self.assertFalse(form.is_valid())