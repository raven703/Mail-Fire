"""Run inside an existing MICE image, not installed into the application.

Export uses one read-only repeatable-read transaction. Only explicitly selected
configuration objects and reference-document blobs can leave the database.
"""
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, '/app')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'mice.settings')
import django
django.setup()

from django.apps import apps
from django.core import serializers
from django.core.management import call_command
from django.core.management.color import no_style
from django.db import connection, transaction
from django.utils import timezone
from records import models as m
from records.model_artifacts import repair_missing_artifacts
from identity.models import User
from records.detection_settings import apply_settings, export_settings, parse

SETTINGS = {
    'normalizer', 'detectors', 'integrations', 'semantic_detection',
    'horizon_detection', 'visual_detection', 'ocr', 'retention', 'smtp_intake', 'llm_analyzer',
    'performance_deployment', 'workspace_performance', 'mail_analysis_exclusions', 'dlp_rulepack',
    'dlp_ru4_managed', 'technical_retention', 'ueba_configuration',
}
EPHEMERAL_SETTINGS = {'smtp_intake_status', 'dlp_ru2_history', 'technical_retention_result',
                      'ad_directory_import_status', 'communication_index_cursor', 'mail_thread_cursor'}
ORDER = ('records.blob', 'records.reference', 'records.category',
         'records.mlmodel', 'records.categoryrule', 'records.policy',
         'records.setting', 'records.semanticchunk', 'pipeline.periodicschedule')
PRODUCTION_ORDER = ('auth.group', 'records.account', 'identity.user',
                    'records.identity', 'records.address', 'records.directoryemployee')
FORBIDDEN = (
    'records.message', 'records.messagesummary', 'records.attachment', 'records.content', 'records.incident',
    'records.comment', 'records.audit', 'records.diagnostic', 'records.metric',
    'records.job', 'records.outbox', 'records.importrecord', 'records.mailevent',
    'records.trainingexample', 'records.mldataset', 'records.ocrtestdocument',
    'records.inferenceartifact', 'records.loginsession', 'pipeline.workitem',
    'pipeline.dispatch', 'pipeline.attempt', 'policy_engine.analysisrevision',
    'policy_engine.evaluation', 'records.readreceipt', 'sessions.session',
)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def onnx_variants(models=None):
    # Only currently referenced, validated derived artifacts may be exported;
    # never export the complete immutable store (which contains import jobs).
    from app.onnx_fp32 import reference
    variants = {}
    models = m.MLModel.objects.all() if models is None else models
    for model in models.defer('artifact').iterator(chunk_size=32):
        config = model.inference_config or {}
        variant = config.get('onnx', {})
        if not variant.get('sha256'):
            if config.get('backend') == 'onnx-fp32':
                raise ValueError('Selected ONNX artifact missing: ' + str(model.pk))
            continue
        ref = reference({**config, 'backend': 'onnx-fp32'}, model.artifact_sha256)
        variants[ref.sha256] = ref.size
    return variants


def export_onnx(directory, models=None):
    for sha, size in onnx_variants(models).items():
        raw = bytes(m.InferenceArtifact.objects.values_list('data', flat=True).get(pk=sha))
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('ONNX artifact checksum mismatch')
        (directory / ('onnx-' + sha + '.zip')).write_bytes(raw)


def restore_onnx(directory):
    from records.model_artifacts import register
    variants = onnx_variants()
    for sha, size in variants.items():
        path = directory / ('onnx-' + sha + '.zip')
        if not path.is_file() or path.stat().st_size != size:
            raise ValueError('Missing or invalid ONNX artifact: ' + sha)
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('ONNX artifact checksum mismatch')
        register(raw)
    return set(variants)


def threat_release():
    path = Path(__file__).with_name('threat_release.json')
    return json.loads(path.read_text()) if path.is_file() else None


def threat_binding(spec, *, lock=False):
    key = spec['category']
    hashes = (spec['previous_sha256'], spec['sha256'])
    models = m.MLModel.objects.defer('artifact').filter(category_id=key, engine=spec['engine'],
                                                       artifact_sha256__in=hashes)
    rules = m.CategoryRule.objects.filter(category_id=key, kind='ml', config__model_sha256__in=hashes)
    if lock:
        models = models.select_for_update()
        rules = rules.select_for_update()
    publications = {}
    for model in models.order_by('pk'):
        if model.artifact_sha256 in publications:
            raise ValueError('THREAT: неоднозначная публикация')
        publications[model.artifact_sha256] = model
    old, new = (publications.get(sha) for sha in hashes)
    rules = list(rules.order_by('pk'))
    if (not m.Category.objects.filter(pk=key, active=True).exists()
            or not (old or new) or not any(rule.enabled for rule in rules)
            or any(rule.config.get('dual_threshold') for rule in rules)):
        raise ValueError('THREAT: требуется активное правило с одним порогом')
    return old, new, rules


def verify_threat_release(spec):
    old, model, rules = threat_binding(spec)
    if (not model or not model.active or (old and old.active)
            or model.artifact_size != spec['size']
            or model.metrics.get('threshold') != spec['threshold']
            or model.inference_config.get('backend', 'pytorch') != 'pytorch'
            or any(rule.config.get('model_sha256') != spec['sha256']
                   or rule.config.get('min_confidence') != spec['threshold']
                   or rule.config.get('model_thresholds') for rule in rules)
            or not m.InferenceArtifact.objects.filter(pk=spec['sha256']).exists()):
        raise ValueError('THREAT: отсутствуют активные веса выпуска или порог 0,7')


def install_threat_release(path, *, check_only=False):
    from zipfile import ZipFile
    from app.ml_multitask_runtime import validate_metadata

    spec = threat_release()
    if not spec or path.stat().st_size != spec['size']:
        raise ValueError('THREAT: неверный размер артефакта выпуска')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != spec['sha256']:
        raise ValueError('THREAT: неверная контрольная сумма артефакта выпуска')
    with ZipFile(path) as archive:
        manifest = json.loads(archive.read('manifest.json'))
        config = json.loads(archive.read('model/config.json'))
    validate_metadata(manifest, config)
    if (manifest['category'] != spec['category'] or manifest['engine'] != spec['engine']
            or config['mice_multitask']['threshold'] != spec['threshold']):
        raise ValueError('THREAT: категория, движок или порог не совпадают с выпуском')
    if check_only:
        threat_binding(spec)
        return
    with transaction.atomic():
        old, model, rules = threat_binding(spec, lock=True)
        if model is None:
            m.MLModel.objects.create(name=old.name + ' · Hard Negatives', artifact=raw,
                category_id=spec['category'], engine=spec['engine'], active=True, eligible=old.eligible,
                metrics={'engine': spec['engine'], 'labels': [spec['category']], 'format': 1,
                         'threshold': spec['threshold'], 'continuation': True,
                         'head_mode': 'both', 'evaluation_history_known': False})
        if old and old.active:
            # Saved analysis snapshots still address this immutable version.
            old.active = False
            old.save(update_fields=['active'])
        for rule in rules:
            config = {**rule.config, 'model_sha256': spec['sha256'], 'min_confidence': spec['threshold']}
            config.pop('model_thresholds', None)
            if config != rule.config:
                rule.config = config
                rule.save(update_fields=['config'])
        verify_threat_release(spec)
    print('RuBERT THREAT: активирован проверенный артефакт с порогом 0,7.')


def export(directory, production=False):
    directory.mkdir(exist_ok=True)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        keys = set(m.Setting.objects.exclude(key__startswith='training-spans:').values_list('pk', flat=True))
        unknown = {k for k in keys - SETTINGS - EPHEMERAL_SETTINGS if not k.startswith('ui:')}
        if unknown:
            raise ValueError('Для новых настроек не указан режим переноса: ' + ', '.join(sorted(unknown)))
        spec = threat_release() if production else None
        if spec:
            verify_threat_release(spec)
        native = export_settings()
        historic_sha = spec['previous_sha256'] if spec and not any(
            item['sha256'] == spec['previous_sha256'] for item in native['models']) else None
        parse(json.dumps(native))
        write_json(directory / 'detection-settings.json', native)
        references = m.Reference.objects.values_list('pk', flat=True)
        selections = {
            'records.blob': m.Blob.objects.filter(pk__in=m.Reference.objects.values('blob_sha_ref_id')),
            'records.reference': m.Reference.objects.all(),
            'records.category': m.Category.objects.all(),
            'records.mlmodel': m.MLModel.objects.exclude(artifact_sha256=historic_sha) if historic_sha
                               else m.MLModel.objects.all(),
            'records.categoryrule': m.CategoryRule.objects.all(),
            'records.policy': m.Policy.objects.all(),
            'records.setting': m.Setting.objects.filter(pk__in=SETTINGS),
            'records.semanticchunk': m.SemanticChunk.objects.filter(source_type='reference', source_id__in=references),
            'pipeline.periodicschedule': apps.get_model('pipeline.PeriodicSchedule').objects.all(),
        }
        order = ORDER
        if production:
            admin = User.objects.filter(is_active=True, role='admin').order_by('username')
            selected = admin.filter(username=os.environ.get('ADMIN_USERNAME', 'admin')).first() or admin.first()
            if selected is None:
                raise ValueError('No active administrator in source')
            write_json(directory / 'administrator.json', {'username': selected.username})
            selections.update({
                'auth.group': apps.get_model('auth.Group').objects.all(),
                'records.account': m.Account.objects.filter(pk__in=User.objects.values('pk')),
                'identity.user': User.objects.all(),
                'records.identity': m.Identity.objects.all(),
                'records.address': m.Address.objects.all(),
                'records.directoryemployee': m.DirectoryEmployee.objects.all(),
            })
            if selections['records.account'].count() != selections['identity.user'].count():
                raise ValueError('Source user/account mirror is incomplete')
            order += PRODUCTION_ORDER
        counts = {}
        for label in order:
            model = apps.get_model(label)
            def rows():
                for row in selections[label].order_by('pk').iterator(chunk_size=1):
                    if label == 'records.account':
                        row.password_hash = '!'
                    if label == 'identity.user':
                        row.last_login = None  # No inherited login activity.
                        row.set_unusable_password()  # Never transfer source password hashes.
                    if label == 'records.directoryemployee':
                        # The GUID link is portable. LDAP connections and
                        # credentials are configured separately on the target.
                        row.source_id = None
                    if label == 'records.mlmodel':
                        row.dataset_id = None  # Training corpora are deliberately not transferred.
                        actual = hashlib.sha256(bytes(row.artifact)).hexdigest()
                        if (row.metrics.get('artifact_sha256', actual) != actual
                                or row.artifact_sha256 != actual
                                or row.artifact_size != len(row.artifact)):
                            raise ValueError('Model checksum or size mismatch: ' + str(row.pk))
                        if not m.InferenceArtifact.objects.filter(pk=actual).exists():
                            raise ValueError('Missing model artifact: ' + str(row.pk)
                                             + '; run repair_model_artifacts before export')
                    if label == 'pipeline.periodicschedule':
                        row.next_due = timezone.now()  # No inherited scheduler backlog.
                    if label == 'records.blob':
                        if hashlib.sha256(bytes(row.data)).hexdigest() != row.pk:
                            raise ValueError('Reference blob checksum mismatch')
                    yield row
            path = directory / (label + '.json')
            with path.open('w') as stream:
                serializers.serialize('json', rows(), stream=stream,
                                      use_natural_foreign_keys=label in ('auth.group', 'identity.user'))
            counts[label] = selections[label].count()
        export_onnx(directory, selections['records.mlmodel'])
        write_json(directory / 'counts.json', counts)
    print('Configuration snapshot exported (no operational tables).')


def load_rows(directory, label):
    # Django's native serializer handles BinaryField, vector and date values.
    with (directory / (label + '.json')).open() as stream:
        fixtures = json.load(stream)
        for item in fixtures:
            if label == 'records.categoryrule':
                item['fields'].setdefault('inherit_risk', False)
            if label == 'records.directoryemployee':
                item['fields']['source'] = None
        for obj in serializers.deserialize('python', fixtures):
            if obj.object._meta.label_lower != label:
                raise ValueError('Unexpected fixture model')
            if label == 'records.setting' and obj.object.pk not in SETTINGS:
                raise ValueError('Unexpected setting')
            if label == 'records.semanticchunk' and obj.object.source_type != 'reference':
                raise ValueError('Non-reference semantic index')
            if label == 'records.mlmodel' and obj.object.dataset_id is not None:
                raise ValueError('Training dataset reference forbidden')
            obj.save()


def restore(directory, production=False):
    with transaction.atomic():
        for label in FORBIDDEN:
            if apps.get_model(label).objects.exists():
                raise ValueError('Destination is not clean: ' + label)
        if User.objects.exists() or m.Account.objects.exists():
            raise ValueError('Destination already has users')
        # Remove migration-seeded catalog defaults, not operational data.
        m.CategoryRule.all_objects.all().delete()
        m.Policy.objects.all().delete()
        m.MLModel.objects.all().delete()
        m.Category.objects.all().delete()
        m.Setting.objects.all().delete()
        expected = json.loads((directory / 'counts.json').read_text())
        # Production bundles exported before the AD directory feature have no GUID links.
        directory_order = tuple(label for label in PRODUCTION_ORDER
                                if label != 'records.directoryemployee' or label in expected)
        order = ORDER + (directory_order if production else ())
        if production and (m.Identity.objects.exists() or m.Address.objects.exists()
                           or apps.get_model('auth.Group').objects.exists()):
            raise ValueError('Destination already has directory or role records')
        for label in order:
            load_rows(directory, label)
        native = parse((directory / 'detection-settings.json').read_bytes())
        # Use the native importer for validation and application of supported config.
        apply_settings(native, 'deployment-install', overwrite=True)
        # Native importer intentionally skips builtin flags and model publication;
        # restore exact snapshot state, IDs, policy versions and category references.
        for label in ('records.category', 'records.categoryrule', 'records.policy', 'records.setting'):
            load_rows(directory, label)
        # Fixture deserialization bypasses MLModel.save(). Rebuild the derived
        # immutable store after the final publication restore, in this transaction.
        repair_missing_artifacts()
        expected_artifacts = set(m.MLModel.objects.values_list('artifact_sha256', flat=True))
        expected_artifacts.update(restore_onnx(directory))
        spec = threat_release() if production else None
        if spec:
            verify_threat_release(spec)
        if set(m.InferenceArtifact.objects.values_list('pk', flat=True)) != expected_artifacts:
            raise ValueError('Restored model artifact identities do not match publication')
        reset_models = [apps.get_model(label) for label in order]
        with connection.cursor() as cursor:
            for sql in connection.ops.sequence_reset_sql(no_style(), reset_models):
                cursor.execute(sql)
            connection.check_constraints()
        # Create the production administrator without invoking optional default
        # rulepack installation on an intentionally empty exported catalog.
        password = os.environ.get('ADMIN_PASSWORD', '')
        if len(password) < 16:
            raise ValueError('Production ADMIN_PASSWORD must have at least 16 characters')
        if production:
            username = json.loads((directory / 'administrator.json').read_text())['username']
            admin = User.objects.get(username=username, is_active=True, role='admin')
            admin.set_password(password)
            admin.save()  # Synchronizes the existing legacy Account mirror.
        else:
            User.objects.create_superuser(os.environ.get('ADMIN_USERNAME', 'admin'), password, originals=True)
        for label, count in expected.items():
            actual = apps.get_model(label).objects.count()
            if label == 'records.setting':
                actual = m.Setting.objects.filter(pk__in=SETTINGS).count()
                # initialize_mice may add a missing default, without replacing values.
                if actual >= count:
                    continue
            if actual != count:
                raise ValueError('Restored row count mismatch: ' + label)
        for label in FORBIDDEN:
            # Only new audit entries and verified derived model artifacts are allowed.
            if label not in ('records.audit', 'records.inferenceartifact') and apps.get_model(label).objects.exists():
                raise ValueError('Unexpected operational data: ' + label)
    print('Configuration, references and model publication restored; operational DB is clean.')


def smtp_add_gateways(raw):
    """Update persisted policy using native validation, not the environment fallback."""
    from pipeline.smtp_config import CONFIG_KEY, parse_networks, validate
    requested = json.loads(raw)
    if not isinstance(requested, list) or not requested:
        raise ValueError('Expected approved SMTP gateway list')
    gateways = []
    for value in requested:
        network = ipaddress.ip_network(value, strict=True)
        if network.prefixlen != network.max_prefixlen:
            raise ValueError('Only exact SMTP gateway hosts may be added')
        gateways.append(network)
    with transaction.atomic():
        row = m.Setting.objects.select_for_update().filter(pk=CONFIG_KEY).first()
        policy = validate(row.value if row else {})
        existing = list(parse_networks(policy['networks']))
        added = []
        for gateway in gateways:
            if not any(gateway.version == item.version and gateway.subnet_of(item)
                       for item in existing):
                existing.append(gateway)
                added.append(str(gateway))
        if not added:
            print('Approved SMTP gateways already allowed; policy unchanged.')
            return
        policy['networks'] = ', '.join(map(str, existing))
        policy = validate(policy)
        m.Setting.objects.update_or_create(pk=CONFIG_KEY, defaults={'value': policy})
    print('SMTP trusted gateway(s) added: ' + ', '.join(added))


if __name__ == '__main__':
    action, location = sys.argv[1:]
    if action == 'smtp-add-gateways':
        smtp_add_gateways(location)
        sys.exit(0)
    if action in {'check-threat-release', 'install-threat-release'}:
        install_threat_release(Path(location), check_only=action == 'check-threat-release')
        sys.exit(0)
    {'export': export, 'restore': restore,
     'export-production': lambda path: export(path, production=True),
     'restore-production': lambda path: restore(path, production=True)}[action](Path(location))
