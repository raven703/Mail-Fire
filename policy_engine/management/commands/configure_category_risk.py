"""Explicit, audited setup profile; never runs as an implicit data migration."""
import json

from django.core.management.base import BaseCommand
from django.db import transaction

from policy_engine.catalog_service import revision
from records.models import Audit, Category, CategoryRule, Policy


RISKS = {
    'pack-ru2-explosive-threat': 95, 'pack-ru2-violence-threat': 95,
    'pack-ru2-extortion': 85, 'pack-ru2-sabotage': 90,
    'MALWARE': 95, 'YARA': 95, 'OFFICE_MACRO': 95, 'SUSPICIOUS_COMMAND': 90,
    'PRIVATE_KEY': 95, 'SECRET': 85, 'pack-ru2-credential-transfer': 85,
    'CONFIDENTIAL': 80, 'pack-ru2-internal-docs': 80,
    'pack-ru2-financial-plans': 75, 'pack-ru2-pricing': 70,
    'pack-ru2-customer-data': 60, 'pack-ru2-pii-handling': 60,
    'INN': 60, 'RU_INN': 60, 'RU_PASSPORT': 60, 'RU_SNILS': 60,
    'PHONE': 30, 'RU_PHONE': 30, 'EMAIL': 20,
    'CODE': 80, 'REFERENCE_DOCUMENT': 80, 'SEMANTIC_REFERENCE': 80,
    'pack-ru2-data-exfil': 85, 'pack-ru2-phishing': 85, 'PROMPT_INJECTION': 70,
}


class Command(BaseCommand):
    help = 'Preview/apply the administrator-approved category risk and incident policy setup profile.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--actor', default='system:category-risk-setup')

    @transaction.atomic
    def handle(self, *args, **options):
        report = {'apply': options['apply'], 'categories': [], 'policies': [], 'rules_to_inherit': 0}
        for cat in Category.objects.select_for_update().exclude(mode='label').order_by('pk'):
            value = RISKS.get(cat.pk, cat.base_risk)
            rules = CategoryRule.objects.filter(category=cat).exclude(config__contains={'builtin_context': True})
            count = rules.filter(inherit_risk=False).count()
            override = cat.mode == 'builtin' and cat.pk in RISKS
            report['categories'].append({'id': cat.pk, 'name': cat.name, 'before': cat.base_risk,
                                          'after': value, 'inherit_rules': count, 'builtin_override': override})
            report['rules_to_inherit'] += count
            if options['apply']:
                before = {'base_risk': cat.base_risk, 'override_builtin_risk': cat.override_builtin_risk,
                          'rules': list(rules.values('id', 'risk', 'inherit_risk'))}
                cat.base_risk, cat.override_builtin_risk = value, override
                cat.save(update_fields=['base_risk', 'override_builtin_risk'])
                rules.update(inherit_risk=True)
                Audit.objects.create(actor=options['actor'], action='category_risk_setup', target=cat.pk,
                                     details={'before': before, 'base_risk': value, 'inherit_rules': count})
        for policy in Policy.objects.select_for_update().filter(archived=False).order_by('priority', 'name'):
            conditions = {**policy.conditions, 'risk_filter_enabled': False}
            # Retire only the known redundant installation smoke policy, keeping its history.
            smoke = policy.name == 'MICE smoke: confidential' and policy.conditions.get('categories') == ['CONFIDENTIAL']
            report['policies'].append({'id': policy.pk, 'name': policy.name, 'before': policy.conditions,
                                       'after': conditions, 'archive_smoke': smoke})
            if options['apply'] and (conditions != policy.conditions or smoke):
                revision(policy)
                before = {'conditions': policy.conditions, 'enabled': policy.enabled, 'archived': policy.archived}
                policy.conditions = conditions
                if smoke:
                    policy.archived, policy.enabled = True, False
                policy.version += 1
                policy.save()
                revision(policy)
                Audit.objects.create(actor=options['actor'], action='policy_risk_setup', target=policy.pk,
                                     details={'before': before, 'after': conditions, 'archived': policy.archived})
        self.stdout.write(json.dumps(report, ensure_ascii=False, indent=2))