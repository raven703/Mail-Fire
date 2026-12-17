"""Contract checks without inference, Django or application data."""
import pickle
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.ml_compatibility import supports_category


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        from app.ml_compatibility import _classes
        _classes.clear()

    def test_metadata_survives_decoded_model_eviction(self):
        from app.model_cache import cache
        model = self.model()
        self.assertTrue(supports_category(model, 'SUPPORTED'))
        cache.clear()
        with patch.object(cache, 'use', side_effect=AssertionError('reloaded')):
            self.assertFalse(supports_category(model, 'OTHER'))
            self.assertTrue(supports_category(model, 'SUPPORTED'))

    def model(self, labels=('SUPPORTED',), metrics=None, count=1):
        artifact = {'labels': list(labels), 'thresholds': [.5] * len(labels),
                    'pipeline': SimpleNamespace(named_steps={
                        'classifier': SimpleNamespace(estimators_=[None] * count)})}
        return SimpleNamespace(engine='tfidf', category_id=None,
                               metrics=metrics or {}, artifact=pickle.dumps(artifact))

    def test_artifact_not_metrics_is_authoritative(self):
        model = self.model(metrics={'labels': ['UNSUPPORTED']})
        self.assertTrue(supports_category(model, 'SUPPORTED'))
        self.assertFalse(supports_category(model, 'UNSUPPORTED'))

    def test_invalid_contract_is_not_optional_absence(self):
        with self.assertRaises(ValueError):
            supports_category(self.model(count=2), 'SUPPORTED')

    def test_binary_model_is_category_specific(self):
        model = SimpleNamespace(engine='rubert', category_id='SUPPORTED')
        self.assertTrue(supports_category(model, 'SUPPORTED'))
        self.assertFalse(supports_category(model, 'OTHER'))