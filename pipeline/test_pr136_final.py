"""Final PR136 regressions: no database, containers or model inference."""
from importlib import import_module
from io import StringIO
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from django.core.management.base import CommandError
from django.test import SimpleTestCase

from app.detection_evidence import analyze as deterministic
from app.document_templates import template_config
from app.evidence import evidence_count, object_count, passport_count_details, unique_findings
from pipeline.grouped_detection import analyze, context_related


MIGRATION = import_module('records.migrations.0020_unified_detector_rules')


class FinalDetectorTests(SimpleTestCase):
    def config(self, code, rules):
        return {'explicit_native_rules': True, 'settings': {}, 'references': [], 'groups': [{
            'category': {'id': code, 'name': code, 'mode': 'builtin', 'unified_rules': True,
                         'base_risk': 75, 'combination': {'groups': [{
                             'title': 'Detection', 'role': 'neural', 'mode': 'any',
                             'scope': 'document', 'rules': [r['id'] for r in rules]}]}},
            'rules': rules}]}

    def rule(self, identifier, kind, config):
        return {'id': identifier, 'kind': kind, 'title': identifier, 'risk': 75, 'config': config}

    def test_templates_keep_category_and_require_explicit_rule(self):
        samples = [('passport_ru', 'RU_PASSPORT', 'ПАСПОРТ РОССИЙСКАЯ ФЕДЕРАЦИЯ ФАМИЛИЯ ДАТА ВЫДАЧИ 12.03.2021'),
                   ('snils_ru', 'RU_SNILS', 'СНИЛС 112-233-445 94'),
                   ('inn_ru', 'INN', 'ИНН 7707083893')]
        for kind, code, text in samples:
            with self.subTest(kind=kind):
                ref = {'id': 'ref', 'text': '', 'fingerprint': {'document_template': template_config(kind)}}
                reference = self.rule('reference', 'reference', {'reference_ids': ['ref'], 'min_similarity': 0., 'native_risk': True})
                config = self.config(code, [reference])
                config['references'] = [ref]
                candidates = deterministic({'text': text, 'configuration': config,
                    'attachments': [{'id': 'file', 'name': 'scan.txt', 'text': text, 'status': 'ANALYZED'}]})['findings']
                self.assertEqual([h['category'] for h in candidates], [code])
                disabled = {**config, 'inactive_categories': [code]}
                self.assertFalse(deterministic({'text': text, 'configuration': disabled,
                    'attachments': [{'id': 'file', 'name': 'scan.txt', 'text': text, 'status': 'ANALYZED'}]})['findings'])
                with patch('pipeline.grouped_detection.ml_models', return_value={}):
                    result = analyze([('file', 'scan.txt', text)], config, candidates)['findings']
                    self.assertEqual([h['category'] for h in result], [code])
                    self.assertFalse(analyze([('file', 'scan.txt', text)], self.config(code, []), candidates)['findings'])
                if code == 'RU_SNILS':
                    self.assertEqual(result[0]['risk'], 40)
                    self.assertEqual(result[0]['verification'], 'suspected')
                    reference['config']['min_similarity'] = .8
                    with patch('pipeline.grouped_detection.ml_models', return_value={}):
                        self.assertFalse(analyze([('file', 'scan.txt', text)], config, candidates)['findings'])

    def test_builtin_native_disable_or_delete_keeps_alternative(self):
        native = self.rule('native', 'native', {'detector': 'EMAIL'})
        alternative = self.rule('alternative', 'keywords', {'phrases': ['marker']})
        for state in ('enabled', 'disabled', 'deleted'):
            rules = [native, alternative] if state == 'enabled' else [alternative]
            config = self.config('EMAIL', rules)
            if state == 'disabled':
                config['groups'][0]['category']['combination']['groups'][0]['rules'].append('native')
            with self.subTest(state=state), patch('pipeline.grouped_detection.ml_models', return_value={}):
                hits = analyze([('body', '', 'a@example.org marker')], config)['findings']
                self.assertEqual({h['rule_id'] for h in hits}, {r['id'] for r in rules})
                if state != 'enabled':
                    self.assertFalse(analyze([('body', '', 'a@example.org')], config)['findings'])

    def test_native_filters_not_bypassed_by_template_candidates(self):
        text = 'СНИЛС 112-233-445 94'
        config = self.config('RU_SNILS', [self.rule('native', 'native', {
            'detector': 'RU_SNILS', 'confirmed_only': True})])
        candidate = {'category': 'RU_SNILS', 'source': 'document-template', 'reference_id': 'ref',
                     'rule_id': 'document-template:ref', 'document_id': 'body', 'start': 0, 'end': 0,
                     'excerpt': 'СНИЛС', 'risk': 40, 'confidence': .8}
        with patch('pipeline.grouped_detection.ml_models', return_value={}):
            self.assertFalse(analyze([('body', '', text)], config, [candidate])['findings'])

    def test_mixed_passports_remain_separate_and_explain_uncertainty(self):
        text = {'category': 'RU_PASSPORT', 'source': 'custom-native', 'rule_id': 'n',
                'document_id': 'file', 'start': 10, 'end': 20, 'excerpt': 'passport', 'risk': 75}
        visual = {**text, 'source': 'visual-reference', 'rule_id': 'v', 'start': 0, 'end': 0,
                  'visual': {'page_index': 0, 'box': [0, 0, .4, .4]}}
        second = {**visual, 'visual': {'page_index': 1, 'box': [0, 0, .4, .4]}}
        for texts in ([text], [text, {**text, 'start': 30, 'end': 40}]):
            hits = unique_findings([*texts, visual, second, {**visual, 'rule_id': 'another-reference'}])
            self.assertEqual(evidence_count(hits), len(texts) + 2)
            self.assertEqual(object_count(hits), 2)
            self.assertTrue(all(h['object_count_uncertain'] for h in hits))
            detail = passport_count_details(hits)[0]
            self.assertEqual((detail['min_objects'], detail['max_objects']), (2, len(texts) + 2))
        unrelated = {**visual, 'document_id': 'other'}
        self.assertFalse(passport_count_details([text, unrelated]))
        from policy_engine.risk import policy_decision
        matched, decision = policy_decision({'id': 'p', 'name': 'Passports', 'conditions': {'min_count': 2},
            'enabled': True, 'archived': False, 'shadow': False}, [text, visual], 'UNKNOWN', '')
        self.assertEqual(decision['finding_count'], 2)
        self.assertEqual(decision['object_count'], 1)
        self.assertFalse(matched)
        self.assertFalse(decision['matched'])
        self.assertTrue(decision['passport_object_counts'][0]['uncertain'])

    def test_passport_min_count_uses_lower_bound_after_filters(self):
        from policy_engine.rules import policy_matches
        from policy_engine.risk import policy_decision
        text = {'category': 'RU_PASSPORT', 'source': 'custom-native', 'rule_id': 'n',
                'document_id': 'file', 'start': 10, 'end': 20, 'excerpt': 'passport', 'risk': 75}
        visual = {**text, 'source': 'visual-reference', 'rule_id': 'v', 'start': 0, 'end': 0,
                  'visual': {'page_index': 0, 'box': [0, 0, .4, .4]}}
        second = {**visual, 'visual': {'page_index': 1, 'box': [0, 0, .4, .4]}}
        cases = [([text, visual], 1, 2),
                 ([text, visual, second], 2, 3),
                 ([text, {**text, 'start': 30, 'end': 40}, visual, second], 2, 4),
                 ([text, {**visual, 'document_id': 'other'}], 2, 2),
                 ([text, visual, {**text, 'category': 'EMAIL', 'document_id': 'other'}], 2, 3),
                 ([text, visual, {**visual, 'rule_id': 'duplicate'}], 1, 2)]
        for hits, lower, evidence in cases:
            with self.subTest(lower=lower, evidence=evidence, hits=len(hits)):
                self.assertEqual(object_count(hits), lower)
                self.assertEqual(evidence_count(hits), evidence)
                for minimum in (lower, lower + 1):
                    conditions = {'min_count': minimum}
                    expected = minimum <= lower
                    self.assertEqual(bool(policy_matches(hits, conditions)), expected)
                    matched, decision = policy_decision({'id': 'p', 'name': 'Passports',
                        'conditions': conditions, 'enabled': True, 'archived': False, 'shadow': False},
                        hits, 'UNKNOWN', '')
                    self.assertEqual(bool(matched), expected)
                    self.assertEqual(decision['object_count'], lower)
                    self.assertEqual(decision['finding_count'], evidence)
        self.assertFalse(policy_matches([text, {**visual, 'risk': 30}], {'min_count': 2, 'min_risk': 50}))
        self.assertFalse(policy_matches([text, visual], {'min_count': 2, 'categories': ['RU_PASSPORT']}))
        self.assertTrue(policy_matches([text, visual, {**text, 'category': 'EMAIL', 'document_id': 'other'}],
            {'min_count': 2, 'categories': ['RU_PASSPORT', 'EMAIL'], 'category_match': 'all'}))

    def test_migrated_context_requires_strict_span_overlap(self):
        primary = {'document_id': 'file', 'start': 10, 'end': 20}
        config = {'context_scope': 'fragment'}
        self.assertTrue(context_related(primary, {**primary, 'start': 15, 'end': 25}, config))
        for start, end in ((20, 25), (30, 40), (0, 10), (0, 0)):
            self.assertFalse(context_related(primary, {**primary, 'start': start, 'end': end}, config))
        native = self.rule('native', 'native', {'detector': 'EMAIL'})
        context = self.rule('context', 'keywords', {'phrases': ['marker'], 'builtin_context': True,
                            'evidence_role': 'context', 'context_scope': 'fragment'})
        with patch('pipeline.grouped_detection.ml_models', return_value={}):
            hits = analyze([('body', '', 'marker unrelated a@example.org')], self.config('EMAIL', [native, context]))['findings']
            self.assertEqual(len(hits), 1)
            self.assertFalse(hits[0].get('context_matches'))
            context['config']['phrases'] = ['a@example.org']
            hits = analyze([('body', '', 'a@example.org')], self.config('EMAIL', [native, context]))['findings']
            self.assertEqual(len(hits[0]['context_matches']), 1)

    def test_migrated_template_risk_survives_validation_and_recalculation(self):
        from app.risk import apply_risks
        from policy_engine.rule_config import validate_config
        config = validate_config('reference', {'reference_ids': ['ref'], 'native_risk': True})
        self.assertTrue(config['native_risk'])
        hit = {'category': 'RU_SNILS', 'rule_id': 'ref-rule', 'source': 'custom-reference',
               'risk': 40, 'original_risk': 40, 'verification': 'suspected'}
        snapshot = {'categories': {'RU_SNILS': {'mode': 'builtin', 'base_risk': 93, 'override_builtin_risk': False}},
                    'rules': {'ref-rule': {'kind': 'reference', 'category_id': 'RU_SNILS', 'active': True,
                                          'inherit_risk': False, 'risk': 75, 'config': config}}}
        self.assertEqual(apply_risks([hit], snapshot)[0]['risk'], 40)
        snapshot['categories']['RU_SNILS']['override_builtin_risk'] = True
        updated = apply_risks([hit], snapshot)[0]
        self.assertEqual(updated['risk'], 93)
        snapshot['categories']['RU_SNILS']['override_builtin_risk'] = False
        self.assertEqual(apply_risks([updated], snapshot)[0]['risk'], 40)
        snapshot['rules']['ref-rule']['active'] = False
        self.assertFalse(apply_risks([hit], snapshot))

    def test_migrated_template_editor_keeps_low_threshold_and_risk_mode(self):
        from policy_engine.rule_forms import StructuredRuleForm
        from records.models import CategoryRule
        rule = CategoryRule(id='template', category_id='RU_SNILS', kind='reference',
            config={'reference_ids': ['ref'], 'min_similarity': 0., 'native_risk': True})
        original = dict(rule.config)
        refs = Mock()
        refs.values_list.return_value = [('ref', 'Sample')]
        refs.__iter__ = Mock(return_value=iter([]))
        values = {'kind': 'reference', 'title': 'Template', 'risk': 75, 'priority': 10,
                  'enabled': 'on', 'reference_ids': ['ref'], 'min_similarity': 0.}
        with patch('policy_engine.rule_forms.Reference.objects.order_by', return_value=refs), \
             patch('policy_engine.rule_forms.MLModel.objects.defer') as models, \
             patch.object(StructuredRuleForm, '_post_clean'):
            models.return_value.order_by.return_value = []
            form = StructuredRuleForm(values, instance=rule)
            self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.instance.config, original)
        self.assertTrue(form.instance.config['native_risk'])
        self.assertEqual(form.instance.config['min_similarity'], 0.)


class MigrationPreflightTests(SimpleTestCase):
    def fixture(self):
        category = NS(pk='RU_SNILS', name='SNILS', base_risk=75, override_builtin_risk=False, save=Mock())
        context = NS(pk='context', config={'builtin_context': True, 'phrases': ['СНИЛС']}, save=Mock())
        models = {name: Mock() for name in ('Category', 'CategoryRule', 'Reference', 'WorkItem', 'MLModel')}
        models['WorkItem'].objects.using.return_value.filter.return_value.exists.return_value = False
        models['Category'].objects.using.return_value.filter.return_value = [category]
        models['CategoryRule'].objects.using.return_value.filter.return_value = [context]
        models['CategoryRule'].objects.using.return_value.create.side_effect = lambda **kw: NS(pk=kw['id'], **kw)
        models['Reference'].objects.using.return_value.all.return_value = [
            NS(pk='ref', name='SNILS template', fingerprint={'document_template': template_config('snils_ru')})]
        models['MLModel'].objects.using.return_value.filter.return_value.filter.return_value.exists.return_value = False
        registry = NS(get_model=lambda app, name: models[name])
        introspection = NS(table_names=lambda: [models['WorkItem']._meta.db_table])
        return registry, NS(connection=NS(alias='default', introspection=introspection)), models, context

    def test_conversion_keeps_overlap_and_adds_classified_reference_rule(self):
        registry, editor, models, context = self.fixture()
        MIGRATION.convert(registry, editor)
        self.assertEqual(context.config['context_scope'], 'fragment')
        self.assertEqual(context.config['evidence_role'], 'context')
        calls = models['CategoryRule'].objects.using.return_value.create.call_args_list
        reference = next(c.kwargs for c in calls if c.kwargs['kind'] == 'reference')
        self.assertEqual(reference['category_id'], 'RU_SNILS')
        self.assertEqual(reference['config'], {'reference_ids': ['ref'], 'min_similarity': 0., 'native_risk': True})

    def test_pending_or_running_analysis_blocks_before_writes(self):
        registry, editor, models, _ = self.fixture()
        work = models['WorkItem'].objects.using.return_value
        work.filter.return_value.exists.return_value = True
        with self.assertRaisesRegex(ValueError, 'semantic.detect'):
            MIGRATION.convert(registry, editor)
        query = work.filter.call_args.kwargs
        self.assertEqual(query['status__in'], ['PENDING', 'RUNNING'])
        for kind in ('semantic.detect', 'analysis.analyze', 'detection.detect', 'llm.grouped', 'policy.evaluate'):
            self.assertIn(kind, query['kind__in'])
        models['Category'].objects.using.assert_not_called()
        models['CategoryRule'].objects.using.assert_not_called()

    def test_preflight_supports_empty_installation(self):
        registry, editor, models, _ = self.fixture()
        editor.connection.introspection.table_names = lambda: []
        MIGRATION.preflight(registry, editor)
        models['WorkItem'].objects.using.assert_not_called()

    def test_command_checks_pending_migration_hook_and_rejects_downgrade(self):
        from pipeline.management.commands.check_update_ready import Command
        executor = Mock()
        executor.loader.disk_migrations = {('records', '0020'): NS(replaces=[])}
        executor.loader.applied_migrations = {}
        executor.migration_plan.return_value = [(MIGRATION.Migration('0020', 'records'), False)]
        with patch('pipeline.management.commands.check_update_ready.MigrationExecutor', return_value=executor), \
             patch.object(MIGRATION, 'preflight', side_effect=ValueError('busy semantic.detect')):
            with self.assertRaisesRegex(CommandError, 'busy semantic.detect'):
                Command(stdout=StringIO()).handle()
        executor.loader.applied_migrations = {('records', 'future'): Mock()}
        with patch('pipeline.management.commands.check_update_ready.MigrationExecutor', return_value=executor):
            with self.assertRaisesRegex(CommandError, 'Unknown applied migrations'):
                Command(stdout=StringIO()).handle()
        executor.loader.applied_migrations = {}
        executor.migration_plan.return_value = [(MIGRATION.Migration('0020', 'records'), True)]
        with patch('pipeline.management.commands.check_update_ready.MigrationExecutor', return_value=executor):
            with self.assertRaisesRegex(CommandError, 'Backward migrations'):
                Command(stdout=StringIO()).handle()