"""Make native detection explicit without replacing category identities or data."""
from uuid import uuid4
from django.db import migrations, models


def convert(apps, schema_editor):
    from app.detector_catalog import DETECTORS
    Category = apps.get_model('records', 'Category')
    Rule = apps.get_model('records', 'CategoryRule')
    Reference = apps.get_model('records', 'Reference')
    Work = apps.get_model('pipeline', 'WorkItem')
    alias = schema_editor.connection.alias
    if Work.objects.using(alias).filter(status__in=['PENDING', 'RUNNING'],
            kind__in=['analysis.grouped', 'neural.grouped', 'llm.grouped', 'visual.detect', 'ml.infer', 'neural.infer']).exists():
        raise ValueError('Дождитесь завершения активных заданий обнаружения перед обновлением.')
    codes = {code for _, _, ids in DETECTORS.values() for code in ids}
    refs = list(Reference.objects.using(alias).all())
    for category in Category.objects.using(alias).filter(mode='builtin', unified_rules=False):
        if category.pk not in codes:
            continue
        primary, context = [], []
        for rule in Rule.objects.using(alias).filter(category_id=category.pk, deleted_at__isnull=True):
            if rule.config.get('builtin_context'):
                rule.config = {**rule.config, 'evidence_role': 'context'}
                rule.save(using=alias, update_fields=['config'])
                context.append(rule.pk)
            else:
                primary.append(rule.pk)
        rule = Rule.objects.using(alias).create(id=str(uuid4()), category_id=category.pk,
            kind='native', title='Встроенный детектор: ' + category.name,
            risk=category.base_risk, inherit_risk=False, priority=10,
            config={'detector': category.pk, 'native_risk': True})
        primary.append(rule.pk)
        for ref in refs:
            spec = ref.fingerprint.get('visual_template')
            if not isinstance(spec, dict):
                continue
            target = 'RU_PASSPORT' if spec.get('kind') == 'passport_ru' else 'REFERENCE_DOCUMENT'
            if category.pk == target:
                visual = Rule.objects.using(alias).create(id=str(uuid4()), category_id=category.pk,
                    kind='visual', title='Визуальный эталон: ' + ref.name, enabled=spec.get('enabled', True),
                    risk=75, inherit_risk=category.override_builtin_risk,
                    config={'reference_ids': [ref.pk], 'min_similarity': spec.get('threshold', .85),
                            'method': spec.get('method', 'combined'), 'min_inliers': 8, 'min_inlier_ratio': .35})
                primary.append(visual.pk)
        MLModel = apps.get_model('records', 'MLModel')
        from django.db.models import Q
        if MLModel.objects.using(alias).filter(active=True).filter(
                Q(category_id=category.pk) | Q(engine='tfidf', category_id__isnull=True)).exists():
            ml = Rule.objects.using(alias).create(id=str(uuid4()), category_id=category.pk,
                kind='ml', title='Обученные модели категории', risk=50,
                inherit_risk=category.override_builtin_risk, config={'model_thresholds': True})
            primary.append(ml.pk)
        category.combination = {'groups': [
            {'title': 'Дополнительный контекст', 'role': 'context', 'mode': 'any',
             'context_only': True, 'scope': 'document', 'rules': context},
            {'title': 'Обнаружение', 'role': 'neural', 'mode': 'any', 'scope': 'document', 'rules': primary}]}
        category.match_mode = 'any'
        category.unified_rules = True
        category.save(using=alias, update_fields=['combination', 'match_mode', 'unified_rules'])


class Migration(migrations.Migration):
    dependencies = [('records', '0019_visual_index'), ('pipeline', '0001_initial')]
    operations = [migrations.AddField(model_name='category', name='unified_rules',
                                     field=models.BooleanField(default=False, editable=False)),
                  migrations.RunPython(convert)]