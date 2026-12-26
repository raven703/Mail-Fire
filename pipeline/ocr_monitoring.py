"""Administrator-facing OCR diagnostics with no text or raw document bytes."""
from datetime import timedelta

from django.db.models import Q, BigIntegerField, Count, Sum
from django.db.models.functions import Cast
from django.db.models.fields.json import KeyTransform, KeyTextTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from pipeline.models import WorkItem
from app.ocr_policy import coverage
from records.models import Attachment


KINDS = (("ocr.complete", "Основной OCR"), ("ocr.deep", "Фоновый OCR"))
STATUSES = (("PENDING", "Ожидает"), ("RUNNING", "В работе"), ("DONE", "Завершено"),
            ("DEAD", "Ошибка"), ("CANCELLED", "Отменено"))
PERIODS = (("all", "Всё время"), ("1", "Час"), ("24", "Сутки"))
ENGINES = (("rapidocr", "RapidOCR"), ("tesseract", "Tesseract"), ("surya", "Surya"))


def monitor_filters(params):
    choices = {"ocr_kind": KINDS, "ocr_status": STATUSES, "ocr_period": PERIODS,
               "ocr_engine": ENGINES}
    values = {}
    for key, options in choices.items():
        default = "all" if key == "ocr_period" else ""
        value = params.get(key, default)
        values[key] = value if value in dict(options) else default
    return values


def monitor_context(params):
    from urllib.parse import urlencode
    filters = monitor_filters(params)
    return {"ocr_monitor": recent_attachments(filters), "attachment_cache_stats": attachment_statistics(filters["ocr_period"]), "ocr_filters": filters,
            "ocr_kind_choices": KINDS, "ocr_status_choices": STATUSES,
            "ocr_period_choices": PERIODS, "ocr_engine_choices": ENGINES,
            "ocr_monitor_query": urlencode(filters)}


def filtered_jobs(filters=None):
    filters = filters or {}
    jobs = WorkItem.objects.filter(kind__in=dict(KINDS))
    if filters.get("ocr_kind"):
        jobs = jobs.filter(kind=filters["ocr_kind"])
    if filters.get("ocr_status"):
        jobs = jobs.filter(status=filters["ocr_status"])
    if filters.get("ocr_period", "all") != "all":
        jobs = jobs.filter(created_at__gte=timezone.now() - timedelta(hours=int(filters["ocr_period"])))
    if filters.get("ocr_engine"):
        providers = ["rapidocr", "paddleocr"] if filters["ocr_engine"] == "rapidocr" else [filters["ocr_engine"]]
        jobs = jobs.filter(payload__ocr_configuration__provider__in=providers)
    return jobs


def cache_statistics(filters=None):
    from pipeline.ocr_cache_stats import COUNTERS
    values = filtered_jobs(filters).aggregate(
        tracked=Count("pk", filter=Q(output__has_key="ocr_cache_requests")),
        **{key: Sum(Cast(KeyTextTransform(key, "output"), BigIntegerField())) for key in COUNTERS},
    )
    result = {key: values[key] or 0 for key in COUNTERS}
    result["tracked"] = values["tracked"]
    requests = result["ocr_cache_requests"]
    result["percent"] = round(100 * result["ocr_cache_hits"] / requests, 1) if requests else None
    return result


def attachment_statistics(period):
    from records.result_cache import COUNTERS, STAGES
    from pipeline.ocr_cache_stats import COUNTERS as OCR_COUNTERS

    jobs = WorkItem.objects.filter(kind__in=(*dict(KINDS), "analysis.analyze", "extraction.extract",
                                               "detection.detect", "ml.infer", "neural.grouped", "visual.detect"))
    if period != "all":
        jobs = jobs.filter(created_at__gte=timezone.now() - timedelta(hours=int(period)))
    columns = {stage: [f"attachment_cache_{stage}_{key}" for key in COUNTERS] for stage in STAGES}
    columns["ocr"] = OCR_COUNTERS
    values = jobs.aggregate(**{key: Sum(Cast(KeyTextTransform(key, "output"), BigIntegerField()))
                               for keys in columns.values() for key in keys})
    result = []
    for stage, label in STAGES.items():
        counts = {name: values[key] or 0 for name, key in zip(COUNTERS, columns[stage], strict=True)}
        requests = counts["requests"]
        result.append({"label": label, **counts,
                       "percent": round(100 * counts["hits"] / requests, 1) if requests else None})
    return result


def recent_attachments(filters=None):
    jobs = filtered_jobs(filters).annotate(
        message_key=KeyTextTransform("message_id", "payload"),
        current_page=KeyTransform("ocr_current", "output"),
        configuration=KeyTransform("ocr_configuration", "payload"),
    ).order_by("-created_at", "-pk").values("pk", "message_key", "kind", "created_at", "status", "error", "current_page", "configuration")[:50]
    latest = {}
    for job in jobs:
        latest.setdefault(job["message_key"], job)
    rows = Attachment.objects.filter(
        Q(details__has_key="ocr_progress") | Q(details__ocr_required=True),
        message_id__in=latest,
    ).annotate(progress=KeyTransform("ocr_progress", "details")).order_by("-created_at").values(
        "pk", "message_id", "name", "blob_sha_ref__size", "progress",
    )[:100]
    now = timezone.now()
    result = []
    for row in rows:
        job = latest[str(row["message_id"])]
        progress = row["progress"]
        done, total, complete = coverage(progress) if progress else (0, 0, False)
        last = progress.get("last", {}) if progress else {}
        configuration = job["configuration"] or {}
        current = job["current_page"] or {}
        active = job["status"] == "RUNNING" and current.get("attachment") == row["pk"]
        if active:
            last = {**last, **current, "seconds": (now - parse_datetime(current["started"])).total_seconds(), "error": ""}
        failures = [
            {"page": key.split(":")[1], "reason": page["error"]}
            for key, page in (progress or {}).get("pages", {}).items() if page.get("error")
        ]
        for document in (progress or {}).get("documents") or []:
            if document.get("error"):
                failures.append({"reason": document["error"]})
        sampled = bool((progress or {}).get("sampled"))
        settled = (complete or sampled) and not active and not (progress or {}).get("error")
        attachment_status = "DONE" if settled else job["status"]
        result.append({
            **row, "job_kind": dict(KINDS)[job["kind"]], "job_created": job["created_at"],
            "job_status_label": dict(STATUSES).get(job["status"], job["status"]), "status": attachment_status, "job_status": job["status"],
            "status_label": dict(STATUSES).get(attachment_status, attachment_status),
            "sampled": sampled, "done": done, "failures": failures[-5:],
            "total": total if progress and progress["documents"] is not None else None,
            "complete": complete, "page": last.get("page"), "engine": last.get("engine") or configuration.get("provider"),
            "seconds": last.get("seconds"), "active": active,
            "reason": (progress or {}).get("error") or last.get("error") or ("" if settled else job["error"]),
        })
    return result
