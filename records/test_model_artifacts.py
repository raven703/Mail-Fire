import hashlib
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from pipeline.inference import route
from records.models import Category, InferenceArtifact, MLModel


class ModelArtifactTests(TestCase):
    def test_create_registers_and_updates_identity_atomically(self):
        raw = b'trusted-model'
        model = MLModel.objects.create(name='test', artifact=raw, metrics={})
        self.assertEqual(model.artifact_sha256, hashlib.sha256(raw).hexdigest())
        self.assertEqual(model.artifact_size, len(raw))
        self.assertEqual(bytes(InferenceArtifact.objects.get(pk=model.artifact_sha256).data), raw)
        self.assertEqual(model.metrics['artifact_sha256'], model.artifact_sha256)
        with CaptureQueriesContext(connection) as queries:
            model.active = True
            model.save(update_fields=['active'])
        self.assertFalse(any('inference_artifacts' in q['sql'] for q in queries))

    def test_bad_checksum_rolls_back_model_and_artifact(self):
        with self.assertRaises(ValueError):
            MLModel.objects.create(name='bad', artifact=b'bad', metrics={'artifact_sha256': 'a' * 64})
        self.assertEqual(MLModel.objects.count(), 0)
        self.assertEqual(InferenceArtifact.objects.count(), 0)

    def test_artifact_cache_hit_performs_no_sql_and_survives_model_deletion(self):
        from app.model_cache import ArtifactRef, cache
        cache.clear()
        self.addCleanup(cache.clear)
        model = MLModel.objects.create(name='snapshot', artifact=b'persisted', metrics={})
        ref = ArtifactRef(model.artifact_sha256, model.artifact_size)
        with self.assertNumQueries(1):
            with cache.use(ref, 'test', lambda data: len(data)) as decoded:
                self.assertEqual(decoded, 9)
        model.delete()
        with self.assertNumQueries(0):
            with cache.use(ref, 'test', lambda data: self.fail('unexpected reload')) as decoded:
                self.assertEqual(decoded, 9)
        cache.clear()
        with cache.use(ref, 'test', lambda data: len(data)) as decoded:
            self.assertEqual(decoded, 9)

    def test_backfill_is_bounded_idempotent_and_preserves_old_jobs(self):
        model = MLModel.objects.create(name='old', artifact=b'legacy', metrics={})
        InferenceArtifact.objects.all().delete()
        MLModel.objects.filter(pk=model.pk).update(artifact_sha256='', artifact_size=0, metrics={})
        migration = import_module('records.migrations.0011_model_artifact_identity')
        for _ in range(2):
            migration.backfill(apps, SimpleNamespace(connection=connection))
        model.refresh_from_db()
        self.assertEqual(model.artifact_size, 6)
        self.assertEqual(InferenceArtifact.objects.count(), 1)

    def test_snapshot_reads_metadata_only_with_many_unused_models(self):
        category = Category.objects.create(pk='cache-test', name='Cache test')
        selected = MLModel.objects.create(name='selected', category=category, engine='rubert',
            artifact=b'selected', metrics={}, eligible=True, active=False)
        active = MLModel.objects.create(name='active', artifact=b'active', metrics={}, active=True)
        for index in range(40):
            MLModel.objects.create(name=f'unused-{index}', artifact=b'x' * 1024,
                                   metrics={}, eligible=True, active=False)
        rule = {'id': 'selected', 'kind': 'ml', 'config': {'model_sha256': selected.artifact_sha256}}
        message = SimpleNamespace(pk='message', content_id='content', content=SimpleNamespace(
            analysis={'configuration_snapshot': {'groups': [{'rules': [rule]}]}}))
        with patch.dict('os.environ', {'MICE_ML_INFERENCE_ENABLED': 'true'}, clear=True), \
             patch('policy_engine.service.request_evaluation'), patch('pipeline.inference.enqueue') as enqueue, \
             CaptureQueriesContext(connection) as queries:
            route(message, 'test')
        snapshot = enqueue.call_args.args[1]['snapshot']
        self.assertEqual({m['id'] for m in snapshot['models']}, {selected.pk, active.pk})
        for query in queries:
            sql = query['sql']
            self.assertNotIn('"ml_models"."artifact"', sql)
            self.assertNotIn('inference_artifacts', sql)

    def test_repair_after_raw_fixture_restore_is_idempotent(self):
        from django.core import serializers
        from records.model_artifacts import repair_missing_artifacts

        model = MLModel.objects.create(name='transfer', artifact=b'transferred',
                                       metrics={}, active=True, eligible=True)
        pk, sha = model.pk, model.artifact_sha256
        fixture = serializers.serialize('json', [model])
        model.delete()
        InferenceArtifact.objects.all().delete()
        for obj in serializers.deserialize('json', fixture):
            obj.save()
        self.assertFalse(InferenceArtifact.objects.exists())
        self.assertEqual(repair_missing_artifacts(), 1)
        self.assertEqual(repair_missing_artifacts(), 0)
        restored = MLModel.objects.get(pk=pk)
        self.assertTrue(restored.active and restored.eligible)
        self.assertEqual(restored.artifact_sha256, sha)
        self.assertEqual(bytes(InferenceArtifact.objects.get(pk=sha).data), b'transferred')

    def test_repair_rejects_mismatched_identity(self):
        from records.model_artifacts import repair_missing_artifacts

        model = MLModel.objects.create(name='bad', artifact=b'original', metrics={})
        InferenceArtifact.objects.all().delete()
        MLModel.objects.filter(pk=model.pk).update(artifact=b'changed')
        with self.assertRaisesRegex(ValueError, 'checksum or size mismatch'):
            repair_missing_artifacts()
        self.assertFalse(InferenceArtifact.objects.exists())

    def test_missing_snapshot_artifact_has_specific_error(self):
        from app.model_cache import ArtifactRef, ModelArtifactMissing

        with self.assertRaises(ModelArtifactMissing):
            ArtifactRef('a' * 64, 10).read()
