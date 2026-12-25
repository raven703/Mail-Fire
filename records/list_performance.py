"""Bounded workspace fragments with transactional dependency validation."""
from datetime import datetime, timezone
from functools import wraps
import logging
from time import perf_counter
from django.conf import settings
from django.core import signing
from records.workspace_cursor import seek_plan
from records.workspace_cache import get_count, set_count, get_fragment, set_fragment
from django.core.paginator import Paginator
from django.db import OperationalError, connection, transaction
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


def dependency_revision(cursor, request, view_name):
    # These are list dependencies, not all DB transactions. Summary warming,
    # metrics, audit records, unrelated jobs and other users' read receipts do
    # not change a list. Table-level dependencies also cover new filter matches.
    scopes = ['messages', 'incidents', 'events', 'policies', 'categories',
              'analysis', 'evaluations', 'jobs', 'settings', 'users', 'cache',
              'read:' + str(request.user.pk)]
    if view_name == 'messages':
        scopes.extend(('contents', 'attachments'))
    cursor.execute('SELECT scope, revision FROM mice_workspace_revisions '
                   'WHERE scope = ANY(%s) ORDER BY scope', [scopes])
    return tuple(cursor.fetchall())


class WorkspacePaginator(Paginator):
    """Reuse exact COUNT while transactional list dependencies remain unchanged."""
    def __init__(self, *args, request, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)

    @cached_property
    def count(self):
        token = getattr(self.request, "mice_list_count_token", None)
        if not token:
            return super().count
        key = "workspace-count:" + token
        config = getattr(self.request, "mice_workspace_options", None)
        found = get_count(key, config)
        if found is not None:
            return found
        result = super().count
        set_count(key, result, config)
        return result

    def get_page(self, number):
        token = getattr(self.request, "mice_list_count_token", None)
        params = self.request.GET
        if not token or params.get("sort", "date") != "date":
            return super().get_page(number)
        from django.core.paginator import PageNotAnInteger, EmptyPage
        try:
            number = self.validate_number(number)
        except PageNotAnInteger:
            number = 1
        except EmptyPage:
            number = self.num_pages
        order = params.get("order", "desc")
        cursor = params.get("cursor", "")
        page = None
        if cursor and len(cursor) <= 1024:
            try:
                payload = signing.loads(cursor, salt="mice.workspace.cursor.v1", max_age=15)
                if (payload["token"] == token and payload["page"] == number
                        and payload["size"] == self.per_page and payload["order"] == order
                        and payload["direction"] in ("next", "previous")):
                    backwards = payload["direction"] == "previous"
                    date = datetime.fromisoformat(payload["date"])
                    pk = payload["pk"]
                    date_op, pk_op, date_sort, pk_sort = seek_plan(order, backwards)
                    expected = min(self.per_page, self.count - (number - 1) * self.per_page)
                    # Two disjoint bounded ranges let the composite index seek
                    # on both columns even when thousands of dates are equal.
                    # A single OR can otherwise scan every preceding tie.
                    ordered = self.object_list.order_by(date_sort, pk_sort)
                    items = list(ordered.filter(created_at=date, **{"pk__" + pk_op: pk})[:expected])
                    if len(items) < expected:
                        items.extend(ordered.filter(**{"created_at__" + date_op: date})[:expected-len(items)])
                    if len(items) == expected:
                        if backwards:
                            items.reverse()
                        page = self._get_page(items, number, self)
            except (signing.BadSignature, KeyError, TypeError, ValueError):
                pass
        if page is None:
            page = super().get_page(number)
        page.object_list = list(page.object_list)
        def boundary_cursor(row, target, direction):
            return signing.dumps({"token": token, "page": target, "size": self.per_page,
                "order": order, "direction": direction, "date": row.created_at.isoformat(),
                "pk": str(row.pk)}, salt="mice.workspace.cursor.v1")
        if page.object_list:
            if page.has_next():
                page.next_cursor = boundary_cursor(page.object_list[-1], number + 1, "next")
            if page.has_previous():
                page.previous_cursor = boundary_cursor(page.object_list[0], number - 1, "previous")
        return page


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
        request.mice_list_live = fragment and request.headers.get("X-MICE-List-Live") == "1"
        timing = SQLTiming()
        start = perf_counter()
        from records.workspace_options import options
        from records.workspace import access
        denied = access(request)
        if denied is not None:
            return denied
        request.mice_workspace_options = options()

        def run():
            from records.workspace import access
            from records.ui_filters import resolve_period, ROLLING_HOURS
            error = access(request)
            if error is not None:
                return error
            if request.mice_prefetch and not request.mice_workspace_options["prefetch"]:
                return HttpResponse(status=204)
            if request.mice_prefetch or request.mice_list_live:
                # resolve_period honours this header. Do not write a different
                # session period for speculative requests.
                request.META["HTTP_X_MICE_PERIOD_POLL"] = "true"
            resolve_period(request)
            snapshot_available = connection.vendor == "postgresql" and not connection.in_atomic_block
            if not snapshot_available:
                return view(request, *args, **kwargs)
            can_cache = (request.mice_workspace_options["prefetch"]
                         and bool(getattr(request.session, "session_key", None))
                         and not any(request.session.get(key) for key in NOTICES))
            # All data and dependency revisions use one consistent snapshot.
            # Never reuse
            # a response across users, permission versions, sessions or filters.
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    if request.mice_prefetch:
                        cursor.execute("SET LOCAL statement_timeout = '400ms'")
                    elif request.mice_list_live:
                        cursor.execute("SET LOCAL statement_timeout = '1500ms'")
                    snapshot = dependency_revision(cursor, request, view.__name__)
                request.mice_list_projection = request.mice_workspace_options["projection"]
                if can_cache and request.GET.get("range") in ROLLING_HOURS:
                    now = int(datetime.now(timezone.utc).timestamp())
                    request.mice_list_now = datetime.fromtimestamp(now - now % 5, timezone.utc)
                from django.middleware.csrf import get_token
                from records.workspace_summary import projection_version
                get_token(request)
                common = (projection_version(),
                          snapshot, request.user.pk, request.user.access_version,
                          tuple(request.user.has_perm(p) for p in ("identity.access_mice",
                              "identity.investigate", "identity.view_originals")),
                          getattr(request.session, "session_key", None), request.META.get('CSRF_COOKIE'),
                          request.LANGUAGE_CODE if hasattr(request, 'LANGUAGE_CODE') else '',
                          request.path, request.mice_list_now
                          if hasattr(request, "mice_list_now") else None, request.mice_workspace_options)
                params = tuple(sorted((k, tuple(v)) for k, v in request.GET.lists() if k != "cursor"))
                token = _digest((common, params))
                if can_cache:
                    request.mice_list_count_token = _digest((common, tuple(
                        (k, v) for k, v in params if k not in ("page", "page_size"))))
                supplied = request.headers.get("X-MICE-List-Token", "")
                supplied_digest = ''
                if supplied and len(supplied) <= 1024:
                    try:
                        supplied_digest = signing.loads(supplied, salt='mice.workspace.fragment.v2',
                            max_age=request.mice_workspace_options['cache_ttl'])
                    except signing.BadSignature:
                        pass
                if fragment and can_cache and not request.mice_prefetch and isinstance(supplied_digest, str) and constant_time_compare(supplied_digest, token):
                    response = HttpResponse(status=204)
                    response["X-MICE-List-Cache"] = "validated"
                else:
                    html = get_fragment(token, request.mice_workspace_options) if fragment and can_cache else None
                    if html is not None:
                        response = HttpResponse(html)
                        response['X-MICE-List-Cache'] = 'hit'
                    else:
                        response = view(request, *args, **kwargs)
                        if fragment and can_cache and response.status_code == 200 and not response.has_header('HX-Redirect'):
                            set_fragment(token, response.content.decode(response.charset), request.mice_workspace_options)
                if fragment and can_cache and response.status_code in (200, 204):
                    response["X-MICE-List-Token"] = (supplied if response.status_code == 204 else
                        signing.dumps(token, salt='mice.workspace.fragment.v2'))
                return response

        def execute():
            try:
                return run()
            except OperationalError as error:
                if (request.mice_prefetch or request.mice_list_live) and getattr(error.__cause__, "sqlstate", None) == "57014":
                    return HttpResponse(status=429)
                raise

        if request.mice_workspace_options["sql_timing"]:
            with connection.execute_wrapper(timing):
                response = execute()
            elapsed = (perf_counter() - start) * 1000
            response["Server-Timing"] = (
                f"app;dur={elapsed:.1f}, sql;dur={timing.seconds * 1000:.1f}, "
                f"queries;desc=\"{timing.count}\"")
            logger.info("workspace route=%s duration_ms=%.1f sql_ms=%.1f queries=%d",
                        request.path, elapsed, timing.seconds * 1000, timing.count)
        else:
            response = execute()
        return response
    return wrapped
