"""Synthetic multi-task contracts; no private data or pretrained weights."""
import copy
import io
import json
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.template.loader import render_to_string

from app.ml_message_windows import processing_options
from app.ml_multitask import decode_spans
from app.ml_multitask_runtime import validate_metadata
from app.trainer_package import validate_model
from policy_engine.evidence_presentation import span_parts, highlighted_body


def metadata():
    processing = processing_options({'max_length': 512, 'window_overlap': 128})
    manifest = {'engine': 'rubert-multitask', 'format': 1, 'category': 'synthetic', 'text_processing': processing}
    config = {'model_type': 'bert', 'max_position_embeddings': 512, 'mice_text_processing': processing,
        'mice_multitask': {'version': 1, 'category': 'synthetic', 'threshold': .2,
            'bio_labels': ['O', 'B-THREAT', 'I-THREAT'], 'sequence_labels': ['SAFE', 'THREAT'],
            'offsets': 'python_unicode_start_inclusive_end_exclusive', 'token_overlap_aggregation': 'mean_logits'}}
    return manifest, config


class MultiTaskContracts(SimpleTestCase):
    def test_metadata_rejects_all_incompatible_fields(self):
        manifest, config = metadata()
        validate_metadata(manifest, config)
        for key, value in [('version', 2), ('category', 'other'), ('bio_labels', ['O']),
                           ('sequence_labels', ['THREAT', 'SAFE']), ('threshold', float('nan')),
                           ('threshold', 2), ('offsets', 'utf16'), ('token_overlap_aggregation', 'max')]:
            broken = copy.deepcopy(config)
            broken['mice_multitask'][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_metadata(manifest, broken)
        broken = copy.deepcopy(config)
        broken['mice_text_processing']['window_overlap'] = 512
        with self.assertRaises(ValueError):
            validate_metadata(manifest, broken)

    def test_unicode_html_and_source_integrity(self):
        text = '😀 <script>угроза</script> конец'
        spans = decode_spans(text, [(0, 1), (10, 16)], [0, 1])
        self.assertEqual(spans, [{'start': 10, 'end': 16, 'text': 'угроза'}])
        parts = span_parts(text, spans)
        self.assertEqual(''.join(p['text'] for p in parts), text)
        self.assertEqual([p['text'] for p in parts if p['marked']], ['угроза'])
        html = render_to_string('records/model_trial.html', {'form': '', 'job': SimpleNamespace(
            output={'results': [{'document_id': 'body', 'filename': '', 'parts': parts,
                                 'predictions': [{'threat_spans': spans}]}]})})
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>угроза', html)
        finding = {'document_id': 'body', 'source': 'custom-ml', 'span_source_text': text, 'threat_spans': spans}
        self.assertTrue(any(p['marked'] for p in highlighted_body(text, {'findings': [finding]})))
        self.assertFalse(any(p['marked'] for p in highlighted_body(text + 'x', {'findings': [finding]})))

    def test_policy_runtime_never_automatically_loads_experimental_model(self):
        from app.ml_runtime import infer_models
        model = SimpleNamespace(id='test', engine='rubert-multitask', category_id='synthetic',
            metrics={'development_only': True}, artifact=b'never loaded', active=True, eligible=True)
        with patch('app.ml_engines.infer_binary') as infer:
            predictions, errors = infer_models([model], 'example')
        self.assertEqual(predictions, [])
        self.assertFalse(errors)
        infer.assert_not_called()

    def test_explicit_rule_consent_and_threshold(self):
        import hashlib
        from app.ml_runtime import infer_models
        model = SimpleNamespace(id='test', engine='rubert-multitask', category_id='synthetic',
            metrics={'development_only': True, 'threshold': .2}, artifact=b'synthetic', active=False, eligible=False)
        rule = {'id': 'r', 'kind': 'ml', 'config': {'model_sha256': hashlib.sha256(model.artifact).hexdigest(),
            'min_confidence': .4, 'allow_experimental': True}}
        with patch('app.ml_engines.infer_binary', return_value={'category': 'synthetic', 'confidence': .5, 'threshold': .2}):
            predictions, errors = infer_models([model], 'example', rules=[rule])
        self.assertFalse(errors)
        self.assertTrue(predictions[0]['experimental'])
        self.assertTrue(predictions[0]['matched'])
        self.assertEqual(predictions[0]['threshold'], .4)
        rule['config'].pop('allow_experimental')
        with patch('app.ml_engines.infer_binary') as infer:
            predictions, errors = infer_models([model], 'example', rules=[rule])
        self.assertFalse(predictions)
        self.assertTrue(errors)
        infer.assert_not_called()

    def test_package_gate_cannot_be_promoted(self):
        meta = {'engine': 'rubert-multitask', 'category_id': 'synthetic', 'categories': ['synthetic'],
            'metrics': {'labels': ['synthetic'], 'threshold': .2, 'development_only': True},
            'thresholds': [.2], 'eligible': False, 'versions': {}}
        validate_model(meta)
        with self.assertRaises(ValueError):
            validate_model({**meta, 'eligible': True})

    def test_unsafe_archives_fail_before_loading(self):
        from app.ml_engines import _load_binary
        for name in ['../bad', 'model/../bad', 'model\\bad', '/model/bad', 'manifest.json.bad']:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, 'w') as archive:
                archive.writestr('manifest.json', '{}')
                archive.writestr(name, 'bad')
            with self.subTest(name=name), self.assertRaises(ValueError):
                _load_binary(stream.getvalue())

    def test_positive_without_spans_and_resource_limits(self):
        from app.ml_multitask_runtime import infer
        with patch('app.ml_multitask_model.predict_rows', return_value=([.9], [], [{'windows': [{}]}], [[]])):
            result = infer(None, None, '😀 ordinary', 'synthetic', .2)
        self.assertTrue(result['matched'])
        self.assertEqual(result['threat_spans'], [])
        with self.assertRaisesRegex(ValueError, 'Incomplete'):
            infer(None, None, 'x' * 250001, 'synthetic', .2)

    def test_strict_weights_reject_missing_and_incompatible_heads(self):
        from safetensors.torch import save_file
        from transformers import BertConfig, BertTokenizerFast
        from app.ml_multitask_model import MultiTaskRuBERT
        from app.ml_multitask_runtime import load
        manifest, config = metadata()
        config.update(hidden_size=12, intermediate_size=24, num_hidden_layers=1,
                      num_attention_heads=2, vocab_size=10, hidden_dropout_prob=0.)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder/'vocab.txt').write_text('[PAD]\n[UNK]\n[CLS]\n[SEP]\n[MASK]\none\ntwo\nthree\nfour\nfive\n')
            tokenizer = BertTokenizerFast(vocab_file=str(folder/'vocab.txt'), model_max_length=512)
            tokenizer.save_pretrained(tmp)
            model = MultiTaskRuBERT(BertConfig.from_dict(config))
            (folder/'config.json').write_text(json.dumps(config))
            weights = model.state_dict()
            save_file(weights, str(folder/'model.safetensors'))
            load(tmp, manifest)
            for key in ['sequence_classifier.weight', 'token_classifier.weight', 'bert.pooler.dense.bias']:
                broken = {k:v for k,v in weights.items() if k != key}
                save_file(broken, str(folder/'model.safetensors'))
                with self.subTest(key=key), self.assertRaises(RuntimeError):
                    load(tmp, manifest)
            broken = dict(weights)
            broken['token_classifier.weight'] = weights['token_classifier.weight'][:2]
            save_file(broken, str(folder/'model.safetensors'))
            with self.assertRaises(RuntimeError):
                load(tmp, manifest)

    def test_multitask_can_lead_or_confirm_existing_priority_groups(self):
        from pipeline.test_grouped_detection import GroupedDetectionTests
        from pipeline.grouped_detection import analyze
        helper = GroupedDetectionTests()
        model = SimpleNamespace(engine='rubert-multitask', name='C2', id='c2')
        for leader, supporter in [('m', 'h'), ('h', 'm')]:
            group = helper.group(leader=leader, supporter=supporter, llm=False)
            config = helper.config(group)
            rule = next(r for r in config['groups'][0]['rules'] if r['id'] == 'm')
            rule['config'] = {'model_sha256': 'a'*64, 'allow_experimental': True}
            text = '😀 harmless words ' * 500
            with patch('pipeline.grouped_detection.ml_models', return_value={'a'*64: model}), patch(
                    'pipeline.grouped_detection.local_prediction', return_value={'confidence': .95, 'threshold': .2}) as predict:
                result = analyze([('body', '', text)], config)
            self.assertTrue(result['findings'])
            self.assertEqual(predict.call_count, 2)
            self.assertTrue(all(call.args[1] == text for call in predict.call_args_list))


class MultiTaskDatabaseTests(TestCase):
    def setUp(self):
        from identity.models import User
        from records.models import MLModel
        self.actor = User.objects.create_user('multitask-admin', role='admin', originals=True)
        self.model = MLModel.objects.create(name='Synthetic C2', engine='rubert-multitask',
            artifact=b'synthetic', metrics={'development_only': True}, active=False, eligible=False)
        self.client.force_login(self.actor)
        session = self.client.session
        session['mice_access_version'] = self.actor.access_version
        session.save()

    def test_save_and_publish_cannot_activate(self):
        from records.model_management import model_action
        for action in ['publish', 'rollback']:
            with self.assertRaises(ValueError):
                model_action(self.actor, self.model.pk, action)
        self.model.active = True
        with self.assertRaises(ValueError):
            self.model.save(update_fields=['active'])

    def test_trial_queue_is_not_production_and_requires_originals(self):
        from pipeline.models import WorkItem
        url = f'/models/{self.model.pk}/trial/'
        self.assertContains(self.client.get(url), 'Только ручная диагностика')
        self.assertEqual(self.client.post(url, {'text': '😀 synthetic text'}).status_code, 302)
        job = WorkItem.objects.get(kind='neural.infer')
        self.assertTrue(job.payload['model_trial'])
        self.assertNotIn('configuration', job.payload)
        self.actor.originals = False
        self.actor.save()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_rule_form_requires_explicit_experimental_permission(self):
        from records.models import Category, CategoryRule
        from policy_engine.rule_forms import StructuredRuleForm
        category = Category.objects.create(pk='synthetic', name='Synthetic')
        self.model.category = category
        self.model.save(update_fields=['category'])
        data = {'title': 'Experimental', 'kind': 'ml', 'risk': 50, 'priority': 10,
                'model_sha256': self.model.artifact_sha256, 'min_confidence': .3}
        form = StructuredRuleForm(data, instance=CategoryRule(category=category))
        self.assertFalse(form.is_valid())
        data['allow_experimental'] = 'on'
        form = StructuredRuleForm(data, instance=CategoryRule(category=category))
        self.assertTrue(form.is_valid(), form.errors)
        rule = form.save()
        self.assertTrue(rule.config['allow_experimental'])
        self.assertEqual(rule.config['min_confidence'], .3)
        # Revoking consent must not survive the legacy configuration merge.
        data.pop('allow_experimental')
        self.assertFalse(StructuredRuleForm(data, instance=rule).is_valid())
        self.model.refresh_from_db()
        self.assertFalse(self.model.eligible)
        self.assertFalse(self.model.active)

    @override_settings(MICE_INTERNAL_DOMAINS='legacy.example')
    def test_domains_fallback_validation_and_direction(self):
        from pipeline.smtp_config import internal_domains, parse_domains
        from records.models import Setting
        from policy_engine.rules import classify_direction
        self.assertEqual(internal_domains(), 'legacy.example')
        self.assertEqual(parse_domains('@EXAMPLE.org; пример.рф\nexample.org'), 'example.org, xn--e1afmkfd.xn--p1ai')
        Setting.objects.create(pk='smtp_intake', value={'internal_domains': 'example.org'})
        domains = internal_domains()
        for sender, recipients, expected in [('a@external.org', ['b@example.org'], 'INBOUND'),
                ('a@example.org', ['b@external.org'], 'OUTBOUND'),
                ('a@example.org', ['b@sub.example.org'], 'INTERNAL'),
                ('a@example.org', ['b@example.org', 'c@external.org'], 'OUTBOUND'),
                ('bad', ['b@example.org'], 'UNKNOWN')]:
            self.assertEqual(classify_direction(sender, recipients, domains), expected)
        for value in ['https://example.org', 'user@example.org', '*.example.org']:
            with self.assertRaises(ValueError):
                parse_domains(value)