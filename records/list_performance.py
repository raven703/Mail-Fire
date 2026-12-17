"""Bounded workspace fragments; exact-snapshot conditional reuse, never evidence caching."""
from datetime import datetime, timezone
from functools import wraps
import logging
from time import perf_counter
from django.conf import settings
from django.core.cache import caches
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.http import HttpResponse
from django.utils.crypto import salted_hmac, constant_time_compare
from django.utils.functional import cached_property

logger = logging.getLogger(__name__)
FRAGMENT = "record-results"
NOTICES = ("bulk_training_notice", "incident_claim_notice")


def list_template(request, full, fragment):
    return fragment if getattr(request, "mice_list_fragment", False) else full


def _digest(value):
    return salted_hmac("mice.workspace.snapshot.v1", repr(value), algorithm="sha256").hexdigest()


class WorkspacePaginator(Paginator):
    """Reuse exact COUNT only within the same committed database snapshot."""
    def __init__(self, *args, request, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)

    @cached_property
    def count(self):
        token = getattr(self.request, "mice_list_count_token", None)
        if not token:
            return super().count
        key = "workspace-count:" + token
        try:
            found = caches["workspace"].get(key)
            if type(found) is int and found >= 0:
                return found
        except Exception:
            pass  # Cache availability never governs access or correctness.
        result = super().count
        try:
            caches["workspace"].set(key, result, timeout=15)
        except Exception:
            pass
        return result


class SQLTiming:
    def __init__(self):
        self.count = 0
        self.seconds = 0.0

    def __call__(self, execute, sql, params, many, context):
        start = perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            self.count += 1
            self.seconds += perf_counter() - start


def list_workspace(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        # The normal full-page route remains authoritative for navigation and
        # non-JavaScript clients. Prefetch cannot consume session notices.
        fragment = (request.method == "GET"
                    and request.headers.get("HX-Request") == "true"
                    and request.headers.get("HX-Target") == FRAGMENT
                    and request.GET.get("view") != "threads")
        request.mice_list_fragment = fragment
        request.mice_prefetch = fragment and request.headers.get("X-MICE-Prefetch") == "1"
        timing = SQLTiming()
        start = perf_counter()

        def run():
            from records.workspace import access
            from records.ui_filters import resolve_period, ROLLING_HOURS
            error = access(request)
            if error is not None:
                return error
            if not fragment:
                return view(request, *args, **kwargs)
            if request.mice_prefetch:
                # resolve_period honours this header. Do not write a different
                # session period for speculative requests.
                request.META["HTTP_X_MICE_PERIOD_POLL"] = "true"
            resolve_period(request)
            can_cache = (getattr(settings, "MICE_WORKSPACE_PREFETCH_ENABLED", True)
                         and connection.vendor == "postgresql"
                         and not connection.in_atomic_block
                         and not any(request.session.get(key) for key in NOTICES))
            if not can_cache:
                return view(request, *args, **kwargs)
            # All data and the validator are read in one consistent snapshot.
            # Unrelated database writes invalidate conservatively. Never reuse
            # a response across users, permission versions, sessions or filters.
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    cursor.execute("SELECT pg_current_snapshot()::text")
                    snapshot = cursor.fetchone()[0]
                if request.GET.get("range") in ROLLING_HOURS:
                    now = int(datetime.now(timezone.utc).timestamp())
                    request.mice_list_now = datetime.fromtimestamp(now - now % 5, timezone.utc)
                common = (snapshot, request.user.pk, request.user.access_version,
                          request.session.session_key, request.path, request.mice_list_now
                          if hasattr(request, "mice_list_now") else None)
                params = tuple(sorted((k, tuple(v)) for k, v in request.GET.lists()))
                token = _digest((common, params))
                request.mice_list_count_token = _digest((common, tuple(
                    (k, v) for k, v in params if k not in ("page", "page_size"))))
                supplied = request.headers.get("X-MICE-List-Token", "")
                if not request.mice_prefetch and supplied and constant_time_compare(supplied, token):
                    response = HttpResponse(status=204)
                    response["X-MICE-List-Cache"] = "validated"
                else:
                    response = view(request, *args, **kwargs)
                if response.status_code in (200, 204):
                    response["X-MICE-List-Token"] = token
                return response

        if getattr(settings, "MICE_WORKSPACE_SQL_TIMING", False):
            with connection.execute_wrapper(timing):
                response = run()
            elapsed = (perf_counter() - start) * 1000
            response["Server-Timing"] = (
                f"app;dur={elapsed:.1f}, sql;dur={timing.seconds * 1000:.1f}, "
                f"queries;desc=\"{timing.count}\"")
            logger.info("workspace route=%s duration_ms=%.1f sql_ms=%.1f queries=%d",
                        request.path, elapsed, timing.seconds * 1000, timing.count)
        else:
            response = run()
        return response
    return wrapped
