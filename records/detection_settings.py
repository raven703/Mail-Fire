"""Versioned native detection settings transfer; never transfers model weights.

Models are bound by artifact SHA-256, format, engine, labels and library versions,
not installation-specific database IDs. All mutations are explicit and atomic.
"""
import hashlib
import json
import re

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from app.detector_combination import validate as validate_combination
from app.ml_bindings import model_hashes
from policy_engine.rule_config import validate_config
from records.models import Audit, Category, CategoryRule, MLModel, Policy, Reference, Setting
from records.operations import admin_access

LIMIT = 4 * 1024 * 1024
SETTING_KEYS = {'normalizer', 'detectors', 'semantic_detection', 'horizon_detection', 'visual_detection'}
CATEGORY_FIELDS = ('id', 'name', 'group_name', 'description', 'mode', 'match_mode', 'active', 'combination', 'keywords', 'base_risk', 'override_builtin_risk', 'unified_rules', 'mail_directions')
RULE_FIELDS = ('id', 'category_id', 'kind', 'title', 'enabled', 'risk', 'priority', 'config', 'inherit_risk')
POLICY_FIELDS = ('id', 'name', 'enabled', 'shadow', 'archived', 'priority', 'conditions')


def model_identity(model):
    sha = model.artifact_sha256
    stored = model.metrics.get('artifact_sha256')
    if stored and stored != sha:
        raise ValueError('Stored model checksum mismatch')
    return dict(sha256=sha, engine=model.engine, category_id=model.category_id,
                labels=model.metrics.get('labels'), format=model.metrics.get('format', 1),
                versions=model.metrics.get('versions', {}))


def export_settings():
    rules = list(CategoryRule.objects.order_by('pk').values(*RULE_FIELDS))
    hashes = {sha for r in rules if r['kind'] == 'ml' for sha in model_hashes(r['config'])}
    models = [model_identity(m) for m in MLModel.objects.defer('artifact').order_by('pk')]
    identities = {m['sha256']: m for m in models}
    if hashes - identities.keys():
        raise ValueError('Settings reference missing models')
    return dict(schema='mice-detection-settings', version=2,
                categories=list(Category.objects.exclude(mode='label').order_by('pk').values(*CATEGORY_FIELDS)),
                rules=rules, models=[identities[h] for h in sorted(hashes)],
                policies=list(Policy.objects.order_by('pk').values(*POLICY_FIELDS)), managed_pack=None,
                settings=dict(Setting.objects.filter(pk__in=SETTING_KEYS).values_list('pk', 'value')))


def parse(raw):
    if isinstance(raw, str):
        raw = raw.encode()
    if len(raw) > LIMIT:
        raise ValueError('Settings package exceeds 4 MiB')
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result:
                raise ValueError('Duplicate JSON key')
            result[k] = v
        return result
    pack = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda s: (_ for _ in ()).throw(ValueError(s)))
    if not isinstance(pack, dict):
        raise ValueError('Invalid settings package')
    fields = {'schema', 'version', 'categories', 'rules', 'models', 'settings'}
    if pack.get('version') == 2:
        fields |= {'policies', 'managed_pack'}
    if set(pack) != fields:
        raise ValueError('Invalid settings package fields')
    if pack['schema'] != 'mice-detection-settings' or type(pack['version']) is not int or pack['version'] not in {1, 2}:
        raise ValueError('Unsupported settings package version')
    for key, limit in [('categories', 500), ('rules', 5000), ('models', 100)]:
        if not isinstance(pack[key], list) or len(pack[key]) > limit or any(not isinstance(r, dict) for r in pack[key]):
            raise ValueError('Invalid settings list: ' + key)
    if not isinstance(pack['settings'], dict) or set(pack['settings']) - SETTING_KEYS:
        raise ValueError('Only native detection settings may be transferred')
    if any(not isinstance(v, dict) for v in pack['settings'].values()):
        raise ValueError('Detection settings must be objects')
    if 'detectors' in pack['settings'] and any(type(v) is not bool for v in pack['settings']['detectors'].values()):
        raise ValueError('Detector flags must be boolean')
    if 'visual_detection' in pack['settings']:
        visual = pack['settings']['visual_detection']
        if set(visual) - {'enabled', 'index_all'} or any(type(v) is not bool for v in visual.values()):
            raise ValueError('Invalid visual detector configuration')
    if 'normalizer' in pack['settings']:
        from app.text_normalizer import configuration
        normalizer = configuration(pack['settings']['normalizer'])
        if any(type(normalizer[key]) is not bool for key in ('enabled', 'apply_keywords', 'apply_neural', 'rut5_enabled')) or normalizer['mode'] not in ('detect', 'augment') or normalizer['sensitivity'] not in ('low', 'medium', 'high') or normalizer['rut5_scope'] not in ('selective', 'all'):
            raise ValueError('Invalid normalizer configuration')
    categories, rules, models = {}, {}, {}
    for cat in pack['categories']:
        if set(cat) - set(CATEGORY_FIELDS) or set(CATEGORY_FIELDS) - {'base_risk', 'override_builtin_risk', 'unified_rules', 'mail_directions'} - set(cat) or not isinstance(cat['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', cat['id']):
            raise ValueError('Invalid category fields/ID')
        if cat['id'] in categories or cat['mode'] not in {'custom', 'rules', 'ml', 'builtin'} or cat['match_mode'] not in {'any', 'all', 'priority'}:
            raise ValueError('Invalid or duplicate category')
        if type(cat['active']) is not bool or not isinstance(cat['keywords'], list) or not isinstance(cat['combination'], dict):
            raise ValueError('Invalid category values')
        for key, maximum in [('name', 160), ('group_name', 120), ('description', 10000)]:
            if not isinstance(cat[key], str) or len(cat[key]) > maximum or (key != 'description' and not cat[key].strip()):
                raise ValueError('Invalid category text')
        if cat.get("mail_directions", []) != []:
            from app.rule_scope import validate_directions
            cat["mail_directions"] = validate_directions(cat["mail_directions"])
        categories[cat['id']] = cat
        if type(cat.get('unified_rules', False)) is not bool:
            raise ValueError('Invalid unified rules marker')
        if type(cat.get('base_risk', 70)) is not int or not 0 <= cat.get('base_risk', 70) <= 100 or type(cat.get('override_builtin_risk', False)) is not bool:
            raise ValueError('Invalid category risk')
    for model in pack['models']:
        if set(model) != {'sha256', 'engine', 'category_id', 'labels', 'format', 'versions'}:
            raise ValueError('Invalid model binding')
        if not isinstance(model['sha256'], str) or not re.fullmatch('[0-9a-f]{64}', model['sha256']) or model['sha256'] in models:
            raise ValueError('Invalid/duplicate model SHA-256')
        if model['engine'] not in {'tfidf', 'rubert', 'rubert-multitask', 'setfit'} or model['format'] != 1 or not isinstance(model['versions'], dict):
            raise ValueError('Invalid model version/engine')
        if not isinstance(model['labels'], list) or not model['labels'] or any(c not in categories for c in model['labels']):
            raise ValueError('Invalid model labels')
        if model['engine'] != 'tfidf' and model['labels'] != [model['category_id']]:
            raise ValueError('Invalid binary model labels')
        if model['engine'] == 'tfidf' and model['category_id'] is not None:
            raise ValueError('TF-IDF must be global')
        models[model['sha256']] = model
    for rule in pack['rules']:
        if set(rule) - set(RULE_FIELDS) or set(RULE_FIELDS) - {'inherit_risk'} - set(rule) or not isinstance(rule['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,36}', rule['id']):
            raise ValueError('Invalid rule fields/ID')
        if rule['id'] in rules or rule['category_id'] not in categories or not isinstance(rule['config'], dict):
            raise ValueError('Invalid/duplicate rule/category')
        if type(rule['enabled']) is not bool or type(rule['risk']) is not int or not 0 <= rule['risk'] <= 100 or type(rule['priority']) is not int or not 0 <= rule['priority'] <= 10000:
            raise ValueError('Invalid rule metadata')
        if not isinstance(rule['title'], str) or len(rule['title']) > 160:
            raise ValueError('Invalid rule title')
        if type(rule.get('inherit_risk', False)) is not bool:
            raise ValueError('Invalid risk inheritance')
        validate_config(rule['kind'], rule['config'])
        if rule["kind"] != "ml" and model_hashes(rule["config"]):
            raise ValueError("Only ML rules can reference models")
        for sha in model_hashes(rule['config']) if rule['kind'] == 'ml' else ():
            if sha not in models or rule['category_id'] not in models[sha]['labels']:
                raise ValueError('ML rule/model binding mismatch')
            if 'context' in rule['config'] and models[sha]['engine'] == 'tfidf':
                raise ValueError('TF-IDF cannot use BERT context')
        rules[rule['id']] = rule
    for cat in categories.values():
        if 'groups' in cat['combination']:
            from app.rule_groups import upgrade_groups, validate_staged_groups
            if cat['mode'] == 'builtin' and not cat.get('unified_rules') or cat['match_mode'] != 'any':
                raise ValueError('Invalid grouped category')
            groups = cat['combination']['groups']
            category_rules = [r for r in rules.values() if r['category_id'] == cat['id']]
            if isinstance(groups, list) and all(isinstance(group, dict) for group in groups):
                # Old packages remain readable; staged groups are validated exactly.
                if any("role" not in group for group in groups):
                    groups = upgrade_groups(cat, category_rules)
            validate_staged_groups(groups, category_rules)
        elif cat['match_mode'] == 'priority':
            validate_combination(cat['combination'], [r['id'] for r in rules.values() if r['category_id'] == cat['id'] and r['enabled']])
    if pack['version'] == 2:
        from app.detector_catalog import DETECTORS
        from policy_engine.catalog_service import validate
        if not isinstance(pack['policies'], list) or len(pack['policies']) > 500:
            raise ValueError('Invalid policies list')
        ids, names = set(), set()
        available = set(categories) | {c for entry in DETECTORS.values() for c in entry[2]}
        for policy in pack['policies']:
            if not isinstance(policy, dict) or set(policy) != set(POLICY_FIELDS):
                raise ValueError('Invalid policy fields')
            if not isinstance(policy['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,36}', policy['id']) or policy['id'] in ids or policy['name'] in names:
                raise ValueError('Invalid/duplicate policy identity')
            if type(policy['archived']) is not bool or not isinstance(policy['conditions'], dict):
                raise ValueError('Invalid policy values')
            from policy_engine.rulepacks import CONDITIONS
            if set(policy['conditions']) - CONDITIONS:
                raise ValueError('Unknown native policy conditions')
            validate({**policy['conditions'], **{k: policy[k] for k in ('name', 'enabled', 'shadow', 'priority')}}, available_categories=available)
            ids.add(policy['id'])
            names.add(policy['name'])
        if pack['managed_pack'] is not None:
            from policy_engine.ru4 import validate_managed
            validate_managed(pack)
    return pack


def inspect(pack, *, require_models=True):
    # Revalidate even for non-HTTP callers.
    pack = parse(json.dumps(pack, allow_nan=False))
    cats = {r.pk: r for r in Category.objects.filter(pk__in=[c['id'] for c in pack['categories']])}
    for cat in pack['categories']:
        current = cats.get(cat['id'])
        if current and (current.mode == 'label' or (current.mode == 'builtin') != (cat['mode'] == 'builtin')):
            raise ValueError('Category mode conflict; native detectors cannot be replaced')
        if not current and cat['mode'] == 'builtin':
            raise ValueError('Missing native category; migrate first')
        if cat['mode'] == 'builtin' and not cat.get('unified_rules') and (cat['match_mode'] != 'any' or cat['combination']):
            raise ValueError('Native categories do not support custom combination')
        if Category.objects.filter(name=cat['name']).exclude(pk=cat['id']).exists():
            raise ValueError('Category name belongs to another ID')
    for rule in pack['rules']:
        cat = next(c for c in pack['categories'] if c['id'] == rule['category_id'])
        standalone = rule["kind"] == "ml" and rule["config"].get("legacy_standalone") is True
        if standalone and (cat["mode"] != "builtin" or cat.get("unified_rules")):
            raise ValueError("Migrated standalone ML rules require a standalone built-in category")
        if cat['mode'] == 'builtin' and not cat.get('unified_rules') and not standalone:
            from app.category_catalog import CONTEXT_CATEGORIES, CONTEXT_KINDS
            if cat['id'] not in CONTEXT_CATEGORIES or rule['kind'] not in CONTEXT_KINDS or rule['config'].get('builtin_context') is not True or rule['risk'] != 0:
                raise ValueError('Only zero-risk native context annotations may be transferred')
        current = CategoryRule.all_objects.filter(pk=rule['id']).first()
        if current and (current.category_id != rule['category_id'] or current.deleted_at):
            raise ValueError('Rule ID conflict with another category or historical rule')
        if require_models and rule["kind"] == "ml" and rule["enabled"] and not model_hashes(rule["config"]):
            if current and current.kind == "ml" and model_hashes(current.config):
                rule["config"] = {**rule["config"], **{key: current.config[key] for key in
                    ("model_sha256", "legacy_model_sha256s", "legacy_ml_inference") if key in current.config}}
            else:
                raise ValueError("Назначьте модель ML-правилу перед импортом: " + rule["id"])
        ids = rule['config'].get('reference_ids', [])
        if Reference.objects.filter(pk__in=ids).count() != len(ids):
            raise ValueError('Reference documents must be installed separately')
    if require_models:
        installed = {}
        for row in MLModel.objects.defer('artifact').iterator(chunk_size=100):
            identity = model_identity(row)
            installed[identity['sha256']] = identity
        for expected in pack['models']:
            if installed.get(expected['sha256']) != expected:
                raise ValueError('Missing or incompatible model binding: ' + expected['sha256'])
            # Version compatibility was checked by the neural import worker.
            # Web intentionally has no torch/SetFit installation to compare here.
    return pack


@transaction.atomic
def apply_settings(pack, actor, *, stage_categories=False, overwrite=False):
    # Serialize native configuration writers; no partial import on validation errors.
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute('LOCK TABLE categories, category_rules, ml_models, policies, settings IN SHARE ROW EXCLUSIVE MODE')
    pack = inspect(pack, require_models=not stage_categories)
    if pack.get('managed_pack') and not stage_categories:
        from policy_engine.ru4 import apply_managed
        return apply_managed(pack, actor)
    if stage_categories:
        for cat in pack['categories']:
            if cat['mode'] != 'builtin':
                Category.objects.get_or_create(pk=cat['id'], defaults={k: v for k, v in cat.items() if k != 'id'} | {'active': False})
        Audit.objects.create(actor=actor, action='detection_settings_stage', target='categories')
        return
    for cat in pack['categories']:
        current = Category.objects.filter(pk=cat['id']).first()
        if current and not overwrite:
            raise ValueError('Existing category; explicit overwrite required')
        if cat['mode'] == 'builtin' and not cat.get('unified_rules'):
            # Native rule behavior is deliberately immutable.
            if cat['match_mode'] != 'any' or cat['combination']:
                raise ValueError('Native categories do not support custom combination')
            Category.objects.filter(pk=cat['id']).update(base_risk=cat.get('base_risk', 70), override_builtin_risk=cat.get('override_builtin_risk', False),
                **({'mail_directions': cat['mail_directions']} if 'mail_directions' in cat else {}))
            continue
        from app.rule_groups import upgrade_groups, validate_staged_groups
        members = [r for r in pack["rules"] if r["category_id"] == cat["id"]]
        groups = validate_staged_groups(upgrade_groups(cat, members), members)
        fields = {k: v for k, v in cat.items() if k != "id"}
        fields.update(combination={"groups": groups}, match_mode="any")
        Category.objects.update_or_create(pk=cat["id"], defaults=fields)
    for rule in pack['rules']:
        if Category.objects.filter(pk=rule['category_id'], mode='builtin', unified_rules=False).exists() and not (rule['config'].get('builtin_context') or rule['config'].get('legacy_standalone')):
            raise ValueError('Native categories accept context annotations only')
        CategoryRule.objects.update_or_create(pk=rule['id'], defaults={**{k: v for k, v in rule.items() if k != 'id'}, 'inherit_risk': rule.get('inherit_risk', False)})
    from policy_engine.catalog_service import revision, validate
    for spec in pack.get('policies', []):
        row = Policy.objects.filter(pk=spec['id']).first()
        if row and (row.name != spec['name'] or not overwrite):
            raise ValueError('Existing policy requires matching identity and explicit overwrite')
        if Policy.objects.filter(name=spec['name']).exclude(pk=spec['id']).exists():
            raise ValueError('Policy name belongs to unrelated identity')
        validate({**spec['conditions'], **{k: spec[k] for k in ('name', 'enabled', 'shadow', 'priority')}})
        if row:
            revision(row)
        row = row or Policy(pk=spec['id'], version=0)
        if any(getattr(row, k) != spec[k] for k in POLICY_FIELDS if k != 'id'):
            for k in POLICY_FIELDS:
                if k != 'id':
                    setattr(row, k, spec[k])
            row.version += 1
            row.save()
            revision(row)
    # Deliberately never delete absent rules, change model publication, or enable
    # deployment gates. Detector enablement still needs explicit administrator review.
    for key, value in pack['settings'].items():
        Setting.objects.update_or_create(pk=key, defaults={'value': value})
    Audit.objects.create(actor=actor, action='detection_settings_import', target='settings',
                         details={'sha256': hashlib.sha256(json.dumps(pack, sort_keys=True).encode()).hexdigest()})


@require_http_methods(['GET', 'POST'])
def page(request):
    denied = admin_access(request)
    if denied is not None:
        return denied
    context, status = {}, 200
    try:
        if request.method == 'GET' and request.GET.get('export') == '1':
            response = HttpResponse(json.dumps(export_settings(), ensure_ascii=False, indent=2), content_type='application/json')
            response['Content-Disposition'] = 'attachment; filename="detection-settings.json"'
            return response
        if request.method == 'POST':
            uploaded = request.FILES.get('package')
            if not uploaded or uploaded.size > LIMIT:
                raise ValueError('Select a settings JSON up to 4 MiB')
            raw = uploaded.read(LIMIT+1)
            pack = parse(raw)
            digest = hashlib.sha256(raw).hexdigest()
            if request.POST.get('action') == 'apply':
                if request.session.get('detection_preview') != digest or request.POST.get('confirm') != 'yes':
                    raise ValueError('Preview the same package and explicitly confirm import')
                apply_settings(pack, request.user.pk, stage_categories=request.POST.get('stage') == 'yes', overwrite=request.POST.get('overwrite') == 'yes')
                request.session.pop('detection_preview', None)
                context['success'] = 'Настройки и политики импортированы. Публикация моделей и deployment gates не изменены.'
            else:
                inspect(pack, require_models=False)
                request.session['detection_preview'] = digest
                context['preview'] = json.dumps(pack, ensure_ascii=False, indent=2)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        context['error'], status = str(exc), 400
    return render(request, 'records/detection_settings.html', context, status=status)
