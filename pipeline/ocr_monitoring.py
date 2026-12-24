"""Administrator-facing OCR diagnostics with no text or raw document bytes."""
from django.db.models import Q
from django.db.models.fields.json import KeyTransform, KeyTextTransform
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from pipeline.models import WorkItem
from app.ocr_policy import coverage
from records.models import Attachment


def recent_attachments():
    jobs = WorkItem.objects.filter(kind__in=["ocr.complete", "ocr.deep"]).annotate(
        message_key=KeyTextTransform("message_id", "payload"),
        current_page=KeyTransform("ocr_current", "output"),
        configuration=KeyTransform("ocr_configuration", "payload"),
    ).order_by("-created_at", "-pk").values("pk", "message_key", "status", "error", "current_page", "configuration")[:50]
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
        job = latest[row["message_id"]]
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
        result.append({
            **row, "status": "DONE" if settled else job["status"], "job_status": job["status"],
            "sampled": sampled, "done": done, "failures": failures[-5:],
            "total": total if progress and progress["documents"] is not None else None,
            "complete": complete, "page": last.get("page"), "engine": last.get("engine") or configuration.get("provider"),
            "seconds": last.get("seconds"), "active": active,
            "reason": (progress or {}).get("error") or last.get("error") or ("" if settled else job["error"]),
        })
    return result
