"""Register trusted model bytes once, at write time, never in the coordinator."""
import hashlib

from django.db import connections, models, transaction


def register(artifact, *, using='default'):
    from records.models import InferenceArtifact

    digest = hashlib.sha256(artifact).hexdigest()
    # Do not SELECT the bytea column on a hit (including concurrent imports).
    InferenceArtifact.objects.using(using).bulk_create(
        [InferenceArtifact(sha256=digest, data=artifact)], ignore_conflicts=True)
    return digest, len(artifact)


def save_model(model, *args, **kwargs):
    using = kwargs.get('using') or model._state.db or 'default'
    with transaction.atomic(using=using):
        return _save_model(model, using, *args, **kwargs)


def _save_model(model, database_alias, *args, **kwargs):
    if model.metrics.get('smoke_only') and model.active:
        raise ValueError('Smoke models cannot be active')
    if model._state.adding or 'artifact' in model.__dict__ and (
            kwargs.get('update_fields') is None or 'artifact' in kwargs['update_fields']):
        artifact = bytes(model.artifact)
        digest, size = register(artifact, using=database_alias)
        stored = model.metrics.get('artifact_sha256')
        if stored and stored != digest and (model._state.adding or stored != model.artifact_sha256):
            raise ValueError('Stored model checksum mismatch')
        if model.artifact_sha256 and model.artifact_sha256 != digest:
            model.inference_config = {}
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'inference_config'}
        model.artifact_sha256, model.artifact_size = digest, size
        model.metrics = {**model.metrics, 'artifact_sha256': digest}
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'artifact_sha256', 'artifact_size', 'metrics'}
    return models.Model.save(model, *args, **kwargs)

def repair_missing_artifacts(*, using='default', model_class=None, artifact_class=None):
    """Restore immutable copies from published models, one binary at a time.

    Historical model classes can be supplied by a data migration. Never change
    a nonempty identity or overwrite an existing content-addressed artifact.
    """
    from records.models import MLModel, InferenceArtifact

    Model = model_class if model_class is not None else MLModel
    Artifact = artifact_class if artifact_class is not None else InferenceArtifact
    repaired = 0
    for pk in Model.objects.using(using).order_by('pk').values_list('pk', flat=True).iterator(chunk_size=1):
        with transaction.atomic(using=using):
            row = Model.objects.using(using).select_for_update().defer('artifact').get(pk=pk)
            if (row.artifact_sha256 and row.artifact_size
                    and Artifact.objects.using(using).filter(pk=row.artifact_sha256).exists()):
                continue
            # Same bounded PostgreSQL bytea access as migration 0011.
            checksum = hashlib.sha256()
            with connections[using].cursor() as cursor:
                cursor.execute('SELECT octet_length(artifact) FROM ml_models WHERE id = %s', [pk])
                size = cursor.fetchone()[0]
                for offset in range(1, size + 1, 1024 * 1024):
                    cursor.execute(
                        'SELECT substring(artifact FROM %s FOR %s) FROM ml_models WHERE id = %s',
                        [offset, 1024 * 1024, pk])
                    checksum.update(cursor.fetchone()[0])
                digest = checksum.hexdigest()
                if (not size or row.artifact_sha256 not in ('', digest)
                        or row.artifact_size not in (0, size)
                        or row.metrics.get('artifact_sha256') not in (None, '', digest)):
                    raise ValueError('Stored model checksum or size mismatch: ' + str(pk))
                cursor.execute(
                    'INSERT INTO inference_artifacts (sha256, data, created_at) '
                    'SELECT %s, artifact, CURRENT_TIMESTAMP FROM ml_models WHERE id = %s '
                    'ON CONFLICT (sha256) DO NOTHING', [digest, pk])
            if row.artifact_sha256 != digest or row.artifact_size != size:
                Model.objects.using(using).filter(pk=pk).update(
                    artifact_sha256=digest, artifact_size=size,
                    metrics={**row.metrics, 'artifact_sha256': digest})
            repaired += 1
    return repaired
