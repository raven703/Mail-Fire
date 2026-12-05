"""Real PostgreSQL managed-upgrade tests; no model fitting or deserialization."""
import copy
import hashlib
import importlib
import json
import tempfile
from pathlib import Path

from django.conf import settings
from django.test import TestCase

from policy_engine.models import PolicyRevision
from policy_engine.ru3 import candidate, upgrade
from policy_engine.ru4 import MARKER, identity
from records.detection_settings import apply_settings, export_settings, parse
from records.models import Audit, Category, CategoryRule, MLModel, Policy, Setting


def package():
    """Small fake models bound by real checksums, full native RU4 rules/policies."""
    from uuid import NAMESPACE_URL, uuid5
    source = json.loads((settings.BASE_DIR/'config/rulepacks/ru4_candidate.json').read_text())
    categories, rules, policies, models = [], [], [], []
    for cat in source['categories']:
        categories.append({k: cat[k] for k in ('id', 'name', 'group_name', 'description', 'active', 'match_mode')} |
                          dict(mode='custom', combination={}, keywords=[]))
        for index, rule in enumerate(cat['rules']):
            fields = {'kind', 'title', 'risk', 'priority', 'enabled'}
            rules.append(dict(id=str(uuid5(NAMESPACE_URL, 'mice-ru4/'+cat['id']+'/'+str(index))),
                category_id=cat['id'], **{k: rule[k] for k in fields},
                config={k: v for k, v in rule.items() if k not in fields}))
    from policy_engine.ru3 import canonical_conditions
    from policy_engine.rulepacks import CONDITIONS
    for p in source['policies']:
        policies.append(dict(id=identity('mice-ru4-policy/'+p['name']), name=p['name'], enabled=True,
                             shadow=False, archived=False, priority=p['priority'],
                             conditions=canonical_conditions({k: p[k] for k in CONDITIONS if k in p})))
    return dict(schema='mice-detection-settings', version=2, categories=categories, rules=rules,
        policies=policies, models=models, settings={'detectors': {'ml': True}},
        managed_pack=dict(name='RU4', version=2,
            source_sha256=hashlib.sha256((settings.BASE_DIR/'config/rulepacks/ru4_candidate.json').read_bytes()).hexdigest(),
            provenance={'test': 'no fitting'}))


class RU4UpgradeTests(TestCase):
    def setUp(self):
        builtin = importlib.import_module('records.migrations.0004_seed_system_categories').BUILTIN
        for pk, name, group in builtin:
            Category.objects.get_or_create(pk=pk, defaults=dict(name=name, group_name=group,
                mode='label' if pk == 'NORMAL' else 'builtin'))
        self.pack = parse(json.dumps(package()))

    def test_fresh_atomic_roundtrip_policies_and_idempotency(self):
        report = apply_settings(self.pack, 'test', overwrite=True)
        self.assertEqual(report['categories'], 12)
        self.assertEqual(Policy.objects.filter(enabled=True, shadow=False).count(), 8)
        self.assertEqual(Policy.objects.get(name='Коммерческая тайна').conditions['min_risk'], 60)
        self.assertNotIn('RU_PHONE', Policy.objects.get(name='Персональные данные').conditions['categories'])
        count, revisions, audits = CategoryRule.objects.count(), PolicyRevision.objects.count(), Audit.objects.count()
        self.assertTrue(apply_settings(self.pack, 'test', overwrite=True)['already_applied'])
        self.assertEqual((CategoryRule.objects.count(), PolicyRevision.objects.count(), Audit.objects.count()),
                         (count, revisions, audits))
        exported = parse(json.dumps(export_settings()))
        self.assertEqual(len(exported['policies']), 8)
        self.assertEqual(exported['version'], 2)

    def test_ru3_calibrated_and_legacy_rules_archived_user_rule_preserved(self):
        with tempfile.TemporaryDirectory() as backup:
            upgrade(backup_dir=backup, apply=True)
        _, specs, _ = candidate()
        category = Category.objects.get(pk='pack-ru2-internal-docs')
        independent = CategoryRule.objects.create(category=category, kind='keywords', config={'phrases': ['мой секрет']})
        legacy = CategoryRule.objects.create(pk=identity(f'mice:ru3:{category.pk}:0'),
            category=category, kind='keywords', config={'phrases': ['legacy']})
        Setting.objects.update_or_create(pk='normalizer', defaults={'value': {'enabled': False, 'level': 'custom'}})
        prior_policy_ids = set(Policy.objects.values_list('pk', flat=True))
        report = apply_settings(self.pack, 'test', overwrite=True)
        self.assertEqual(report['retired_ru3_rules'], len(specs)+1)
        self.assertTrue(CategoryRule.objects.filter(pk=independent.pk, enabled=True).exists())
        self.assertTrue(CategoryRule.all_objects.get(pk=legacy.pk).deleted_at)
        self.assertEqual(set(Policy.objects.values_list('pk', flat=True)), prior_policy_ids)
        self.assertEqual(Setting.objects.get(pk='normalizer').value['level'], 'custom')
        with tempfile.TemporaryDirectory() as backup, self.assertRaisesMessage(ValueError, 'RU4'):
            upgrade(backup_dir=backup, apply=True)

    def test_staging_is_inactive_and_no_policies_or_gates(self):
        apply_settings(self.pack, 'test', stage_categories=True)
        self.assertEqual(Category.objects.filter(mode='custom', active=False).count(), 12)
        self.assertFalse(Policy.objects.exists())
        self.assertFalse(Setting.objects.filter(pk=MARKER).exists())
        self.assertFalse(Setting.objects.filter(pk='detectors').exists())

    def test_independent_selected_rule_conflict_rolls_back_without_disabling(self):
        apply_settings(self.pack, 'test', stage_categories=True)
        row = CategoryRule.objects.create(category_id='pack-ru2-pricing', kind='keywords', config={'phrases': ['user']})
        with self.assertRaisesMessage(ValueError, 'Independent enabled rules'):
            apply_settings(self.pack, 'test', overwrite=True)
        self.assertTrue(CategoryRule.objects.get(pk=row.pk).enabled)
        self.assertFalse(Policy.objects.exists())
        self.assertFalse(Setting.objects.filter(pk=MARKER).exists())

    def test_unrelated_policy_and_archived_rules_not_overwritten(self):
        Policy.objects.create(name=self.pack['policies'][0]['name'], conditions={'min_risk': 99})
        with self.assertRaisesMessage(ValueError, 'policy name conflict'):
            apply_settings(self.pack, 'test', overwrite=True)
        self.assertEqual(Category.objects.filter(mode='custom').count(), 0)

    def test_archived_rule_is_not_reactivated_on_changed_package(self):
        apply_settings(self.pack, 'test', overwrite=True)
        from django.utils import timezone
        row = CategoryRule.objects.first()
        row.deleted_at = timezone.now()
        row.enabled = False
        row.save()
        changed = copy.deepcopy(self.pack)
        changed['managed_pack']['provenance']['test'] = 'second version'
        with self.assertRaisesMessage(ValueError, 'historical rule'):
            apply_settings(changed, 'test', overwrite=True)
        self.assertFalse(CategoryRule.objects.filter(pk=row.pk).exists())

    def test_policy_revision_preserves_history_and_unrelated_policy(self):
        apply_settings(self.pack, 'test', overwrite=True)
        other = Policy.objects.create(name='Independent', enabled=False, conditions={'min_risk': 99})
        row = Policy.objects.get(name='Коммерческая тайна')
        before = row.version
        changed = copy.deepcopy(self.pack)
        next(p for p in changed['policies'] if p['name'] == row.name)['priority'] += 1
        apply_settings(changed, 'test', overwrite=True)
        row.refresh_from_db()
        self.assertEqual(row.version, before+1)
        self.assertTrue(PolicyRevision.objects.filter(policy_id=row.pk, version=before).exists())
        other.refresh_from_db()
        self.assertFalse(other.enabled)

    def test_model_import_idempotent_does_not_infer_again(self):
        from unittest.mock import patch

        from records.trainer_import import import_models
        raw = b'unchanged-native-artifact'
        sha = hashlib.sha256(raw).hexdigest()
        meta = dict(engine='rubert', category_id='pack-ru2-pricing', eligible=True, versions={}, id='m5',
                    categories=['pack-ru2-pricing'], artifact='models/m5/model.zip', metrics={})
        Category.objects.create(pk='pack-ru2-pricing', name='Pricing', mode='custom')
        MLModel.objects.create(engine='rubert', category_id=meta['category_id'], eligible=True,
            artifact=raw, metrics={'versions': {}}, name='existing')
        with patch('records.trainer_import.preview', return_value={'models': [meta]}), \
             patch('records.trainer_import.zipfile.ZipFile') as archive, \
             patch('records.trainer_import.infer_models') as inference:
            archive.return_value.__enter__.return_value.read.return_value = raw
            self.assertEqual(import_models(Path('/tmp/nonexistent-rc2.zip'), trusted=True, commit=True, idempotent=True), [])
            inference.assert_not_called()
        self.assertEqual(MLModel.objects.count(), 1)
        self.assertEqual(hashlib.sha256(bytes(MLModel.objects.get().artifact)).hexdigest(), sha)

    def test_both_selected_category_findings_create_real_incidents(self):
        """Native policy worker uses real saved evidence and creates incident rows."""
        from pipeline.services import claim
        from policy_engine.service import evaluate, request_evaluation
        from records.models import Blob, Content, Incident, MailEvent, Message
        apply_settings(self.pack, 'test', overwrite=True)
        for index, category in enumerate(['pack-ru2-financial-plans', 'pack-ru2-pricing']):
            rule = CategoryRule.objects.filter(category_id=category).first()
            finding = dict(category=category, risk=70, source='custom-ml', rule_id=rule.pk,
                           confidence=.99, start=0, end=5, excerpt='план', count=1)
            content = Content.objects.create(normalized_sha=str(index)*64, text='план', analysis={'findings': [finding]})
            blob = Blob.objects.create(sha=str(index+1)*64, data=b'EML', size=3)
            message = Message.objects.create(original_sha_ref=blob, format='eml', content=content,
                subject='Synthetic policy smoke', sender='a@example.invalid', recipients=['b@example.invalid'], status='ANALYZED')
            MailEvent.objects.create(message=message, source='test', source_key='rc2-test-'+category)
            job = request_evaluation(message.pk, 'rc2-test')
            job = claim(job.pk, 'rc2-test')
            evaluate(job)
            incident = Incident.objects.get(message=message)
            self.assertEqual(incident.policy.name, 'Коммерческая тайна')
            self.assertTrue(any(f['category'] == category for f in incident.findings))

    def test_schema_v1_import_remains_supported(self):
        pack = copy.deepcopy(self.pack)
        pack['version'] = 1
        del pack['policies'], pack['managed_pack']
        self.assertEqual(parse(json.dumps(pack)), pack)
        apply_settings(pack, 'test', overwrite=True)
        self.assertFalse(Policy.objects.exists())