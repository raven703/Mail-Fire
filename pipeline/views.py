from pathlib import Path
from urllib.parse import urlencode

from django.core.paginator import Paginator

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.http import JsonResponse
from django.shortcuts import redirect, render
from uuid import UUID
from django.views.decorators.http import require_GET, require_POST

from pipeline.config import TECHNICAL_RETENTION_KIND
from pipeline.models import WorkItem
from pipeline.job_display import (STATUS_LABELS, QUEUE_LABELS, KIND_LABELS,
                                  choices, decorate_jobs, stage_groups)
from pipeline.monitoring import (database_snapshot, flow_snapshot, flow_summary, snapshot, stage_snapshot,
                                 STAGE_PERIODS, stage_period, stage_cutoff)
from pipeline.resource_history import resource_overview, service_series
from pipeline.services import cancel, retry
from records.models import Audit, Diagnostic

STAGE_COLUMNS = (("kind_label", "Этап"), ("pending", "Ожидают"), ("running", "В работе"),
                 ("oldest_seconds", "Старейшее"), ("expired", "Просрочено"),
                 ("done", "Готово"), ("dead", "Ошибки"), ("cancelled", "Отменено"),
                 ("rate", "Готово/ч"), ("average_seconds", "Среднее"),
                 ("p95_seconds", "p95"), ("wait_seconds", "Ожидание"))
TABS = (
    ("queues", "Очереди"), ("jobs", "Задания"), ("flow", "Почтовый поток"),
    ("resources", "Ресурсы"), ("database", "PostgreSQL"),
)


def denied(request, admin=False):
    if not request.user.is_authenticated:
        return JsonResponse({"detail": "Требуется вход"}, status=401)
    if not request.user.has_perm("identity.administer" if admin else "identity.access_mice"):
        return JsonResponse({"detail": "Недостаточно прав"}, status=403)
    return None


@require_GET
def monitor_api(request):
    error = denied(request)
    return error if error is not None else JsonResponse(snapshot())


@require_GET
def operations(request):
    if not request.user.is_authenticated:
        return redirect("login-page")
    error = denied(request)
    if error is not None:
        return error
    status, queue = request.GET.get("status", ""), request.GET.get("queue", "")
    tab = request.GET.get("tab", "jobs" if status or queue or request.GET.get("kind") else "queues")
    if tab not in dict(TABS):
        tab = "queues"
    admin = request.user.has_perm("identity.administer")
    context = {"tab": tab, "tabs": TABS, "can_administer": admin}
    try:
        context["product_version"] = (Path(settings.BASE_DIR) / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        context["product_version"] = "неизвестна"
    if tab == "queues":
        period = stage_period(request.GET.get("period"), stage_period(request.COOKIES.get("mice_stage_period")))
        sort = request.GET.get("sort", "kind_label")
        if sort not in dict(STAGE_COLUMNS):
            sort = "kind_label"
        direction = "desc" if request.GET.get("direction") == "desc" else "asc"
        query = {"tab": "queues", "period": period, "sort": sort, "direction": direction}
        monitor = snapshot()
        for row in monitor["queues"]:
            row["label"] = QUEUE_LABELS.get(row["name"], row["name"])
        stages, maintenance_stages = stage_groups(stage_snapshot(period))
        for rows in (stages, maintenance_stages):
            present = [row for row in rows if row.get(sort) is not None]
            missing = [row for row in rows if row.get(sort) is None]
            present.sort(key=lambda row: row[sort], reverse=direction == "desc")
            rows[:] = present + missing
        columns = [{"key": key, "label": label,
                    "query": urlencode(query | {"sort": key, "direction":
                          "desc" if sort == key and direction == "asc" else "asc"}),
                    "aria_sort": ("ascending" if direction == "asc" else "descending") if sort == key else "none"}
                   for key, label in STAGE_COLUMNS]
        context.update(monitor=monitor, stages=stages, maintenance_stages=maintenance_stages,
                       stage_period=period, stage_columns=columns, stage_query=urlencode(query),
                       stage_periods=[(key, label, urlencode(query | {"period": key})) for key, label in STAGE_PERIODS],
                       stage_dead_total=sum(row["dead"] for row in stages + maintenance_stages),
                       maintenance_attention=any(row["dead"] or row["expired"] for row in maintenance_stages))
    elif tab == "flow":
        context.update(flow=flow_snapshot(), flow_summary=flow_summary())
    elif tab == "resources":
        context["resource_history"] = service_series()
        context["resource_overview"] = resource_overview(context["resource_history"])
    elif tab == "database" and admin:
        context["database"] = database_snapshot()
        from records.workspace_summary import summary_stats
        context["workspace_summary"] = summary_stats()
        from records.workspace_cache import redis_stats
        context["workspace_redis"] = redis_stats()
        from records.models import Metric
        context["workspace_warm"] = Metric.objects.filter(service="workspace-warm").order_by("-created_at").first()
    elif tab == "jobs":
        if admin:
            context["retry_result"] = request.session.pop("job_retry_result", None)
        kind = request.GET.get("kind", "")
        scope = request.GET.get("scope", "all" if queue or kind else "relevant")
        if scope not in {"relevant", "all", "maintenance"}:
            scope = "relevant"
        period = stage_period(request.GET.get("period"), "all")
        now = timezone.now()
        cutoff = stage_cutoff(period, now)
        overdue = request.GET.get("overdue") == "1"
        jobs = WorkItem.objects.order_by("-created_at", "-pk")
        if cutoff:
            jobs = jobs.filter(Q(status__in=["PENDING", "RUNNING"]) | Q(finished_at__gte=cutoff))
        if overdue:
            jobs = jobs.filter(status="RUNNING", deadline__lt=now)
        if status == "active":
            jobs = jobs.filter(status__in=[WorkItem.Status.PENDING, WorkItem.Status.RUNNING])
        elif status:
            jobs = jobs.filter(status=status)
        if queue:
            jobs = jobs.filter(queue=queue)
        if kind:
            jobs = jobs.filter(kind=kind)
        if scope == "maintenance":
            jobs = jobs.filter(queue="maintenance")
        elif scope == "relevant":
            jobs = jobs.exclude(queue="maintenance", status=WorkItem.Status.DONE)
        filters = {"tab": "jobs", "status": status, "queue": queue, "kind": kind, "scope": scope, "period": period, "overdue": "1" if overdue else ""}
        page = Paginator(jobs, 100).get_page(request.GET.get("page"))
        rows = list(page.object_list)
        decorate_jobs(rows)
        page.object_list = rows
        context.update(jobs=rows, page=page, job_filters=filters,
                       pagination_query=urlencode(filters), period_choices=STAGE_PERIODS,
                       status_choices=[("active", "Активные (ожидают / в работе)")] +
                           choices(STATUS_LABELS, status if status != "active" else ""),
                       queue_choices=choices(QUEUE_LABELS, queue),
                       kind_choices=choices(KIND_LABELS, kind),
                       retry_selected_available=any(job.retryable and job.kind != TECHNICAL_RETENTION_KIND for job in rows),
                       diagnostics=Diagnostic.objects.order_by("-created_at").values(
                           "created_at", "service", "level", "event",
                       )[:30])
    response = render(request, "pipeline/operations.html", context)
    if tab == "queues" and request.GET.get("period") in dict(STAGE_PERIODS):
        response.set_cookie("mice_stage_period", period, max_age=31536000, samesite="Lax")
    return response


def jobs_return_url(request, default_status=""):
    # Return only to this page, never to a user-provided external URL.
    filters = {"tab": "jobs"}
    if default_status:
        filters["status"] = default_status
    for key in ("status", "queue", "kind", "scope", "period", "overdue"):
        value = request.POST.get("filter_" + key)
        if value is not None:
            filters[key] = value[:80]
    return "/operations/?" + urlencode(filters)


@require_POST
@transaction.atomic
def control(request, job_id, action):
    error = denied(request, admin=True)
    if error is not None:
        return error
    try:
        if action not in {"retry", "cancel"}:
            return JsonResponse({"detail": "Неизвестное действие"}, status=404)
        job = (retry if action == "retry" else cancel)(job_id)
    except WorkItem.DoesNotExist:
        return JsonResponse({"detail": "Задание не найдено"}, status=404)
    except ValueError as exc:
        return JsonResponse({"detail": str(exc)}, status=409)
    Audit.objects.create(actor=request.user.pk, action="job_" + action, target=str(job.pk))
    if request.POST.get("return") == "operations":
        return redirect(jobs_return_url(request))
    return JsonResponse({"id": str(job.pk), "status": job.status})


@require_POST
def retry_dead(request):
    error = denied(request, admin=True)
    if error is not None:
        return error
    scope = request.POST.get("scope")
    terminal = {WorkItem.Status.DEAD, WorkItem.Status.CANCELLED}
    jobs = WorkItem.objects.filter(status__in=terminal).exclude(kind=TECHNICAL_RETENTION_KIND)
    if scope == "selected":
        try:
            ids = {UUID(value) for value in request.POST.getlist("job_ids")}
        except ValueError:
            return JsonResponse({"detail": "Некорректный ID задания"}, status=400)
        if not ids or len(ids) > 100:
            return JsonResponse({"detail": "Выберите от 1 до 100 заданий"}, status=400)
        jobs = jobs.filter(pk__in=ids)
    elif scope == "all":
        # Old clients used this endpoint to retry DEAD only.
        status = request.POST.get("filter_status") or WorkItem.Status.DEAD
        if status not in terminal:
            return JsonResponse({"detail": "Некорректный терминальный статус"}, status=400)
        jobs = jobs.filter(status=status)
        if request.POST.get("confirm") != "yes":
            return JsonResponse({"detail": "Требуется подтверждение"}, status=400)
    else:
        return JsonResponse({"detail": "Неизвестный режим"}, status=400)
    ids = list(jobs.order_by("created_at", "pk").values_list("pk", flat=True))
    restored = skipped = 0
    for job_id in ids:
        try:
            with transaction.atomic():
                job = WorkItem.objects.select_for_update().get(pk=job_id)
                if job.status not in terminal:
                    skipped += 1
                    continue
                retry(job_id)
                Audit.objects.create(actor=request.user.pk, action="job_retry", target=str(job_id))
            restored += 1
        except (ValueError, WorkItem.DoesNotExist):
            skipped += 1
    request.session["job_retry_result"] = {"restored": restored, "skipped": skipped}
    return redirect(jobs_return_url(request, default_status="DEAD"))
