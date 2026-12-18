"""Targeted category compatibility, omission and dependency regressions."""
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from pipeline.grouped_detection import analyze, local_prediction, review_needed
from records.analysis_diagnostics import analysis_issues


class CompletenessTests(SimpleTestCase):
    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction')
    def test_priority_omission_preserves_decisions_without_missing_score_review(self, predict, *_):
        from app.check_diagnostics import execution_diagnostics
        for llm in (False, True):
            for leader in ('e', 'm'):
                config = self.config(mode='priority')
                group = config['groups'][0]['category']['combination']['groups'][0]
                group.update(leader=leader, supporter='m' if leader == 'e' else 'e',
                             lower=.5, upper=1., support_threshold=.5,
                             strong_action='incident', llm=llm)
                config['groups'][0]['rules'][1]['config'].update(
                    ml_exclusion_mode='input', exclude_phrases=['marker'])
                with self.subTest(llm=llm, leader=leader):
                    result = analyze([('body', '', 'marker')], config)
                    self.assertFalse(review_needed(result), result)
                    self.assertFalse(any(execution_diagnostics({'grouped_detection': result}).values()))
                    self.assertFalse(result['disputes'])
                    self.assertEqual(bool(result['findings']), not llm)
        predict.assert_not_called()

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction')
    def test_prepared_empty_input_is_benign_for_all_group_modes(self, predict, *_):
        from app.check_diagnostics import execution_diagnostics
        for mode in ('any', 'all', 'priority'):
            config = self.config(mode=mode)
            config['groups'][0]['category']['combination']['groups'][0].update(
                leader='m', supporter='e', lower=.5, upper=.9,
                support_threshold=.5, strong_action='incident', llm=True)
            with self.subTest(mode=mode):
                result = analyze([('body', '', 'https://example.org/tracking')], config)
                self.assertFalse(review_needed(result), result)
                self.assertFalse(any(execution_diagnostics({'grouped_detection': result}).values()))
                self.assertFalse(result['findings'])
                self.assertFalse(result['disputes'])
        predict.assert_not_called()

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    def test_real_failures_survive_benign_omissions_in_every_mode(self, *_):
        from app.check_diagnostics import execution_diagnostics
        for mode in ('any', 'all', 'priority'):
            config = self.config(mode=mode)
            group = config['groups'][0]['category']['combination']['groups'][0]
            group.update(leader='m', supporter='e', lower=.5, upper=.9,
                         support_threshold=.5, strong_action='incident', llm=False)
            with self.subTest(mode=mode), patch('pipeline.grouped_detection.local_prediction',
                    return_value={'coverage': 'incomplete', 'reason_code': 'inference_error', 'error': 'ML failure'}):
                result = analyze([('body', '', 'marker present')], config)
                self.assertTrue(review_needed(result))
                self.assertIn('inference_error', execution_diagnostics({'grouped_detection': result})['errors'])
            group['scope'] = 'window'
            with self.subTest(mode=mode, failure='ocr'), patch('pipeline.grouped_detection.filter_ocr_text',
                    return_value=('', {'reason': 'ocr_failed', 'accepted': 0, 'skipped': 0})):
                result = analyze([('scan', 'scan.png', '')], config)
                self.assertTrue(review_needed(result))
                self.assertIn('ocr_failed', execution_diagnostics({'grouped_detection': result})['errors'])

    @patch('pipeline.grouped_detection.ml_models', return_value={})
    def test_regex_parser_pressure_propagates_instead_of_partial_results(self, _models):
        from pipeline.parser_errors import ParserUnavailable
        config = self.config()
        config['groups'][0]['rules'][0].update(kind='regex', config={'pattern': 'marker'})
        for reason in ('busy', 'queue_full', 'transport'):
            with self.subTest(reason=reason), patch('pipeline.grouped_detection.call',
                    side_effect=ParserUnavailable('regex', 'parser', reason)):
                with self.assertRaises(ParserUnavailable):
                    analyze([('body', '', 'marker present')], config)

    def config(self, mode='any', role=None, disabled=False, bound=False):
        ml = {'model_sha256': 'missing'} if bound else {}
        if role:
            ml['evidence_role'] = role
        rules = [dict(id='e', title='Exact', kind='keywords', risk=50,
                      config={'phrases': ['marker']}),
                 dict(id='m', title='ML', kind='ml', risk=50, config=ml)]
        return {'settings': {'detectors': {'ml': not disabled}}, 'groups': [{
            'category': {'id': 'test', 'name': 'Test', 'base_risk': 50,
                         'combination': {'groups': [dict(title='Detection', role='neural',
                             mode=mode, scope='document', rules=['e', 'm'])]}}, 'rules': rules}]}

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    def test_optional_absence_disabled_and_required(self, *_):
        for disabled in (False, True):
            for text in ('marker present', 'nothing found'):
                result = analyze([('body', '', text)], self.config(disabled=disabled))
                self.assertFalse(review_needed(result), result)
                self.assertFalse(analysis_issues({'grouped_detection': result}))
            for config in (self.config(mode='all', disabled=disabled),
                           self.config(role='required', disabled=disabled),
                           self.config(bound=True, disabled=disabled)):
                self.assertTrue(review_needed(analyze([('body', '', 'marker present')], config)))

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    def test_unsupported_class_never_runs_inference(self, *_):
        import pickle
        artifact = {'labels':['other'], 'thresholds':[.5], 'pipeline': SimpleNamespace(
            named_steps={'classifier':SimpleNamespace(estimators_=[None])})}
        model = SimpleNamespace(engine='tfidf', category_id=None, active=True,
                                metrics={'labels':['test']}, artifact=pickle.dumps(artifact))
        rule = SimpleNamespace(kind='ml', config={}, id='m')
        with patch('app.ml_runtime.infer_models') as infer:
            prediction = local_prediction(rule, 'text', SimpleNamespace(id='test'), {'sha': model}, {})
        infer.assert_not_called()
        self.assertEqual(prediction['coverage'], 'not_applicable')

    def test_parser_failure_keeps_dependency_reason(self):
        from pipeline.parser_errors import ParserUnavailable, ParserRejected
        from pipeline.visual_detection import failure
        for cls, reason in ((ParserUnavailable, 'timeout'), (ParserUnavailable, 'transport'),
                            (ParserUnavailable, 'unavailable'), (ParserRejected, 'input_rejected')):
            result = failure(cls('visual_pages', 'parser', reason))
            self.assertEqual(result['component'], 'parser')
            self.assertIn('reason=' + reason, result['reason'])

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    def test_assigned_model_execution_failure_remains_incomplete(self, *_):
        import hashlib
        model = SimpleNamespace(id='model', name='Model', engine='rubert', category_id='test',
                                active=True, metrics={'threshold': .5}, artifact=b'trusted')
        sha = hashlib.sha256(model.artifact).hexdigest()
        config = self.config(bound=True)
        config['groups'][0]['rules'][1]['config']['model_sha256'] = sha
        with patch('pipeline.grouped_detection.ml_models', return_value={sha:model}), \
             patch('app.ml_runtime.infer_models', return_value=([], [{'error':'RuntimeError'}])):
            result = analyze([('body', '', 'marker present')], config)
        self.assertTrue(review_needed(result))
        self.assertTrue(analysis_issues({'grouped_detection':result}))

    def test_native_text_does_not_require_ocr(self):
        from app.ocr_evidence import filter_ocr_text
        text, quality = filter_ocr_text('Extractable native text', {'ocr_state':'not_required'}, 'file.pdf')
        self.assertEqual(text, 'Extractable native text')
        self.assertIsNone(quality)

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    def test_inapplicable_office_macro_and_visual_body(self, *_):
        config = self.config()
        config['groups'][0]['rules'][1].update(kind='native', config={'detector': 'OFFICE_MACRO'})
        result = analyze([('body', '', 'marker present'), ('pdf', 'sample.pdf', 'native text')], config)
        self.assertFalse(review_needed(result), result)
        self.assertTrue(all(w['rules'][1]['check_status'] == 'not_applicable'
                            for s in result['trace'] for w in s['windows']))

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction')
    def test_configured_full_exclusion_is_not_failed_analysis(self, predict, *_):
        from app.check_diagnostics import execution_diagnostics
        for mode in ('any', 'all'):
            with self.subTest(mode=mode):
                config = self.config(mode=mode)
                config['groups'][0]['rules'][1]['config'].update(
                    ml_exclusion_mode='input', exclude_phrases=['marker'])
                result = analyze([('body', '', 'marker')], config)
                self.assertFalse(review_needed(result), result)
                self.assertFalse(any(execution_diagnostics({'grouped_detection': result}).values()))
                rows = [r for s in result['trace'] for w in s['windows'] for r in w.get('rules', [])
                        if r['id'] == 'm']
                self.assertEqual(rows[0]['reason_code'], 'ml_excluded_text')
                self.assertTrue(rows[0]['optional_omission'])
                self.assertEqual(bool(result['findings']), mode == 'any')
        predict.assert_not_called()

    @patch('pipeline.grouped_detection.enabled', return_value=True)
    @patch('pipeline.grouped_detection.ml_models', return_value={})
    @patch('pipeline.grouped_detection.local_prediction')
    def test_empty_prepared_input_is_not_an_exclusion_or_failure(self, predict, *_):
        from app.check_diagnostics import execution_diagnostics
        config = self.config()
        result = analyze([('body', '', 'https://example.org/tracking')], config)
        self.assertFalse(review_needed(result), result)
        self.assertFalse(any(execution_diagnostics({'grouped_detection': result}).values()))
        rows = [r for s in result['trace'] for w in s['windows'] for r in w.get('rules', []) if r['id'] == 'm']
        self.assertEqual(rows[0]['reason_code'], 'no_text')
        predict.assert_not_called()
