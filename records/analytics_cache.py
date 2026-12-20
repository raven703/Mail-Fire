"""Signed dashboard snapshots shared across web processes."""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.core import signing
from django.core.cache import caches
from django.db import connection, connections, transaction
from django.utils.crypto import salted_hmac

from records.workspace_cache import redis_request
from records.workspace_summary import projection_version

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analytics")
_lock = threading.Lock()
_pending = set()
TTL = 300


def cache_key(tab, period, user):
    scopes = ["incidents", "events", "cache"]
    if tab in ("summary", "investigations", "export"):
        scopes.append("decisions")
    if tab == "investigations":
        scopes.append("users")
    else:
        scopes.extend(["messages", "categories"])
    if tab not in ("violations", "investigations"):
        scopes.extend(["jobs", "contents", "analysis", "evaluations", "attachments", "settings", "policies"])
    if tab == "live":
        scopes.append("imports")
    with connection.cursor() as cursor:
        cursor.execute("SELECT scope, revision FROM mice_workspace_revisions WHERE scope=ANY(%s) ORDER BY scope",
                       [scopes])
        revisions = cursor.fetchall()
    access = (user.role, user.has_perm("identity.view_originals"), user.has_perm("identity.investigate"))
    token = (connection.settings_dict["NAME"], projection_version(), tab, period, access)
    namespace = salted_hmac("analytics", repr(token), algorithm="sha256").hexdigest()
    revision = salted_hmac(namespace, repr(revisions), algorithm="sha256").hexdigest()
    return "analytics:" + namespace + ":" + revision


def read(key):
    url = settings.MICE_WORKSPACE_REDIS_URL
    if url:
        try:
            raw = redis_request(url, "GET", key)
            if raw:
                return signing.loads(raw.decode("ascii"), salt=key, max_age=TTL)
        except (OSError, ValueError, signing.BadSignature):
            pass
    return caches["workspace"].get(key)


def write(key, entry):
    caches["workspace"].set(key, entry, TTL)
    url = settings.MICE_WORKSPACE_REDIS_URL
    if url:
        try:
            redis_request(url, "SET", key, signing.dumps(entry, salt=key, compress=True), "EX", TTL)
        except (OSError, ValueError):
            logger.warning("Analytics Redis unavailable", exc_info=True)


def fresh(entry, lifetime):
    return entry and time.time() - entry["updated"] < lifetime


def compute(key, lifetime, calculate, *, wait):
    # Serialize successive revisions of a busy period across web workers.
    namespace = key.split(":")[1]
    lock_id = int(namespace[:15], 16)
    nested = connection.in_atomic_block
    with transaction.atomic():
        with connection.cursor() as cursor:
            if not nested:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if wait:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])
            else:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_id])
                if not cursor.fetchone()[0]:
                    return None
        entry = read(key)
        if not fresh(entry, lifetime):
            entry = {"data": calculate(), "updated": time.time()}
            # Never publish data from an uncommitted outer transaction.
            if not nested:
                write(key, entry)
                # With a continuous stream of new mail the revision can change
                # faster than the calculation. Keep a labelled preview for the
                # same access scope and period, never for downloads.
                if not wait:
                    write(key.rsplit(":", 1)[0], entry)
        return entry


def refresh(key, lifetime, calculate):
    try:
        compute(key, lifetime, calculate, wait=False)
    except Exception:
        logger.exception("Dashboard calculation failed")
    finally:
        connections.close_all()
        with _lock:
            _pending.discard(key.split(":")[1])


def schedule(key, lifetime, calculate):
    with _lock:
        if key.split(":")[1] in _pending or len(_pending) >= 8:
            return
        _pending.add(key.split(":")[1])
    _executor.submit(refresh, key, lifetime, calculate)


def aggregate(key, lifetime, calculate, *, wait=False):
    entry = read(key)
    updating = not fresh(entry, lifetime)
    if updating and wait:
        return compute(key, lifetime, calculate, wait=True), False
    if updating:
        transaction.on_commit(lambda: schedule(key, lifetime, calculate))
        if entry is None:
            preview = read(key.rsplit(":", 1)[0])
            if fresh(preview, 30):
                entry = preview
    return entry, updating
