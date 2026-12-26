"""Settings validation, UI controls and safe evidence rendering without a DB."""
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from records.detection_settings import parse


def package():
    return dict(schema='mice-detection-settings', version=1, settings={}, models=[],
        categories=[dict(id='custom-test', name='Test', group_name='Test', description='', mode='custom',
                         active=False, match_mode='any', combination={}, keywords=[])],
        rules=[dict(id='rule', category_id='custom-test', kind='keywords', title='Rule',
                    enabled=True, risk=50, priority=100, config={'phrases': ['secret']})])


class DetectionSettingsTests(SimpleTestCase):
    def test_settings_roundtrip(self):
        pack = package()
        self.assertEqual(parse(json.dumps(pack)), pack)

    def test_multitask_publication_and_threshold_roundtrip(self):
        pack = package()
        sha = 'a' * 64
        pack['models'] = [dict(sha256=sha, engine='rubert-multitask', category_id='custom-test',
                               labels=['custom-test'], format=1, versions={})]
        pack['rules'][0].update(kind='ml', config={'model_sha256': sha, 'min_confidence': .7})
        self.assertEqual(parse(json.dumps(pack)), pack)

    def test_invalid_version_duplicates_conflicts_and_nan(self):
        packs = []
        for mutate in [lambda p: p.update(version=2), lambda p: p['rules'].append(deepcopy(p['rules'][0])),
            lambda p: p['settings'].update(integrations={'password': 'forbidden'}),
            lambda p: p['rules'][0]['config'].update(model_sha256='wrong'),
            lambda p: p['categories'][0].update(match_mode='priority'),
            lambda p: p['rules'][0].update(risk=True)]:
            pack = package()
            mutate(pack)
            packs.append(pack)
        for pack in packs:
            with self.assertRaises((ValueError, TypeError)):
                parse(json.dumps(pack))
        with self.assertRaises(ValueError):
            parse('{"schema":1,"schema":2}')
        with self.assertRaises(ValueError):
            parse('{"threshold":NaN}')

    def test_bound_model_context_roundtrip(self):
        pack = package()
        sha = 'a'*64
        pack['models'] = [dict(sha256=sha, engine='setfit', category_id='custom-test', labels=['custom-test'], format=1, versions={'torch': 'fixture'})]
        pack['rules'][0].update(kind='ml', config=dict(model_sha256=sha, min_confidence=.3,
            context=dict(text_mode='paragraph', context_size=2048, overlap=.5, include_subject=True, aggregation='top2_mean')))
        self.assertEqual(parse(json.dumps(pack)), pack)
        pack['models'][0]['labels'] = ['missing']
        with self.assertRaises(ValueError):
            parse(json.dumps(pack))

    def test_form_exposes_model_and_all_context_controls(self):
        from policy_engine.rule_forms import StructuredRuleForm
        from records.models import CategoryRule
        model = SimpleNamespace(name='B6000', pk='one', engine='setfit', eligible=True, category_id='custom-test', artifact_sha256='a'*64, metrics={'artifact_sha256': 'a'*64})
        with patch('policy_engine.rule_forms.Reference.objects') as refs, patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [model]
            form = StructuredRuleForm(instance=CategoryRule(kind='ml', config={'model_sha256': 'a'*64}))
        html = render_to_string('policy_engine/_rule_editor.html', {'rule': form})
        for value in ['model_sha256', 'context_size', '2048', 'include_subject', 'overlap', 'top2_mean', 'paragraph']:
            self.assertIn(value, html)

    def test_evidence_shows_scores_reason_fragments_and_escapes_text(self):
        hit = dict(category='custom-test', rule_id='lead', risk=70, source='custom-ml', confidence=.4,
                   combination={'mode': 'priority', 'reason': 'confirmation_required', 'scores': {'lead': .4}, 'config': {'lower': .3}},
                   model_sha256='a'*64, fragments=[dict(start=2, end=10, tokens=12, score=.4, excerpt='<script>alert(1)</script>')])
        html = render_to_string('records/_evidence.html', {'findings': [hit]})
        self.assertIn('confirmation_required', html)
        self.assertIn('Фрагменты, оценённые моделью ML', html)
        self.assertIn('2–10 · 12 токенов', html)
        self.assertIn('Версия ML-модели', html)
        self.assertIn('a' * 64, html)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)

    def test_context_can_be_explicitly_removed_from_existing_ml_rule(self):
        from policy_engine.rule_forms import StructuredRuleForm
        from records.models import CategoryRule
        instance = CategoryRule(category_id="custom-test", kind='ml', config={'model_sha256': 'a'*64, 'min_confidence': .7,
            'context': {'text_mode': 'windows', 'context_size': 512}})
        with patch('policy_engine.rule_forms.Reference.objects') as refs, patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [SimpleNamespace(
                name="SetFit", engine="setfit", category_id="custom-test", artifact_sha256="a"*64, metrics={"threshold": .7})]
            form = StructuredRuleForm({'kind': 'ml', 'title': 'ML', 'risk': 50, 'priority': 100,
                'enabled': 'on', 'min_confidence': .7, 'model_sha256': 'a'*64}, instance=instance)
            with patch.object(CategoryRule, 'validate_unique'):
                self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config['model_sha256'], 'a'*64)
        self.assertNotIn('context', form.instance.config)
