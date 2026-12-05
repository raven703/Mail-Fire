"""Backfill one model at a time; stream legacy bytea in bounded chunks."""
import hashlib

from django.db import migrations, models, transaction


def backfill(apps, schema_editor):
    Model = apps.get_model('records', 'MLModel')
    Artifact = apps.get_model('records', 'InferenceArtifact')
    alias = schema_editor.connection.alias
    # IDs only: no QuerySet cache of binaries, including during data migration.
    for pk in Model.objects.using(alias).order_by('pk').values_list('pk', flat=True).iterator(chunk_size=1):
        with transaction.atomic(using=alias):
            row = Model.objects.using(alias).select_for_update().defer('artifact').get(pk=pk)
            digest = hashlib.sha256()
            with schema_editor.connection.cursor() as cursor:
                cursor.execute('SELECT octet_length(artifact) FROM ml_models WHERE id = %s', [pk])
                size = cursor.fetchone()[0]
                for offset in range(1, size + 1, 1024 * 1024):
                    cursor.execute('SELECT substring(artifact FROM %s FOR %s) FROM ml_models WHERE id = %s',
                                   [offset, 1024 * 1024, pk])
                    digest.update(cursor.fetchone()[0])
                sha = digest.hexdigest()
                if row.metrics.get('artifact_sha256') not in (None, '', sha):
                    raise ValueError('Stored model checksum mismatch: ' + pk)
                # PostgreSQL copies bytea directly, not through the Python heap.
                if not Artifact.objects.using(alias).filter(pk=sha).exists():
                    cursor.execute('INSERT INTO inference_artifacts (sha256, data, created_at) '
                                   'SELECT %s, artifact, CURRENT_TIMESTAMP FROM ml_models WHERE id = %s '
                                   'ON CONFLICT (sha256) DO NOTHING', [sha, pk])
            Model.objects.using(alias).filter(pk=pk).update(
                artifact_sha256=sha, artifact_size=size,
                metrics={**row.metrics, 'artifact_sha256': sha})


class Migration(migrations.Migration):
    atomic = False
    dependencies = [('records', '0010_readreceipt')]
    operations = [
        migrations.AddField('mlmodel', 'artifact_sha256',
                            models.CharField(max_length=64, db_index=True, editable=False, default='')),
        migrations.AddField('mlmodel', 'artifact_size',
                            models.PositiveBigIntegerField(editable=False, default=0)),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]