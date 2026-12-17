from unittest.mock import patch

from django.test import SimpleTestCase

from policy_engine.rule_forms import StructuredRuleForm
from records.models import CategoryRule


class StructuredRuleTests(SimpleTestCase):
    def test_missing_reference_is_a_field_error(self):
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = []
            for kind, field in [('reference', 'reference_ids'), ('semantic', 'reference_ids'), ('visual', 'visual_reference_ids')]:
                form = StructuredRuleForm({'title': 'Missing', 'kind': kind, 'risk': 70, 'priority': 100},
                                          instance=CategoryRule(category_id='cat', kind=kind))
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)

    def test_russian_docs_visual_rule_roundtrip_without_reference(self):
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models, \
             patch.object(CategoryRule, 'validate_unique'):
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = []
            data = {'title': 'Passport', 'kind': 'visual', 'risk': 70, 'priority': 100,
                    'method': 'russian_docs', 'russian_doc_types': ['passport_ru'], 'russian_docs_threshold': .2}
            form = StructuredRuleForm(data, instance=CategoryRule(category_id='cat', kind='visual'))
            self.assertTrue(form.is_valid(), form.errors)
            instance = form.save(commit=False)
            self.assertEqual(instance.config['method'], 'russian_docs')
            self.assertEqual(instance.config['reference_ids'], [])
            self.assertEqual(StructuredRuleForm(instance=instance).initial['russian_docs_threshold'], .2)
            form = StructuredRuleForm({**data, 'russian_doc_types': []}, instance=instance)
            self.assertFalse(form.is_valid())

    def test_dual_mode_roundtrip_disable_and_threshold_validation(self):
        from types import SimpleNamespace
        model = SimpleNamespace(name='2HEAD', engine='rubert-multitask',
            artifact_sha256='a' * 64, category_id='cat', active=True,
            metrics={'threshold': .001})
        data = {'title': 'Rule', 'kind': 'ml', 'risk': 70, 'priority': 100,
                'model_sha256': 'a' * 64, 'min_confidence': .7, 'dual_threshold': 'on'}
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models, \
             patch.object(CategoryRule, 'validate_unique'):
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [model]
            form = StructuredRuleForm(data, instance=CategoryRule(category_id='cat', kind='ml'))
            self.assertTrue(form.is_valid(), form.errors)
            instance = form.save(commit=False)
            self.assertTrue(instance.config['dual_threshold'])
            self.assertTrue(StructuredRuleForm(instance=instance).initial['dual_threshold'])
            form = StructuredRuleForm({k: v for k, v in data.items() if k != 'dual_threshold'}, instance=instance)
            self.assertTrue(form.is_valid(), form.errors)
            self.assertNotIn('dual_threshold', form.save(commit=False).config)
            for overrides in ({'min_confidence': .001}, {'min_confidence': 0},
                              {'model_thresholds': 'on'}, {'model_sha256': ''}):
                form = StructuredRuleForm({**data, **overrides}, instance=CategoryRule(category_id='cat', kind='ml'))
                self.assertFalse(form.is_valid())
            model.engine = 'rubert'
            self.assertFalse(StructuredRuleForm(data, instance=CategoryRule(category_id='cat', kind='ml')).is_valid())

    def test_ml_threshold_does_not_invalidate_hidden_llm_control(self):
        from django.template.loader import render_to_string
        from html.parser import HTMLParser

        class Inputs(HTMLParser):
            def __init__(self):
                super().__init__()
                self.fields = {}

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'input' and attrs.get('type') == 'number' and attrs.get('name'):
                    self.fields[attrs['name']] = attrs

        for threshold in (.002263581147417426, 0, .7):
            with self.subTest(threshold=threshold):
                with patch('policy_engine.rule_forms.Reference.objects') as refs, \
                     patch('policy_engine.rule_forms.MLModel.objects') as models:
                    refs.order_by.return_value.values_list.return_value = []
                    models.defer.return_value.order_by.return_value = []
                    form = StructuredRuleForm(instance=CategoryRule(
                        kind='ml', enabled=False, config={'min_confidence': threshold}))
                inputs = Inputs()
                inputs.feed(render_to_string('policy_engine/_rule_editor.html', {'rule': form}))
                self.assertEqual(float(inputs.fields['min_confidence']['value']), threshold)
                self.assertEqual(float(inputs.fields['llm_threshold']['value']), .75)
                for name, attrs in inputs.fields.items():
                    if not attrs.get('value'):
                        continue
                    value = float(attrs['value'])
                    if 'min' in attrs:
                        self.assertGreaterEqual(value, float(attrs['min']), name)
                    if 'max' in attrs:
                        self.assertLessEqual(value, float(attrs['max']), name)

    def test_llm_keeps_its_own_saved_threshold(self):
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = []
            form = StructuredRuleForm(instance=CategoryRule(kind='llm', config={'min_confidence': .42}))
        self.assertEqual(form['llm_threshold'].value(), .42)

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
        model = SimpleNamespace(name='Imported RuBERT', engine='rubert',
                                artifact_sha256='a' * 64, category_id='cat', active=True,
                                metrics={'artifact_sha256': 'a' * 64})
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [model]
            form = StructuredRuleForm(category_id='cat')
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