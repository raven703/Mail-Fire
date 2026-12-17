"""Category compatibility from immutable, trusted classifier artifacts.

Training metrics are informational: legacy labels may be absent or stale.
Never deserialize user uploads here; these are internally trained artifacts.
"""
import pickle
import hashlib
from collections import OrderedDict
from threading import RLock

_classes = OrderedDict()
_lock = RLock()


def supported_classes(model):
    """Small SHA-keyed metadata cache, independent of decoded-model eviction."""
    from app.model_cache import ArtifactRef, cache
    sha = (model.artifact.sha256 if isinstance(model.artifact, ArtifactRef)
           else hashlib.sha256(bytes(model.artifact)).hexdigest())
    with _lock:
        if sha in _classes:
            _classes.move_to_end(sha)
            return _classes[sha]
        with cache.use(model.artifact, 'tfidf', pickle.loads) as artifact:
            labels = artifact['labels']
            thresholds = artifact['thresholds']
            if (not isinstance(labels, (list, tuple)) or not labels
                    or any(not isinstance(label, str) for label in labels)
                    or len(labels) != len(thresholds) or len(set(labels)) != len(labels)):
                raise ValueError('Invalid TF-IDF category contract')
            classifier = artifact['pipeline'].named_steps['classifier']
            if len(classifier.estimators_) != len(labels):
                raise ValueError('TF-IDF class count mismatch')
            result = frozenset(labels)
        _classes[sha] = result
        if len(_classes) > 256:
            _classes.popitem(last=False)
        return result


def supports_category(model, category_id):
    if model.engine != 'tfidf':
        return model.category_id == category_id
    if model.category_id is not None:
        return False
    return category_id in supported_classes(model)