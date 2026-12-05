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
        self.assertFalse(hits({}))

    def test_inactive_eligible_explicit_and_quality_gate(self):
        model = self.model(active=False)
        with patch('app.ml_engines.infer_binary', return_value={
            'category': 'cat', 'confidence': .6, 'threshold': .4, 'matched': True}) as infer:
            predictions, errors = infer_models([model], 'body', rules=[self.rule(.5)])
            self.assertEqual(len(predictions), 1)
            self.assertFalse(errors)
            model.eligible = False
            predictions, errors = infer_models([model], 'body', rules=[self.rule(.5)])
            self.assertFalse(predictions)
            self.assertEqual(errors[0]['rule_id'], '0.5')
            self.assertEqual(infer.call_count, 1)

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

    def test_explicit_form_defaults_to_model_threshold_and_rejects_bad_gate(self):
        model = self.model(active=False)
        sha = hashlib.sha256(model.artifact).hexdigest()
        form = self.form({'model_sha256': sha}, model=model)
        with patch.object(CategoryRule, 'validate_unique'):
            self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config['min_confidence'], .4)
        model.eligible = False
        self.assertFalse(self.form({'model_sha256': sha}, model=model).is_valid())

    def test_legacy_config_defaults_remain_unchanged(self):
        self.assertEqual(validate_config('ml', {})['min_confidence'], .7)
        self.assertNotIn('min_confidence', validate_config('ml', {'model_thresholds': True}))