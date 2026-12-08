"""Process-local, byte-budgeted decoded models. No archives in cache keys/values.

The lock covers prediction too: eviction cannot invalidate an in-use model.
Each prefork worker owns its budget; configure it below the container's limit.
"""
from collections import Counter, OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
import gc
import hashlib
import logging
import os
import resource
import threading
import time

logger = logging.getLogger(__name__)
from app.model_limits import MAX_ARTIFACT


class ModelArtifactMissing(ValueError):
    """The immutable artifact referenced by an inference snapshot is absent."""


@dataclass(frozen=True)
class ArtifactRef:
    sha256: str
    size: int

    def read(self):
        # Called only by the inference worker on a decoded-cache miss.
        from records.models import InferenceArtifact
        started = time.monotonic()
        try:
            raw = InferenceArtifact.objects.values_list('data', flat=True).get(pk=self.sha256)
        except InferenceArtifact.DoesNotExist as exc:
            logger.error('Missing inference artifact sha256=%s; run repair_model_artifacts', self.sha256)
            raise ModelArtifactMissing('Missing inference artifact: ' + self.sha256) from exc
        raw = bytes(raw)
        if len(raw) > MAX_ARTIFACT:
            raise ValueError('Model exceeds artifact size limit')
        cache.metrics['artifact_queries'] += 1
        cache.metrics['artifact_bytes'] += len(raw)
        cache.metrics['artifact_read_seconds'] += time.monotonic() - started
        if self.size and len(raw) != self.size:
            raise ValueError('Snapshot artifact size mismatch')
        return raw


class ModelCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.metrics = Counter()
        self.lock = threading.RLock()

    def clear(self):
        with self.lock:
            self.entries.clear()
            gc.collect()

    def stats(self):
        with self.lock:
            return {**self.metrics, 'models': len(self.entries),
                    'reserved_bytes': sum(size for _, size in self.entries.values()),
                    'peak_rss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024}

    @contextmanager
    def use(self, source, engine, loader):
        started = time.monotonic()
        if isinstance(source, ArtifactRef):
            sha, size = source.sha256, source.size
        else:
            size = len(source)
            sha = hashlib.sha256(source).hexdigest()
        if not 0 < size <= MAX_ARTIFACT:
            raise ValueError('Invalid model artifact size')
        key = (engine, sha)
        with self.lock:
            if key in self.entries:
                self.metrics['hits'] += 1
                self.entries.move_to_end(key)
            else:
                self.metrics['misses'] += 1
                budget = int(os.environ.get('MICE_MODEL_CACHE_MB', '1024')) * 1024 * 1024
                # Conservative admission reservation includes loading transients.
                # Not an RSS hard limit: dependencies/allocators have their own RAM.
                reserve = size * int(os.environ.get('MICE_MODEL_CACHE_RESERVE_FACTOR', '4'))
                if budget < 0 or reserve <= 0:
                    raise ValueError('Invalid cache memory budget')
                # The budget controls residency, not detector eligibility. An
                # oversized model runs uncached after evicting other models.
                admit = reserve <= budget
                while self.entries and sum(s for _, s in self.entries.values()) + reserve > budget:
                    self.entries.popitem(last=False)
                    self.metrics['evictions'] += 1
                gc.collect()  # Release the previous heavy model BEFORE loading bytes.
                # glibc/PyTorch CPU arenas may otherwise keep freed pages resident.
                # Best effort only; cache correctness does not depend on libc.
                try:
                    import ctypes
                    trim = ctypes.CDLL(None).malloc_trim
                    trim(0)
                except (AttributeError, OSError):
                    pass
                raw = source.read() if isinstance(source, ArtifactRef) else source
                if len(raw) > MAX_ARTIFACT or (isinstance(source, ArtifactRef)
                                              and hashlib.sha256(raw).hexdigest() != sha):
                    raise ValueError('Snapshot artifact checksum mismatch')
                load_started = time.monotonic()
                try:
                    value = loader(raw)
                finally:
                    del raw
                self.metrics['loads'] += 1
                self.metrics['load_seconds'] += time.monotonic() - load_started
                if not admit:
                    self.metrics['uncached_loads'] += 1
                    try:
                        yield value
                    finally:
                        del value
                        gc.collect()
                        logger.info('ml_model_cache uncached engine=%s sha256=%s stats=%s',
                                    engine, sha, self.stats())
                    return
                self.entries[key] = (value, reserve)
                del value
            try:
                yield self.entries[key][0]
            finally:
                self.metrics['inference_seconds'] += time.monotonic() - started
                logger.info('ml_model_cache engine=%s sha256=%s stats=%s', engine, sha, self.stats())


cache = ModelCache()