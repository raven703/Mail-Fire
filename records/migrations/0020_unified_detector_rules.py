"""Make native detection explicit without replacing category identities or data."""
from uuid import uuid4
from django.db import migrations, models


def preflight(apps, schema_editor):
    Work = apps.get_model('pipeline', 'WorkItem')
    alias = schema_editor.connection.alias
    # A fresh installation has no queue table yet; the in-migration recheck
    # runs after pipeline.0001 has created it.
    if Work._meta.db_table not in schema_editor.connection.introspection.table_names():
        return
    if Work.objects.using(alias).filter(status__in=['PENDING', 'RUNNING'], kind__in=[
            'analysis.analyze', 'ingestion.parse', 'extraction.extract', 'ocr.complete', 'detection.detect',
            'analysis.grouped', 'neural.grouped', 'llm.grouped', 'visual.detect', 'semantic.detect',
            'ml.infer', 'neural.infer', 'analysis.group_trial', 'semantic.group_trial', 'policy.group_trial',
            'policy.evaluate', 'policy.reevaluate_batch']).exists():
        raise ValueError('Дождитесь завершения активных заданий анализа перед обновлением (включая semantic.detect).')


def convert(apps, schema_editor):
    from app.detector_catalog import DETECTORS
    Category = apps.get_model('records', 'Category')
    Rule = apps.get_model('records', 'CategoryRule')
    Reference = apps.get_model('records', 'Reference')
    alias = schema_editor.connection.alias
    preflight(apps, schema_editor)
    codes = {code for _, _, ids in DETECTORS.values() for code in ids}
    refs = list(Reference.objects.using(alias).all())
    for category in Category.objects.using(alias).filter(mode='builtin', unified_rules=False):
        if category.pk not in codes:
            continue
        primary, context = [], []
        for rule in Rule.objects.using(alias).filter(category_id=category.pk, deleted_at__isnull=True):
            if rule.config.get('builtin_context'):
                rule.config = {**rule.config, 'evidence_role': 'context', 'context_scope': 'fragment'}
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
            template = ref.fingerprint.get('document_template')
            if isinstance(template, dict):
                from app.document_templates import TEMPLATES
                from app.category_catalog import LEGACY_ALIASES
                target = TEMPLATES.get(template.get('kind'), {}).get('category')
                if category.pk == LEGACY_ALIASES.get(target, target):
                    reference = Rule.objects.using(alias).create(id=str(uuid4()), category_id=category.pk,
                        kind='reference', title='Текстовый шаблон: ' + ref.name,
                        risk=75, inherit_risk=False,
                        config={'reference_ids': [ref.pk], 'min_similarity': 0., 'native_risk': True})
                    primary.append(reference.pk)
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