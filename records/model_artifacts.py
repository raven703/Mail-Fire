"""Register trusted model bytes once, at write time, never in the coordinator."""
import hashlib

from django.db import models, transaction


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
    if model._state.adding or 'artifact' in model.__dict__ and (
            kwargs.get('update_fields') is None or 'artifact' in kwargs['update_fields']):
        artifact = bytes(model.artifact)
        digest, size = register(artifact, using=database_alias)
        stored = model.metrics.get('artifact_sha256')
        if stored and stored != digest and (model._state.adding or stored != model.artifact_sha256):
            raise ValueError('Stored model checksum mismatch')
        model.artifact_sha256, model.artifact_size = digest, size
        model.metrics = {**model.metrics, 'artifact_sha256': digest}
        if kwargs.get('update_fields') is not None:
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'artifact_sha256', 'artifact_size', 'metrics'}
    return models.Model.save(model, *args, **kwargs)