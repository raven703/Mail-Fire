"""Disposable signed result cache. Never authoritative, never cache failures."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import os
from time import monotonic, sleep

from records.workspace_cache import redis_request

STAGES = {"text": "Извлечение текста", "ocr": "OCR", "ml": "ML",
          "visual": "Визуальные детекторы", "static": "Статические детекторы"}
COUNTERS = ("requests", "hits", "misses", "calls")
_stats = ContextVar("attachment_cache_stats", default=None)

TTL = 3600
MAX_VALUE = 256 * 1024


def key(kind, revision, inputs):
    if not revision or os.getenv("MICE_ATTACHMENT_CACHE_ENABLED", "true").lower() != "true":
        return None
    try:
        from django.utils.crypto import salted_hmac

        serialized = json.dumps([revision, inputs], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return "attachment-result:" + kind + ":" + salted_hmac(
            "mice-attachment-result-v1", serialized, algorithm="sha256").hexdigest()
    except Exception:
        return None


def get(key):
    if not key:
        return None
    try:
        from django.conf import settings
        from django.core import signing

        raw = redis_request(settings.MICE_WORKSPACE_REDIS_URL, "GET", key)
        if raw is not None and len(raw) <= MAX_VALUE:
            return signing.loads(raw.decode("ascii"), salt=key, max_age=TTL)
    except Exception:
        pass
    return None


def put(key, value):
    if not key:
        return
    try:
        from django.conf import settings
        from django.core import signing

        # Bound uncompressed data as well as the actual Redis entry.
        if len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) > MAX_VALUE:
            return
        raw = signing.dumps(value, salt=key, compress=True)
        if len(raw) <= MAX_VALUE:
            redis_request(settings.MICE_WORKSPACE_REDIS_URL, "SET", key, raw, "EX", TTL)
    except Exception:
        pass


def reserve(key, seconds):
    """False means another worker is filling this entry. Redis outages fail open to OCR."""
    if not key:
        return None
    from uuid import uuid4
    from django.conf import settings

    token = uuid4().hex
    try:
        reply = redis_request(settings.MICE_WORKSPACE_REDIS_URL, "SET", key + ":lease", token, "NX", "EX", seconds)
        return token if reply == b"OK" else False
    except Exception:
        return None


def release(key, token):
    from django.conf import settings

    script = "if redis.call('GET',KEYS[1]) == ARGV[1] then redis.call('DEL',KEYS[1]) end return 'ok'"
    try:
        redis_request(settings.MICE_WORKSPACE_REDIS_URL, "EVAL", script, 1, key + ":lease", token)
    except Exception:
        pass  # The lease expires independently of the worker.


def tracked(function):
    @wraps(function)
    def run(*args, **kwargs):
        token = _stats.set({})
        try:
            return function(*args, **kwargs)
        finally:
            _stats.reset(token)
    return run


def statistics():
    return _stats.get() or {}


def record(stage, *, eligible, hit, called):
    stats = _stats.get()
    if stats is not None:
        for name, increment in zip(COUNTERS, (eligible, eligible and hit, eligible and not hit, called)):
            key = f"attachment_cache_{stage}_{name}"
            stats[key] = stats.get(key, 0) + int(bool(increment))


class CacheBusy(RuntimeError):
    pass


@contextmanager
def fill(key, *, lookup=None, seconds=720, wait=4):
    """Double-check after taking the existing Redis lease; fall open on outage."""
    lookup = lookup or (lambda: get(key))
    deadline = monotonic() + wait
    while True:
        previous = lookup()
        if previous is not None:
            yield previous, False
            return
        token = reserve(key, seconds)
        if token is not False:
            break
        if monotonic() >= deadline:
            raise CacheBusy("Attachment cache entry is being filled")
        sleep(0.25)
    try:
        yield lookup() if token else None, bool(token)
    finally:
        if token:
            release(key, token)


def reuse(key, stage, compute, complete):
    with fill(key) as (previous, owned):
        record(stage, eligible=bool(key), hit=previous is not None, called=previous is None)
        if previous is not None:
            return previous
        value = compute()
        if owned and complete(value):
            put(key, value)
        return value
