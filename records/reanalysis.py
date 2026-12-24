"""Analyst-requested full reanalysis, serialized against the existing pipeline."""
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import render
from django.views.decorators.http import require_POST

from pipeline.models import WorkItem
from pipeline.services import enqueue
from records.models import Audit, Message
from records.workspace import access


@transaction.atomic
def request_reanalysis(actor, message_id, token):
    message = Message.objects.select_for_update().get(pk=message_id)
    key = "reanalyze:" + token + ":" + message.pk
    existing = WorkItem.objects.filter(deduplication_key=key).first()
    if existing:
        return existing
    if WorkItem.objects.filter(payload__message_id=message.pk, status__in=["PENDING", "RUNNING"]).exists():
        raise ValueError("Письмо уже обрабатывается")
    kind = "analysis.analyze" if getattr(settings, "MICE_UNIFIED_ANALYSIS_ENABLED", False) else "ingestion.parse"
    job = enqueue(kind, {"message_id": message.pk, "reanalysis": True}, key)
    message.status, message.error = "PENDING", None
    message.mail_exclusion = {}
    message.save(update_fields=["status", "error", "mail_exclusion"])
    Audit.objects.create(actor=actor.pk, action="reanalyze", target=message.pk, details={"job_id": str(job.pk)})
    return job


@require_POST
def bulk_reanalyze(request):
    error = access(request, write=True)
    if error is not None:
        return error
    identifiers = list(dict.fromkeys(request.POST.getlist("message_ids")))
    if not 1 <= len(identifiers) <= 50 or any(len(value) > 36 for value in identifiers):
        return HttpResponseBadRequest("Выберите от 1 до 50 писем")
    token = request.POST.get("request_token", "")
    if len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        return HttpResponseBadRequest("Некорректный токен запроса")
    results = []
    for identifier in identifiers:
        try:
            job = request_reanalysis(request.user, identifier, token)
        except Message.DoesNotExist:
            results.append({"id": identifier, "error": "Письмо не найдено"})
        except ValueError as exc:
            results.append({"id": identifier, "error": str(exc)})
        else:
            results.append({"id": identifier, "job": job})
    return render(request, "records/reanalysis.html", {"results": results, "request_token": uuid4().hex})


@require_POST
@transaction.atomic
def complete_attachment_ocr(request, attachment_id):
    from django.shortcuts import get_object_or_404, redirect
    from records.models import Attachment
    from records.ocr_settings import configuration

    for permission in ({"write": True}, {"originals": True}):
        error = access(request, **permission)
        if error is not None:
            return error
    attachment = get_object_or_404(Attachment, pk=attachment_id)
    message = get_object_or_404(Message.objects.select_for_update(), pk=attachment.message_id)
    jobs = WorkItem.objects.filter(payload__message_id=message.pk)
    if jobs.filter(status__in=["PENDING", "RUNNING"]).exists():
        return HttpResponseBadRequest("Письмо уже обрабатывается")
    upstream = jobs.filter(kind__in=["analysis.analyze", "extraction.extract"]).order_by("-created_at").first()
    values = configuration()
    if (not values["enabled"] or message.mail_exclusion or not upstream or upstream.status != "DONE"
            or attachment.pk not in upstream.output.get("attachment_ids", [])
            or attachment.details.get("ocr_state") != "sampled"):
        return HttpResponseBadRequest("Полное распознавание недоступно. Обновите карточку письма.")
    key = "extraction_job_id" if upstream.kind == "extraction.extract" else "analysis_job_id"
    job = enqueue("ocr.deep", {
        "message_id": message.pk, "content_id": message.content_id,
        key: str(upstream.pk), "full_attachment": attachment.pk,
        "ocr_configuration": values | {"mode": "full"},
    }, f"ocr-manual:{upstream.pk}:{attachment.pk}", max_attempts=3)
    Audit.objects.create(actor=request.user.pk, action="ocr_full", target=message.pk,
                         details={"attachment": attachment.pk, "job_id": str(job.pk)})
    return redirect("message-detail", message.pk)
