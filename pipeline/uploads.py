"""Native HTML upload: durable acceptance only, no parsing in the web process."""

from pathlib import PurePosixPath
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.http import HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from pipeline.bundles import accept_bundle
from pipeline.forms import MessageUploadForm
from pipeline.ingestion import accept
from records.models import Audit
from pipeline.rejections import UPLOAD_PREFIX, record_rejection


def accept_file(actor, upload, source_key):
    data = upload.read(settings.MICE_MAX_MESSAGE_BYTES + 1)
    if not 0 < len(data) <= settings.MICE_MAX_MESSAGE_BYTES:
        raise ValueError("Upload size")
    with transaction.atomic():
        if PurePosixPath(upload.name).suffix.lower() == ".zip":
            job = accept_bundle(data, source_key, upload.name)
            Audit.objects.create(actor=actor.pk, action="bundle_upload", target=str(job.pk))
            return {"bundle_job": job}
        record = accept(data, "upload", source_key, upload.name)
        Audit.objects.create(actor=actor.pk, action="message_upload", target=record.message_id)
        return {"record": record}


@require_http_methods(["GET", "POST"])
def upload_message(request):
    individual = request.method == "POST" and request.headers.get("X-MICE-Upload") == "file"
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Требуется вход"}, status=401) if individual else redirect("login-page")
    if not request.user.has_perm("identity.investigate"):
        return JsonResponse({"error": "Недостаточно прав"}, status=403) if individual else HttpResponseForbidden("Недостаточно прав")
    if individual:
        return upload_individual(request)
    form = MessageUploadForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        initial={"delivery_id": uuid4()},
    )
    if request.method == "POST" and form.is_valid():
        uploads = form.cleaned_data["message"]
        results = []
        for index, (upload, error) in enumerate(uploads):
            result = {"name": upload.name}
            if not error:
                source_key = form.source_key(request.user.pk, index if len(uploads) > 1 else None)
                try:
                    result.update(accept_file(request.user, upload, source_key))
                except ValueError:
                    error = "Файл не принят. Проверьте размер и идентификатор доставки."
            if error:
                source_key = form.source_key(request.user.pk, index if len(uploads) > 1 else None)
                record_rejection(UPLOAD_PREFIX, upload.name, error, identity=source_key)
            results.append({**result, "error": error})
        failures = sum(bool(result["error"]) for result in results)
        return render(request, "pipeline/upload.html", {"results": results, "failures": failures},
                      status=400 if failures == len(results) else 202)
    return render(request, "pipeline/upload.html", {"form": form, "max_bytes": settings.MICE_MAX_MESSAGE_BYTES}, status=400 if form.is_bound else 200)


def upload_individual(request):
    """JSON response for exactly one file, or metadata of a client/proxy refusal."""
    try:
        token = UUID(request.POST.get("delivery_id", ""))
        index = int(request.POST.get("file_index", ""))
        if not 0 <= index <= 1000000:
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({"error": "Некорректный идентификатор файла"}, status=400)
    source_key = f"upload:{request.user.pk}:{token}:{index}"

    def reject(name, reason):
        record_rejection(UPLOAD_PREFIX, name, reason, identity=source_key)
        return JsonResponse({"status": "rejected", "error": reason}, status=400)

    if request.POST.get("report"):
        if request.FILES:
            return JsonResponse({"error": "Ожидаются только метаданные"}, status=400)
        name = request.POST.get("name", "")[:1024]
        report = request.POST["report"]
        if not name or report not in {"size", "proxy_413"}:
            return JsonResponse({"error": "Некорректный отчёт"}, status=400)
        if report == "size":
            try:
                size = int(request.POST.get("size", ""))
                if not settings.MICE_MAX_MESSAGE_BYTES < size <= 2**53:
                    raise ValueError
            except (ValueError, TypeError):
                return JsonResponse({"error": "Некорректный размер"}, status=400)
            return reject(name, f"Размер {size} байт превышает лимит {settings.MICE_MAX_MESSAGE_BYTES} байт (сообщено браузером).")
        return reject(name, "HTTP 413: файл отклонён HTTP-сервером (сообщено браузером).")

    files = request.FILES.getlist("message")
    if len(files) != 1 or len(request.FILES) != 1:
        return JsonResponse({"error": "Ожидается один файл"}, status=400)
    upload = files[0]
    form = MessageUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        # Keep the filename only in the permission-gated name field.
        error = " ".join(form.errors.get("message", [])) or "Некорректные данные загрузки"
        prefix = upload.name + ": "
        if error.startswith(prefix):
            error = error[len(prefix):]
        return reject(upload.name, error)
    upload, error = form.cleaned_data["message"][0]
    if error:
        return reject(upload.name, error)
    try:
        result = accept_file(request.user, upload, source_key)
    except ValueError:
        return reject(upload.name, "Файл не принят. Проверьте размер и идентификатор доставки.")
    if "bundle_job" in result:
        job = result["bundle_job"]
        return JsonResponse({"status": "accepted", "label": "ZIP принят в очередь",
            "url": reverse("operations") + "?tab=jobs&queue=ingestion", "id": str(job.pk)}, status=202)
    record = result["record"]
    return JsonResponse({"status": "accepted", "label": "Повторная доставка сохранена" if record.duplicate else "Поставлено в очередь",
        "url": reverse("message-detail", args=[record.message_id]), "id": record.message_id}, status=202)
