import hashlib
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from app.categories import _hits
from app.ml_runtime import infer_models
from policy_engine.rule_config import validate_config
from policy_engine.rule_forms import StructuredRuleForm
from records.models import CategoryRule


class MLSelectionTests(SimpleTestCase):
    def model(self, engine='rubert', active=True):
        return SimpleNamespace(id='model', name='Model', engine=engine, category_id='cat' if engine != 'tfidf' else None,
            artifact_sha256=hashlib.sha256(b'trusted-test-artifact').hexdigest(),
            artifact=b'trusted-test-artifact', eligible=True, active=active,
            metrics={'threshold': .4, 'labels': ['cat'], 'thresholds': [.4]})

    def rule(self, cutoff, context=None):
        config = {'model_sha256': hashlib.sha256(self.model().artifact).hexdigest(), 'min_confidence': cutoff}
        if context is not None:
            config['context'] = context
        return {'id': str(cutoff), 'kind': 'ml', 'config': config}

    def test_explicit_and_active_share_scores_with_independent_decisions(self):
        model = self.model()
        with patch('app.ml_engines.infer_binary', return_value={
            'category': 'cat', 'confidence': .6, 'threshold': .4, 'matched': True,
            'fragments': [{'score': .6, 'excerpt': 'evidence'}]}) as infer:
            predictions, errors = infer_models([model], 'body', rules=[self.rule(.5), self.rule(.8)], subject='subject')
        self.assertFalse(errors)
        self.assertEqual(infer.call_count, 1)
        self.assertEqual([p['matched'] for p in predictions], [True, False, True])
        self.assertEqual([p['threshold'] for p in predictions], [.5, .8, .4])
        self.assertEqual(predictions[0]['fragments'][0]['excerpt'], 'evidence')
        predictions[0]['fragments'][0]['excerpt'] = 'changed'
        self.assertEqual(predictions[1]['fragments'][0]['excerpt'], 'evidence')

    def test_different_contexts_subjects_and_documents_do_not_share(self):
        with patch('app.ml_engines.infer_binary', return_value={
            'category': 'cat', 'confidence': .6, 'threshold': .4, 'matched': True}) as infer:
            infer_models([self.model()], 'body', rules=[self.rule(.5, {'text_mode': 'whole'}),
                                                      self.rule(.8, {'text_mode': 'windows'})])
            self.assertEqual(infer.call_count, 3)
            infer_models([self.model()], 'other body', subject='other subject')
            self.assertEqual(infer.call_count, 4)

    def test_global_tfidf_auto_uses_category_threshold_and_legacy_keeps_floor(self):
        with patch('app.ml.infer', return_value=[{'category': 'cat', 'confidence': .6,
                                                'threshold': .4, 'matched': True}]) as infer:
            predictions, errors = infer_models([self.model('tfidf')], 'body', rules=[self.rule(.8)])
        self.assertFalse(errors)
        self.assertEqual(infer.call_count, 1)
        category = SimpleNamespace(id='cat', name='Category')
        def hits(config):
            rule = SimpleNamespace(id='auto', kind='ml', title='ML', risk=50, config=config)
            return _hits(rule, category, '', [], {'cat': predictions})
        self.assertEqual(hits({'model_thresholds': True})[0]['threshold'], .4)
        self.assertFalse(hits({'min_confidence': .7}))
        self.assertEqual(hits({})[0]['threshold_source'], 'model')

    def test_inactive_explicit_model_ignores_quality_gate(self):
        model = self.model(active=False)
        with patch('app.ml_engines.infer_binary', return_value={
            'category': 'cat', 'confidence': .6, 'threshold': .4, 'matched': True}) as infer:
            predictions, errors = infer_models([model], 'body', rules=[self.rule(.5)])
            self.assertEqual(len(predictions), 1)
            self.assertFalse(errors)
            model.eligible = False
            predictions, errors = infer_models([model], 'body', rules=[self.rule(.5)])
            self.assertEqual(len(predictions), 1)
            self.assertFalse(errors)
            self.assertEqual(infer.call_count, 2)

    def form(self, data, instance=None, model=None):
        with patch('policy_engine.rule_forms.Reference.objects') as refs, \
             patch('policy_engine.rule_forms.MLModel.objects') as models:
            refs.order_by.return_value.values_list.return_value = []
            models.defer.return_value.order_by.return_value = [model] if model else []
            return StructuredRuleForm({'title': 'ML', 'kind': 'ml', 'risk': 50, 'priority': 10,
                                       'enabled': 'on', **data}, instance=instance)

    def test_new_auto_form_and_preserved_legacy_threshold(self):
        new = self.form({'model_thresholds': 'on'})
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(new.is_valid(), new.errors)
        self.assertEqual(new.instance.config, {'model_thresholds': True, 'exclude_phrases': []})
        existing = CategoryRule(id='existing', kind='ml', config={'min_confidence': .85})
        legacy = self.form({'min_confidence': .85}, existing)
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(legacy.is_valid(), legacy.errors)
        self.assertEqual(legacy.instance.config['min_confidence'], .85)
        switched = self.form({'model_thresholds': 'on'}, existing)
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(switched.is_valid(), switched.errors)
        self.assertNotIn('min_confidence', switched.instance.config)

    def test_explicit_form_defaults_to_model_threshold_ignoring_gate(self):
        model = self.model(active=False)
        sha = hashlib.sha256(model.artifact).hexdigest()
        form = self.form({'model_sha256': sha, 'model_thresholds': 'on'}, CategoryRule(category_id='cat', kind='ml'), model)
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(form.instance.config['model_thresholds'])
        self.assertNotIn('min_confidence', form.instance.config)
        model.eligible = False
        form = self.form({'model_sha256': sha, 'model_thresholds': 'on'}, CategoryRule(category_id='cat', kind='ml'), model)
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(form.is_valid(), form.errors)

    def test_legacy_config_defaults_remain_unchanged(self):
        self.assertTrue(validate_config('ml', {})['model_thresholds'])
        self.assertNotIn('min_confidence', validate_config('ml', {'model_thresholds': True}))

    def test_bound_model_inherits_actual_threshold_and_provenance(self):
        model = self.model()
        rule = self.rule(.7)
        rule['config'].update(model_thresholds=True)
        with patch('app.ml_engines.infer_binary', return_value={
                'category': 'cat', 'confidence': .6, 'threshold': .4, 'matched': True}):
            predictions, errors = infer_models([model], 'body', rules=[rule])
        self.assertFalse(errors)
        self.assertEqual(predictions[0]['threshold'], .4)
        self.assertEqual(predictions[0]['threshold_source'], 'model')
        hit = _hits(SimpleNamespace(id=rule['id'], kind='ml', title='ML', risk=50, config=rule['config']),
                    SimpleNamespace(id='cat', name='Category'), '', [], {'cat': predictions})[0]
        self.assertEqual(hit['threshold'], .4)
        self.assertEqual(hit['threshold_source'], 'model')

    def test_override_below_model_cutoff_is_not_gated_twice(self):
        rule = SimpleNamespace(id='auto', kind='ml', title='ML', risk=50, config={'min_confidence': .2})
        hits = _hits(rule, SimpleNamespace(id='cat', name='Category'), '', [],
                     {'cat': [{'confidence': .3, 'threshold': .4, 'matched': False}]})
        self.assertEqual(hits[0]['threshold'], .2)
        self.assertEqual(hits[0]['threshold_source'], 'rule')

    def test_blank_override_requires_explicit_value(self):
        self.assertFalse(self.form({}).is_valid())

    def test_empty_document_does_not_infer_from_subject(self):
        with patch('app.ml_engines.infer_binary') as infer:
            self.assertEqual(infer_models([self.model()], ' \n ', rules=[self.rule(.7)], subject='nonempty'), ([], []))
        infer.assert_not_called()

    def test_nonempty_context_errors_are_not_suppressed(self):
        with patch('app.ml_engines.infer_binary', side_effect=ValueError('bad context')):
            predictions, errors = infer_models([self.model()], 'nonempty', rules=[self.rule(.7)])
        self.assertFalse(predictions)
        self.assertTrue(all(e['error'] == 'ValueError' for e in errors))

    def test_explicit_inherited_form_renders_threshold_source(self):
        from django.template.loader import render_to_string
        model = self.model()
        sha = hashlib.sha256(model.artifact).hexdigest()
        form = self.form({'model_sha256': sha, 'model_thresholds': 'on'},
                         CategoryRule(category_id='cat', kind='ml'), model)
        html = render_to_string('policy_engine/_rule_editor.html', {'rule': form})
        self.assertIn('Наследовать порог обученной модели', html)
        self.assertIn('Источник: Модель', html)
        self.assertIn('data-ml-effective-threshold', html)

    def test_legacy_override_retains_only_its_cutoff(self):
        self.assertEqual(validate_config('ml', {'min_confidence': .7})['min_confidence'], .7)
        config = validate_config('ml', {'model_sha256': 'a'*64, 'model_thresholds': True, 'min_confidence': .7})
        self.assertTrue(config['model_thresholds'])
        self.assertNotIn('min_confidence', config)