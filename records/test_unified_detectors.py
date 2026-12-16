from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.template.loader import get_template
from django.test import TestCase

from app.native_rules import matches
from pipeline.evidence import configuration
from pipeline.grouped_detection import analyze
from records.models import Category, CategoryRule, Reference


class UnifiedDetectorTests(TestCase):
    def setUp(self):
        Category.objects.filter(mode='builtin').update(active=False)
    def category(self, code='CUSTOM_TEST'):
        return Category.objects.create(pk=code, name=code, mode='custom', combination={'groups': [
            {'title': 'Detection', 'role': 'neural', 'scope': 'document', 'mode': 'any', 'rules': []}]})

    def rule(self, category, kind='native', config=None):
        rule = CategoryRule.objects.create(category=category, kind=kind, inherit_risk=False,
            config=config or {'detector': 'EMAIL'}, title='Test')
        category.combination['groups'][0]['rules'].append(rule.pk)
        category.save()
        return rule

    def run_analysis(self, text='a@example.org', references=(), parts=None):
        with patch('pipeline.grouped_detection.ml_models', return_value={}):
            return analyze(parts or [('body', '', text)], configuration(), references)

    def test_native_custom_category_disable_delete_and_flags(self):
        category = self.category()
        rule = self.rule(category)
        self.assertTrue(self.run_analysis()['findings'])
        from records.models import Setting
        Setting.objects.update_or_create(pk='detectors', defaults={'value': {'pii': False}})
        self.assertFalse(self.run_analysis()['findings'])
        Setting.objects.filter(pk='detectors').delete()
        rule.enabled = False
        rule.save()
        self.assertFalse(self.run_analysis()['findings'])
        rule.delete()
        self.assertFalse(self.run_analysis()['findings'])

    def test_native_cache_across_categories(self):
        for code in ('ONE', 'TWO'):
            self.rule(self.category(code))
        from app.native_rules import _raw_matches
        with patch('app.native_rules._raw_matches', wraps=_raw_matches) as raw:
            result = self.run_analysis()
        self.assertEqual(len(result['findings']), 2)
        self.assertEqual(raw.call_count, 1)

    def test_context_roles_and_scopes_do_not_create_findings(self):
        category = self.category()
        self.rule(category)
        context = self.rule(category, 'keywords', {'phrases': ['marker'], 'evidence_role': 'required', 'context_scope': 'attachment'})
        self.assertFalse(self.run_analysis()['findings'])
        self.assertTrue(self.run_analysis('marker a@example.org')['findings'])
        self.assertFalse(self.run_analysis(parts=[('body', '', 'a@example.org'), ('file', 'file.txt', 'marker')])['findings'])
        context.config['context_scope'] = 'message'
        context.save()
        self.assertTrue(self.run_analysis(parts=[('body', '', 'a@example.org'), ('file', 'file.txt', 'marker')])['findings'])
        self.assertFalse(self.run_analysis('marker')['findings'])

    def test_visual_and_required_context_cannot_bypass_and(self):
        category = self.category()
        visual = self.rule(category, 'visual', {'reference_ids': ['sample'], 'min_similarity': .9, 'method': 'vector'})
        self.rule(category, 'keywords', {'phrases': ['marker']})
        category.combination['groups'][0]['mode'] = 'all'
        category.save()
        hit = {'category': 'VISUAL_CANDIDATE', 'source': 'visual-reference', 'reference_id': 'sample',
               'rule_id': 'sample', 'visual_rule_ids': [visual.pk], 'confidence': .95,
               'document_id': 'body', 'start': 0, 'end': 0, 'excerpt': 'image', 'visual': {'page_index': 0, 'box': [0, 0, 1, 1]}}
        self.assertFalse(self.run_analysis('nothing', [hit])['findings'])
        self.assertEqual(len(self.run_analysis('marker', [hit])['findings']), 2)
        hit['confidence'] = .89
        self.assertFalse(self.run_analysis('marker', [hit])['findings'])

    def test_migration_preserves_identity_risk_context_and_idempotency(self):
        category = Category.objects.get(pk='RU_SNILS')
        CategoryRule.objects.filter(category=category).delete()
        category.unified_rules = False
        category.active = True
        category.base_risk = 93
        category.save()
        context = CategoryRule.objects.create(category=category, kind='keywords', config={'phrases': ['СНИЛС'], 'builtin_context': True}, risk=0)
        convert = import_module('records.migrations.0020_unified_detector_rules').convert
        editor = SimpleNamespace(connection=connection)
        convert(apps, editor)
        convert(apps, editor)
        category.refresh_from_db()
        self.assertTrue(category.unified_rules)
        self.assertEqual(category.base_risk, 93)
        self.assertEqual(CategoryRule.objects.filter(category=category, kind='native').count(), 1)
        context.refresh_from_db()
        self.assertEqual(context.config['evidence_role'], 'context')
        result = self.run_analysis('СНИЛС 112-233-445 94')
        self.assertEqual([h['risk'] for h in result['findings'] if h['category'] == category.pk], [40])
        category.override_builtin_risk = True
        category.save()
        result = self.run_analysis('СНИЛС 112-233-445 94')
        self.assertEqual([h['risk'] for h in result['findings'] if h['category'] == category.pk], [93])

    def test_parameters_and_internal_domains(self):
        self.assertEqual(len(matches('a@corp.org b@other.org', {'detector': 'EMAIL', 'email_scope': 'internal'}, internal_domains='corp.org')), 1)
        self.assertEqual(len(matches('7707083894', {'detector': 'INN', 'checksum': False})), 1)
        self.assertFalse(matches('+7 999 123-45-67', {'detector': 'PHONE', 'formats': ['compact']}))
        self.assertFalse(matches('a@example.org', {'detector': 'EMAIL', 'required_context': ['marker']}))

    def test_structured_form_defaults_templates_and_trial(self):
        from policy_engine.rule_forms import StructuredRuleForm
        from policy_engine.group_pages import draft_config
        category = self.category()
        rule = self.rule(category)
        values = {'kind': 'native', 'title': 'Email', 'priority': 100, 'risk': 70, 'enabled': 'on',
                  'detector': 'EMAIL', 'email_scope': 'external', 'evidence_role': 'detection'}
        form = StructuredRuleForm(values, instance=rule)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config['email_scope'], 'external')
        form = StructuredRuleForm({**values, 'reset_native': 'on'}, instance=rule)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config['email_scope'], 'all')
        self.assertEqual(draft_config(category, category.combination['groups'])['groups'][0]['category']['id'], category.pk)
        for name in ('categories.html', '_rule_editor.html', '_category_fields.html', '_category_tabs.html', '_category_description_body.html'):
            get_template('policy_engine/' + name)

    def test_no_implicit_visual_rules(self):
        from pipeline.visual_detection import references
        from records.models import Blob
        blob = Blob.objects.create(sha='f' * 64, data=b'x', size=1)
        ref = Reference.objects.create(name='Sample', text='', blob_sha_ref=blob, fingerprint={'visual_template': {'kind': 'passport_ru', 'enabled': True}})
        self.assertFalse(references({'references': [{'id': ref.pk, 'fingerprint': ref.fingerprint}]}))

    def test_unified_editor_allows_disable_and_remove_native_rule(self):
        from identity.models import User
        from policy_engine.category_pages import CategoryForm, category_rules, save_category
        actor = User.objects.create_user('unified-admin', role='admin')
        category = Category.objects.get(pk='EMAIL')
        category.active = True
        category.save()
        rule = CategoryRule.objects.get(category=category, kind='native')
        data = {'name': category.name, 'group_name': category.group_name, 'active': 'on', 'base_risk': 70,
                'rules-TOTAL_FORMS': 1, 'rules-INITIAL_FORMS': 1, 'rules-0-id': rule.pk,
                'rules-0-kind': 'native', 'rules-0-title': rule.title, 'rules-0-risk': 70,
                'rules-0-priority': 10, 'rules-0-detector': 'EMAIL', 'rules-0-native_risk': 'on'}
        form, rules = CategoryForm(data, instance=category), category_rules(data, category)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(rules.is_valid(), rules.errors)
        save_category(actor, form, rules)
        self.assertFalse(CategoryRule.objects.get(pk=rule.pk).enabled)
        data['rules-0-DELETE'] = 'on'
        form, rules = CategoryForm(data, instance=category), category_rules(data, category)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertTrue(rules.is_valid(), rules.errors)
        save_category(actor, form, rules)
        self.assertFalse(CategoryRule.objects.filter(pk=rule.pk).exists())
        self.assertIsNotNone(CategoryRule.all_objects.get(pk=rule.pk).deleted_at)

    def test_historical_native_risk_recalculation_and_disable(self):
        from app.risk import apply_risks
        category = self.category()
        rule = self.rule(category, config={'detector': 'RU_SNILS', 'native_risk': True})
        hit = self.run_analysis('СНИЛС 112-233-445 94')['findings'][0]
        from policy_engine.risk import risk_snapshot
        self.assertEqual(apply_risks([hit], risk_snapshot())[0]['risk'], 40)
        category.override_builtin_risk = True
        category.base_risk = 93
        category.save()
        updated = apply_risks([hit], risk_snapshot())[0]
        self.assertEqual(updated['risk'], 93)
        category.override_builtin_risk = False
        category.save()
        self.assertEqual(apply_risks([updated], risk_snapshot())[0]['risk'], 40)
        rule.enabled = False
        rule.save()
        self.assertFalse(apply_risks([hit], risk_snapshot()))

    def test_passport_objects_not_collapsed_across_pages(self):
        from app.evidence import evidence_count, unique_findings
        hit = {'category': 'RU_PASSPORT', 'source': 'visual-reference', 'rule_id': 'r',
               'document_id': 'file', 'start': 0, 'end': 0, 'risk': 75, 'excerpt': 'passport',
               'visual': {'page_index': 0, 'box': [0, 0, 1, 1]}}
        second = {**hit, 'visual': {'page_index': 1, 'box': [0, 0, 1, 1]}}
        self.assertEqual(evidence_count([hit, second]), 2)
        self.assertEqual(len(unique_findings([hit, second])), 2)

    def test_parser_does_not_run_explicit_native_detectors_twice(self):
        from app.detection_evidence import analyze as deterministic
        config = configuration()
        with patch('app.detectors.detect', wraps=__import__('app.detectors', fromlist=['detect']).detect) as detect:
            result = deterministic({'text': 'a@example.org', 'configuration': config, 'attachments': []})
        self.assertFalse(result['findings'])
        self.assertIn('EMAIL', detect.call_args.kwargs['disabled'])

    def test_visual_independent_bypass_rejected(self):
        from policy_engine.rule_config import validate_config
        with self.assertRaises(ValueError):
            validate_config('visual', {'reference_ids': ['sample'], 'independent_detection': True})

    def test_existing_active_model_becomes_explicit_without_rebinding(self):
        from records.models import MLModel
        category = Category.objects.get(pk='EMAIL')
        CategoryRule.objects.filter(category=category).delete()
        category.unified_rules = False
        category.save()
        model = MLModel.objects.create(name='Existing model', engine='rubert', category=category,
                                       active=True, metrics={'threshold': .72})
        original_metrics = dict(model.metrics)
        convert = import_module('records.migrations.0020_unified_detector_rules').convert
        convert(apps, SimpleNamespace(connection=connection))
        ml = CategoryRule.objects.get(category=category, kind='ml')
        self.assertEqual(ml.config, {'model_thresholds': True})
        self.assertEqual(ml.risk, 50)
        model.refresh_from_db()
        self.assertTrue(model.active)
        self.assertEqual(model.metrics, original_metrics)

    def test_visual_per_rule_threshold_and_opencv_settings(self):
        from PIL import Image
        from app.visual_vectors import MODEL
        from pipeline.visual_detection import compare_attachment, references
        from records.models import Blob, Message, Attachment, VisualIndex, VisualRegion
        blob = Blob.objects.create(sha='d' * 64, data=b'x', size=1)
        message = Message.objects.create(original_sha_ref=blob, format='EML')
        attachment = Attachment.objects.create(message=message, blob_sha_ref=blob, name='scan.png')
        ref = Reference.objects.create(name='Threshold sample', blob_sha_ref=blob, text='', fingerprint={
            'visual_template': {'kind': 'passport_ru', 'enabled': True, 'method': 'vector', 'threshold': .99}})
        category = self.category()
        low = self.rule(category, 'visual', {'reference_ids': [ref.pk], 'min_similarity': .8, 'method': 'vector'})
        high = self.rule(category, 'visual', {'reference_ids': [ref.pk], 'min_similarity': .95, 'method': 'vector'})
        cv = self.rule(category, 'visual', {'reference_ids': [ref.pk], 'min_similarity': .8, 'method': 'combined', 'min_inliers': 12, 'min_inlier_ratio': .6})
        target = VisualIndex.objects.create(reference=ref, source_sha=blob.sha, model=MODEL, complete=True)
        source = VisualIndex.objects.create(attachment=attachment, source_sha=blob.sha, model=MODEL, complete=True)
        VisualRegion.objects.create(index=target, page=1, page_index=0, box=[0, 0, 1, 1], embedding=[1.] + [0.] * 383)
        VisualRegion.objects.create(index=source, page=1, page_index=0, box=[0, 0, 1, 1], embedding=[.9, (1-.9**2)**.5] + [0.] * 382)
        snapshot = configuration()
        image = Image.new('RGB', (10, 10))
        with patch('pipeline.visual_detection.load_page', return_value=image), \
             patch('pipeline.visual_detection.decode', return_value=image), \
             patch('pipeline.visual_detection.verify', return_value={'confirmed': True, 'inliers': 10, 'inlier_ratio': .5}) as verify:
            hits, errors = compare_attachment(attachment, source, references(snapshot), {ref.pk: target})
        self.assertFalse(errors)
        self.assertEqual(hits[0]['visual_rule_ids'], [low.pk])
        verify.assert_called_once()
        with patch('pipeline.visual_detection.load_page', return_value=image), \
             patch('pipeline.visual_detection.decode', return_value=image), \
             patch('pipeline.visual_detection.verify', return_value={'confirmed': True, 'inliers': 15, 'inlier_ratio': .8}):
            hits, _ = compare_attachment(attachment, source, references(snapshot), {ref.pk: target})
        self.assertEqual(set(hits[0]['visual_rule_ids']), {low.pk, cv.pk})

    def test_visual_trial_is_transient_and_uses_selected_threshold(self):
        import base64
        from PIL import Image
        from identity.models import User
        from records.models import Blob, Message, Attachment
        from pipeline.models import WorkItem
        from pipeline.services import enqueue, claim
        from policy_engine.group_pages import prepare_trial
        blob = Blob.objects.create(sha='e' * 64, data=b'x', size=1)
        ref = Reference.objects.create(name='Visual trial', blob_sha_ref=blob, text='', fingerprint={
            'visual_template': {'kind': 'passport_ru', 'enabled': True, 'method': 'vector', 'threshold': .99}})
        category = self.category()
        visual = self.rule(category, 'visual', {'reference_ids': [ref.pk], 'min_similarity': .8, 'method': 'vector'})
        actor = User.objects.create_user('visual-trial-admin', role='admin')
        trial = {'owner': str(actor.pk), 'category_id': category.pk, 'allow_llm': False}
        job = enqueue('semantic.group_trial', {'configuration': configuration(), 'trial': trial,
            'upload': base64.b64encode(b'trial').decode()}, 'isolated-visual-trial')
        row = {'id': '00000000-0000-0000-0000-000000000001', 'name': 'scan.png', 'mime': 'image/png',
               'text': '', 'status': 'ANALYZED', 'details': {}, 'data': base64.b64encode(b'x').decode()}
        parsed = {'subject': '', 'sender': 'a@corp.org', 'recipients': ['b@corp.org'], 'text': '', 'headers': {}}
        result = {'parsed': parsed, 'attachments': [row], 'text': '\n',
                  'evidence': {'findings': [], 'version': 'trial', 'engine_errors': [], 'skipped_checks': []}}
        image = Image.new('RGB', (10, 10))
        vector = [1.] + [0.] * 383
        with patch('pipeline.parser_client.call', return_value=result), \
             patch('pipeline.visual_detection.page_batches', return_value=iter([{'pages': [
                 {'image': base64.b64encode(b'page').decode(), 'page': 1, 'index': 0, 'part': 'scan.png'}]}])), \
             patch('app.visual_vectors.decode', return_value=image), \
             patch('app.visual_vectors.regions', return_value=[(0, 0, 10, 10)]), \
             patch('app.visual_vectors.embeddings', side_effect=lambda images: iter([vector for _ in images])):
            prepare_trial(claim(job.pk, 'test'))
        following = WorkItem.objects.get(kind='analysis.grouped')
        candidates = following.payload['references']
        self.assertEqual(candidates[0]['visual_rule_ids'], [visual.pk])
        self.assertFalse(Message.objects.exists())
        self.assertFalse(Attachment.objects.exists())