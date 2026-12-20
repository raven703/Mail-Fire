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
from records.workspace_summary import SUMMARY_VERSION

logger = logging.getLogger(__name__)
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analytics")
_lock = threading.Lock()
_pending = set()
TTL = 300
PREVIEW_TTL = 86400


def cache_key(tab, period, user, *, shared=None):
    scopes = ["incidents", "events"]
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
    scopes.extend(["analytics_removed", "cache"])
    with connection.cursor() as cursor:
        cursor.execute("SELECT scope, revision FROM mice_workspace_revisions WHERE scope=ANY(%s) ORDER BY scope",
                       [scopes])
        revisions = cursor.fetchall()
    hard = tuple(pair for pair in revisions if pair[0] in ("analytics_removed", "cache"))
    access = (user.pk, user.access_version, user.role, user.has_perm("identity.view_originals"), user.has_perm("identity.investigate"))
    def make_key(name, dependencies):
        token = (connection.settings_dict["NAME"], SUMMARY_VERSION, name, period, access, hard)
        namespace = salted_hmac("analytics", repr(token), algorithm="sha256").hexdigest()
        revision = salted_hmac(namespace, repr(dependencies), algorithm="sha256").hexdigest()
        return "analytics:" + namespace + ":" + revision

    if shared is not None:
        shared["breakdown"] = make_key("breakdown", [r for r in revisions if r[0] in ("incidents", "categories")])
        if tab != "violations":
            shared["flow"] = make_key("flow", [r for r in revisions if r[0] != "decisions"])
    return make_key(tab, revisions)


def read(key, ttl=TTL):
    url = settings.MICE_WORKSPACE_REDIS_URL
    if url:
        try:
            raw = redis_request(url, "GET", key)
            if raw:
                return signing.loads(raw.decode("ascii"), salt=key, max_age=ttl)
        except (OSError, ValueError, signing.BadSignature):
            pass
    return caches["workspace"].get(key)


def write(key, entry, ttl=TTL):
    caches["workspace"].set(key, entry, ttl)
    url = settings.MICE_WORKSPACE_REDIS_URL
    if url:
        try:
            redis_request(url, "SET", key, signing.dumps(entry, salt=key, compress=True), "EX", ttl)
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
                    write(key.rsplit(":", 1)[0], entry, PREVIEW_TTL)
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


def shared_result(key, calculate):
    """Reuse exact-period components inside the worker's read-only transaction."""
    entry = read(key)
    if entry is None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [-int(key[-15:], 16)])
        entry = read(key)
        if entry is None:
            entry = {"data": calculate(), "updated": time.time()}
            write(key, entry)
    return entry["data"]


def aggregate(key, lifetime, calculate, *, wait=False, live=False):
    entry = read(key)
    updating = not fresh(entry, lifetime)
    if updating and wait:
        return compute(key, lifetime, calculate, wait=True), False
    if updating:
        transaction.on_commit(lambda: schedule(key, lifetime, calculate))
        if entry is None:
            preview = read(key.rsplit(":", 1)[0], PREVIEW_TTL)
            if fresh(preview, 30 if live else PREVIEW_TTL):
                entry = preview
    return entry, updating
