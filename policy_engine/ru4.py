"""Versioned managed RU4 upgrade; never infer ownership from category/name alone."""
import hashlib
import json
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.utils import timezone

from policy_engine.catalog_service import revision, validate
from policy_engine.ru3 import ALIASES, candidate, canonical_conditions, snapshot
from records.models import Audit, Category, CategoryRule, Policy, Setting

MARKER = 'dlp_ru4_managed'
SELECTED = {'pack-ru2-financial-plans', 'pack-ru2-pricing'}


def identity(value):
    return str(uuid5(NAMESPACE_URL, value))


def legacy_ids():
    """Current calibrated IDs plus every deterministic original RU3 identity."""
    pack, rules, _ = candidate()
    result = {r['id'] for r in rules}
    for cat in pack['categories']:
        for index in range(len(cat['rules'])):
            result.add(identity(f"mice:ru3:{cat['id']}:{index}"))
    # Baselines can contain different rule counts from the current pack.
    from policy_engine.ru3_pii import BASELINES, old_specs
    for category in BASELINES:
        result.update(r['id'] for r in old_specs(category))
    # Random IDs may only be retired with an explicit per-rule ownership audit.
    result.update(Audit.objects.filter(
        action__in=['ru3_rule_create', 'rulepack_rule_create'], details__pack='RU3'
    ).values_list('target', flat=True))
    return result


def validate_managed(pack):
    meta = pack['managed_pack']
    if not isinstance(meta, dict) or set(meta) != {'name', 'version', 'source_sha256', 'provenance'}:
        raise ValueError('Invalid managed provenance')
    raw = (settings.BASE_DIR / 'config/rulepacks/ru4_candidate.json').read_bytes()
    source = json.loads(raw)
    if meta['name'] != 'RU4' or meta['version'] != 2 or meta['source_sha256'] != hashlib.sha256(raw).hexdigest():
        raise ValueError('Unknown managed RU4 source/version')
    if not isinstance(meta['provenance'], dict):
        raise ValueError('Missing frozen configuration provenance')
    if {c['id'] for c in pack['categories']} != {c['id'] for c in source['categories']}:
        raise ValueError('RU4 requires all twelve canonical categories')
    if {p['id'] for p in pack['policies']} != {identity('mice-ru4-policy/'+p['name']) for p in source['policies']}:
        raise ValueError('RU4 requires eight stable policy identities')


def policy_rows(pack, previous):
    mapping = previous.get('policies', {})
    ru3 = Setting.objects.filter(pk='dlp_rulepack', value__name='RU3').exists()
    source = json.loads((settings.BASE_DIR / 'config/rulepacks/ru3_candidate.json').read_text())
    old = {p['name']: p for p in source['policies']}
    rows = {}
    for spec in pack['policies']:
        row = Policy.objects.filter(pk=mapping.get(spec['id'], spec['id'])).first()
        if row and row.name != spec['name']:
            raise ValueError('Managed policy identity belongs to unrelated name: '+row.pk)
        if row is None:
            matches = list(Policy.objects.filter(name=spec['name']))
            if len(matches) > 1:
                raise ValueError('Ambiguous policy name: '+spec['name'])
            if matches:
                row = matches[0]
                # RU3 marker + exact template condition subset establishes ownership;
                # title alone never permits adopting an unrelated user's policy.
                template = canonical_conditions({k: old[spec['name']][k] for k in spec['conditions']})
                audited = Audit.objects.filter(target=row.pk, action__in=[
                    'rulepack_policy_create', 'rulepack_policy_update'], details__pack='RU3').exists()
                exact = ru3 and all(row.conditions.get(k) == v for k, v in template.items())
                if not (audited or exact):
                    raise ValueError('Unrelated or locally changed policy name conflict: '+spec['name'])
        if row and row.archived:
            raise ValueError('Managed policy is archived; refusing automatic reactivation: '+row.name)
        rows[spec['id']] = row
    return rows


def apply_managed(pack, actor):
    """Caller owns atomic transaction and catalog locks, including models/settings.

    Deployment creates durable config + pg_dump backups before this call. Audit
    also stores the full pre-change config inside the same database transaction.
    """
    validate_managed(pack)
    digest = hashlib.sha256(json.dumps(pack, sort_keys=True).encode()).hexdigest()
    marker = Setting.objects.filter(pk=MARKER).first()
    previous = marker.value if marker else {}
    if previous.get('sha256') == digest:
        return {'already_applied': True, 'sha256': digest, 'applied': False}
    rows = policy_rows(pack, previous)
    owned = legacy_ids()
    managed_ids = {r['id'] for r in pack['rules']}
    conflicts = list(CategoryRule.objects.filter(category_id__in=SELECTED, enabled=True)
                     .exclude(pk__in=owned | managed_ids).values_list('pk', flat=True))
    if conflicts:
        raise ValueError('Independent enabled rules would alter standalone behavior; preserved, upgrade stopped: '+', '.join(conflicts))
    Audit.objects.create(actor=actor, action='dlp_ru4_before', target='RU4',
                         details=json.loads(json.dumps(snapshot(), default=str)))
    retired = 0
    for row in CategoryRule.objects.filter(pk__in=owned):
        row.enabled, row.deleted_at = False, timezone.now()
        row.save(update_fields=['enabled', 'deleted_at'])
        Audit.objects.create(actor=actor, action='rule_delete', target=row.pk,
                             details={'pack': 'RU4', 'category_id': row.category_id,
                                      'title': row.title, 'kind': row.kind, 'config': row.config, 'risk': row.risk})
        retired += 1
    for spec in pack['categories']:
        Category.objects.update_or_create(pk=spec['id'], defaults={k: v for k, v in spec.items() if k != 'id'})
    for spec in pack['rules']:
        current = CategoryRule.all_objects.filter(pk=spec['id']).first()
        if current and current.deleted_at:
            raise ValueError('Archived RU4 rule cannot be resurrected: '+current.pk)
        CategoryRule.objects.update_or_create(pk=spec['id'], defaults={**{k: v for k, v in spec.items() if k != 'id'}, 'inherit_risk': spec.get('inherit_risk', False)})
    mapping = {}
    for spec in pack['policies']:
        row = rows[spec['id']]
        conditions = {**(row.conditions if row else {}), **spec['conditions']}
        validate({**conditions, **{k: spec[k] for k in ('name', 'enabled', 'shadow', 'priority')}})
        if row:
            revision(row)
        row = row or Policy(pk=spec['id'], version=0)
        values = {**spec, 'conditions': conditions}
        changed = row.version == 0 or any(getattr(row, k) != v for k, v in values.items() if k != 'id')
        if changed:
            for key, value in values.items():
                if key != 'id':
                    setattr(row, key, value)
            row.version += 1
            row.save()
            revision(row)
        mapping[spec['id']] = row.pk
    for old, new in ALIASES.items():
        Category.objects.filter(pk=old).update(active=False)
    # Sparse merge preserves normalizer, unrelated detectors and optional settings.
    for key, value in pack['settings'].items():
        row, _ = Setting.objects.get_or_create(pk=key, defaults={'value': {}})
        row.value = {**row.value, **value}
        row.save(update_fields=['value'])
    report = {'applied': True, 'sha256': digest, 'categories': len(pack['categories']),
              'rules': len(pack['rules']), 'retired_ru3_rules': retired, 'policies': mapping,
              'provenance': pack['managed_pack']}
    Setting.objects.update_or_create(pk=MARKER, defaults={'value': report})
    Setting.objects.update_or_create(pk='dlp_rulepack', defaults={'value': {'name': 'RU4', 'sha256': digest}})
    Audit.objects.create(actor=actor, action='dlp_ru4_upgrade', target='RU4', details=report)
    return report