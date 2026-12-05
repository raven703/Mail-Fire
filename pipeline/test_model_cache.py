import hashlib
import os
import pickle
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from app.model_cache import ArtifactRef, ModelCache, cache


class ModelCacheTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        cache.metrics.clear()
        self.addCleanup(cache.clear)

    def test_twenty_letters_alternating_three_models_read_only_on_miss(self):
        local = ModelCache()
        raw = {hashlib.sha256(bytes([i]) * 1024).hexdigest(): bytes([i]) * 1024 for i in range(3)}
        reads, loads = [], []

        def read(ref):
            reads.append(ref.sha256)
            return raw[ref.sha256]

        def loader(data):
            loads.append(1)
            return len(data)

        with patch.object(ArtifactRef, 'read', read):
            for _ in range(20):
                for digest in raw:
                    with local.use(ArtifactRef(digest, 1024), 'test', loader) as value:
                        self.assertEqual(value, 1024)
        self.assertEqual(len(reads), 3)
        self.assertEqual(len(loads), 3)
        self.assertEqual(local.stats()['hits'], 57)
        self.assertTrue(all(isinstance(key[1], str) for key in local.entries))

    def test_eviction_happens_before_next_loader_and_archive_not_retained(self):
        local = ModelCache()
        with patch.dict(os.environ, {'MICE_MODEL_CACHE_MB': '1', 'MICE_MODEL_CACHE_RESERVE_FACTOR': '4'}):
            for value in (b'a', b'b'):
                raw = value * (200 * 1024)
                def loader(data):
                    self.assertFalse(local.entries)
                    return SimpleNamespace(name=value.decode())
                with local.use(raw, 'test', loader):
                    pass
        self.assertEqual(local.stats()['evictions'], 1)
        self.assertEqual(len(local.entries), 1)
        self.assertIsInstance(next(iter(local.entries.values()))[0], SimpleNamespace)

    def test_corruption_and_over_budget_fail_without_admission(self):
        local = ModelCache()
        with patch.object(ArtifactRef, 'read', return_value=b'corrupt'):
            with self.assertRaisesRegex(ValueError, 'checksum'):
                with local.use(ArtifactRef('a' * 64, 7), 'test', lambda data: data):
                    pass
        self.assertFalse(local.entries)
        with patch.dict(os.environ, {'MICE_MODEL_CACHE_MB': '0'}):
            with local.use(b'test', 'test', lambda data: 'uncached') as value:
                self.assertEqual(value, 'uncached')
        self.assertFalse(local.entries)
        self.assertEqual(local.metrics['uncached_loads'], 1)

    def test_failed_load_is_not_cached_and_can_be_retried(self):
        local = ModelCache()
        def broken(data):
            raise ValueError('bad archive')
        with self.assertRaisesRegex(ValueError, 'bad archive'):
            with local.use(b'test', 'test', broken):
                pass
        self.assertFalse(local.entries)
        with local.use(b'test', 'test', lambda data: 'loaded') as value:
            self.assertEqual(value, 'loaded')

    def test_tfidf_deserializes_once_and_keeps_scores(self):
        import numpy as np
        from app.ml import infer
        raw = b'trusted pickle'
        model = {'pipeline': SimpleNamespace(predict_proba=lambda texts: np.array([[.25, .75]])),
                 'labels': ['a', 'b'], 'thresholds': [.3, .7]}
        with patch.object(pickle, 'loads', return_value=model) as loads:
            cold = infer(raw, 'letter')
            self.assertEqual(infer(raw, 'letter'), cold)
        self.assertEqual(loads.call_count, 1)
        self.assertEqual([p['matched'] for p in cold], [False, True])