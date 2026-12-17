"""Optional private Redis scalar cache, no application dependencies or pickle.

Only signed exact-count values and opaque HMAC keys cross the network.
The isolated Redis overlay is disposable; local cache and PostgreSQL are fallbacks.
"""
import socket
import re
from time import monotonic
from urllib.parse import urlsplit

MAX_REPLY = 65536
KEY = re.compile(r"workspace-count:[0-9a-f]{64}\Z")
_configured = None


def encode_command(*parts):
    encoded = [str(part).encode("ascii") for part in parts]
    return (b"*" + str(len(encoded)).encode() + b"\r\n" +
            b"".join(b"$" + str(len(part)).encode() + b"\r\n" + part + b"\r\n"
                     for part in encoded))


def read_reply(stream):
    line = stream.readline(256)
    if not line.endswith(b"\r\n"):
        raise ValueError("Invalid Redis reply")
    kind, body = line[:1], line[1:-2]
    if kind == b"$":
        length = int(body)
        if length == -1:
            return None
        if not 0 <= length <= MAX_REPLY:
            raise ValueError("Redis reply too large")
        result = stream.read(length)
        if len(result) != length or stream.read(2) != b"\r\n":
            raise ValueError("Incomplete Redis reply")
        return result
    if kind == b"+":
        return body
    raise ValueError("Unexpected Redis reply")


def redis_request(url, *parts):
    # This intentionally accepts only an isolated, trusted Compose network,
    # no credentials, arbitrary DB selections or externally configured TLS.
    address = urlsplit(url)
    if (address.scheme != "redis" or address.hostname != "workspace-cache"
            or address.username or address.password or address.path not in ("", "/", "/0")
            or address.query or address.fragment or address.port not in (None, 6379)):
        raise ValueError("Unsupported workspace cache endpoint")
    with socket.create_connection(("workspace-cache", 6379), timeout=0.075) as sock:
        sock.settimeout(0.075)
        sock.sendall(encode_command(*parts))
        with sock.makefile("rb") as stream:
            return read_reply(stream)


def get_count(key, config=None):
    from django.conf import settings
    from django.core.cache import caches
    from django.core import signing
    if not KEY.fullmatch(key):
        return None
    try:
        local = caches["workspace"].get(key)
        if type(local) is int and local >= 0:
            return local
    except Exception:
        pass
    config = config or {}
    ttl = max(1, min(15, config.get("cache_ttl", 15)))
    if settings.MICE_WORKSPACE_REDIS_URL and config.get("redis_enabled", True):
        try:
            raw = redis_request(settings.MICE_WORKSPACE_REDIS_URL, "GET", key)
            if raw is not None:
                value = signing.loads(raw.decode("ascii"), salt=key, max_age=ttl)
                if type(value) is int and value >= 0:
                    return value
        except Exception:
            pass
    return None


def set_count(key, value, config=None):
    from django.conf import settings
    from django.core.cache import caches
    from django.core import signing
    if not KEY.fullmatch(key) or type(value) is not int or value < 0:
        return
    config = config or {}
    ttl = max(1, min(15, config.get("cache_ttl", 15)))
    try:
        caches["workspace"].set(key, value, timeout=ttl)
    except Exception:
        pass
    if settings.MICE_WORKSPACE_REDIS_URL and config.get("redis_enabled", True):
        try:
            configure(config)
            redis_request(settings.MICE_WORKSPACE_REDIS_URL, "SET", key,
                          signing.dumps(value, salt=key), "EX", ttl)
        except Exception:
            pass


def configure(config):
    """Reapply the bounded data budget after Redis restart; never change persistence."""
    global _configured
    from django.conf import settings
    memory = max(32, min(256, config.get("redis_memory", 256)))
    identity = (settings.MICE_WORKSPACE_REDIS_URL, memory)
    now = monotonic()
    if _configured and _configured[0] == identity and now - _configured[1] < 30:
        return
    redis_request(identity[0], "CONFIG", "SET", "maxmemory", f"{memory}mb")
    _configured = (identity, now)


def clear_cache():
    from django.conf import settings
    from django.core.cache import caches
    caches["workspace"].clear()
    if settings.MICE_WORKSPACE_REDIS_URL:
        try:
            # Dedicated disposable service, DB 0 only; never use the broker DB.
            redis_request(settings.MICE_WORKSPACE_REDIS_URL, "FLUSHDB", "ASYNC")
        except Exception:
            return False
    return True


def redis_stats():
    from django.conf import settings
    url = settings.MICE_WORKSPACE_REDIS_URL
    if not url:
        return {"configured": False, "available": False}
    stats = {"configured": True, "available": False}
    fields = {"used_memory", "maxmemory", "keyspace_hits", "keyspace_misses", "evicted_keys"}
    try:
        data = redis_request(url, "INFO")
        for line in data.decode("ascii").splitlines():
            name, sep, value = line.partition(":")
            if sep and name in fields and value.isdecimal():
                stats[name] = int(value)
        stats["available"] = True
    except Exception:
        pass
    return stats
