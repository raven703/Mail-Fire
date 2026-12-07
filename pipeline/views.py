from django.contrib import messages
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from uuid import UUID
from django.views.decorators.http import require_GET, require_POST

from pipeline.config import TECHNICAL_RETENTION_KIND
from pipeline.models import WorkItem
from pipeline.monitoring import database_snapshot, flow_snapshot, flow_summary, snapshot, stage_snapshot
from pipeline.resource_history import resource_overview, service_series
from pipeline.services import cancel, retry
from records.models import Audit, Diagnostic, Setting

TABS = (
    ("queues", "Очереди"), ("jobs", "Задания"), ("flow", "Почтовый поток"),
    ("resources", "Ресурсы"), ("database", "PostgreSQL"),
    ("updates", "Обновление системы"),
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
    tab = request.GET.get("tab", "jobs" if status or queue else "queues")
    if tab not in dict(TABS):
        tab = "queues"
    admin = request.user.has_perm("identity.administer")
    context = {"tab": tab, "tabs": TABS, "can_administer": admin}
    if tab == 'updates':
        error = denied(request, admin=True)
        if error is not None:
            return error
        context['system_update'] = Setting.objects.filter(pk='ui:system-update').values_list('value', flat=True).first() or {}
        if request.GET.get('download') == 'manifest':
            response = JsonResponse(context['system_update'].get('inventory') or context['system_update'], json_dumps_params={'ensure_ascii': False})
            response['Content-Disposition'] = 'attachment; filename="system-update-status.json"'
            return response
    if tab == "queues":
        context.update(monitor=snapshot(), stages=stage_snapshot())
    elif tab == "flow":
        context.update(flow=flow_snapshot(), flow_summary=flow_summary())
    elif tab == "resources":
        context["resource_history"] = service_series()
        context["resource_overview"] = resource_overview(context["resource_history"])
    elif tab == "database" and admin:
        context["database"] = database_snapshot()
    elif tab == "jobs":
        jobs = WorkItem.objects.order_by("-created_at")
        if status == "active":
            jobs = jobs.filter(status__in=[WorkItem.Status.PENDING, WorkItem.Status.RUNNING])
        elif status:
            jobs = jobs.filter(status=status)
        if queue:
            jobs = jobs.filter(queue=queue)
        context.update(jobs=jobs[:100], diagnostics=Diagnostic.objects.order_by("-created_at").values(
            "created_at", "service", "level", "event",
        )[:30])
    return render(request, "pipeline/operations.html", context)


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
        response = redirect("operations")
        response["Location"] += "?tab=jobs"
        return response
    return JsonResponse({"id": str(job.pk), "status": job.status})


@require_POST
def retry_dead(request):
    error = denied(request, admin=True)
    if error is not None:
        return error
    scope = request.POST.get("scope")
    jobs = WorkItem.objects.filter(status=WorkItem.Status.DEAD).exclude(kind=TECHNICAL_RETENTION_KIND)
    if scope == "selected":
        try:
            ids = {UUID(value) for value in request.POST.getlist("job_ids")}
        except ValueError:
            return JsonResponse({"detail": "Некорректный ID задания"}, status=400)
        if not ids or len(ids) > 100:
            return JsonResponse({"detail": "Выберите от 1 до 100 заданий"}, status=400)
        jobs = jobs.filter(pk__in=ids)
    elif scope == "all":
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
                if job.status != WorkItem.Status.DEAD:
                    skipped += 1
                    continue
                retry(job_id)
                Audit.objects.create(actor=request.user.pk, action="job_retry", target=str(job_id))
            restored += 1
        except (ValueError, WorkItem.DoesNotExist):
            skipped += 1
    messages.info(request, f"Возвращено в очередь: {restored}; пропущено: {skipped}")
    return redirect("/operations/?tab=jobs&status=DEAD")
