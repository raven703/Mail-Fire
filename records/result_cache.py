"""Disposable signed result cache. Never authoritative, never cache failures."""
import json
import os

from records.workspace_cache import redis_request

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
