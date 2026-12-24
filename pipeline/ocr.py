"""Bounded OCR stages with durable attachment checkpoints and cumulative evidence."""
import os
import time
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from app.ocr_evidence import evidence
from app.ocr_formats import ocr_filename
from app.ocr_limits import request_seconds, sampled_pages
from pipeline.config import limits
from pipeline.models import WorkItem
from pipeline.parser_client import call
from pipeline.parser_errors import ParserError, ParserUnavailable
from pipeline.services import dispatch, enqueue, finish, locked_current
from records.models import Attachment, Message
from records import result_cache

SERVICE_ERRORS = {"transport", "busy", "queue_full", "overloaded", "unavailable", "http_error", "internal_error"}
BACKGROUND_PRESSURE = {"busy", "queue_full", "overloaded"}
BACKGROUND_WAIT_SECONDS = 900


def page_targets(documents, mode, background):
    for leaf, document in enumerate(documents):
        total = document["pages"]
        required = range(1, total + 1) if document["required"] is None else set(document["required"])
        sample = sampled_pages(total, mode, required)
        yield from ((leaf, page) for page in sample if page in required)
        if background and mode != "fast":
            sample = set(sample)
            yield from ((leaf, page) for page in sorted(required) if page not in sample)


def progress_for(row):
    return row.details.get("ocr_progress") or {
        "documents": None, "pages": {}, "spent": 0, "plan_attempts": 0, "service_attempts": 0,
    }


def coverage(progress):
    documents = progress["documents"] or []
    total = sum(doc["pages"] if doc["required"] is None else len(doc["required"]) for doc in documents)
    done = sum(page.get("state") == "done" for page in progress["pages"].values())
    complete = (progress["documents"] is not None and not progress.get("incomplete")
                and not any(doc.get("error") for doc in documents) and done == total)
    return done, total, complete


def append_result(row, result, leaf):
    native = result.get("native", "")
    if native:
        start = len(row.text) + bool(row.text)
        row.text += ("\n" if row.text else "") + native
        row.details.setdefault("native_text_ranges", []).append([start, start + len(native)])
    for region in result["regions"]:
        text = region["text"]
        start = len(row.text) + bool(row.text and text)
        if text:
            row.text += ("\n" if row.text else "") + text
        row.details.setdefault("ocr", []).append({
            **region["record"], "text_start": start, "text_end": start + len(text), "document": leaf,
        })


def save_row(row, progress, values):
    _, _, complete = coverage(progress)
    if complete:
        row.details.pop("native_page_limit", None)
    partial = not complete or bool(row.details.get("error"))
    row.status = "PARTIAL" if partial else "ANALYZED"
    row.details.update(
        ocr_progress=progress, ocr_required=not complete,
        ocr_failed=bool(progress.get("error") or progress.get("incomplete")
                        or any(document.get("error") for document in (progress["documents"] or []))
                        or any(page["state"] == "failed" for page in progress["pages"].values())),
    )
    row.details.update(evidence(row.details, row.status, required=not complete, enabled=values["enabled"],
                                attempted=bool(progress["pages"]) or bool(progress.get("error"))))
    if not complete and not row.details["ocr_failed"]:
        row.details["ocr_state"] = "sampled" if values["mode"] == "fast" and progress["pages"] else "pending"
    row.save(update_fields=["text", "status", "details"])


def process_attachment(job, row, values, deadline, background):
    """Return whether work remains and any requested delay before the next slice."""
    progress = progress_for(row)
    if progress.get("error") or coverage(progress)[2]:
        return False, 0
    if not row.details.get("ocr_required"):
        return False, 0
    provider = "rapidocr" if values["provider"] == "paddleocr" else values["provider"]
    page_seconds = values["page_seconds"]
    window = request_seconds(provider, page_seconds)

    data = None
    while True:
        target = None
        entry = None
        if progress["documents"] is not None:
            targets = page_targets(progress["documents"], values["mode"], background)
            target = next((pair for pair in targets if progress["pages"].get(page_key(pair), {}).get("state")
                           not in {"done", "failed"}), None)
            if target is None:
                if background:
                    return False, 0
                # Adaptive OCR can have unsampled required pages.
                pending = page_targets(progress["documents"], values["mode"], True)
                return any(progress["pages"].get(page_key(pair), {}).get("state")
                           not in {"done", "failed"} for pair in pending), 0
            entry = progress["pages"].get(page_key(target), {})
        routed_name = ocr_filename(row.name, row.mime)
        revision = os.getenv("MICE_SURYA_CACHE_REVISION" if provider == "surya" else "MICE_OCR_CACHE_REVISION")
        cache_key = result_cache.key("ocr", revision, [row.blob_sha_ref_id, routed_name, provider, target,
            values["max_pixels"], values["cpu_budget"], page_seconds])
        cached = result_cache.get(cache_key)
        cache_hit = isinstance(cached, dict) and (
            isinstance(cached.get("documents"), list) and cached.get("incomplete") is False
            if target is None else isinstance(cached.get("regions"), list))
        cost = 0 if cache_hit else window
        if progress["spent"] + cost > values["attachment_seconds"]:
            with transaction.atomic():
                locked_current(job.pk, job.token)
                progress["error"] = "attachment_timeout"
                save_row(row, progress, values)
            return False, 0
        if time.monotonic() + cost + 2 >= deadline:
            return True, 0
        started = time.monotonic()
        with transaction.atomic():
            current = locked_current(job.pk, job.token)
            current.output = {**current.output, "ocr_current": {
                "attachment": row.pk, "document": target[0] if target else None,
                "page": target[1] if target else None, "engine": provider,
                "started": timezone.now().isoformat(),
            }}
            current.save(update_fields=["output"])
        reason = ""
        unavailable = False
        rejected = False
        try:
            if cache_hit:
                result = cached
            else:
                if data is None:
                    data = bytes(row.blob_sha_ref.data)
                result = call("ocr_page", data, routed_name, ocr=True, provider=provider,
                              page_seconds=page_seconds, options={"target": target, "max_pixels": values["max_pixels"],
                                                                   "cpu_budget": values["cpu_budget"]},
                              background=background)
            reason = result.get("error", "")
            if reason:
                # The sandbox returns a diagnostic token, never parser exception text.
                reason = reason if reason in {"raster_limit", "page_unavailable", "engine_timeout", "memory_limit"} else "page_failed"
            elif not cache_hit:
                if target is None and result.get("incomplete") is False and result.get("documents") and not any(
                        doc.get("error") for doc in result["documents"]):
                    result_cache.put(cache_key, result)
                elif target is not None and isinstance(result.get("regions"), list):
                    result_cache.put(cache_key, result)
        except ParserError as exc:
            result = {}
            reason = exc.reason
            rejected = not isinstance(exc, ParserUnavailable)
            unavailable = not rejected and reason in SERVICE_ERRORS
        except ValueError:
            result = {}
            reason, rejected = "invalid_ocr_response", True
        elapsed = round(time.monotonic() - started, 3)
        progress["spent"] += elapsed
        delay = 0
        with transaction.atomic():
            current = locked_current(job.pk, job.token)
            if unavailable:
                progress["service_attempts"] += 1
                if background and values["mode"] == "adaptive" and reason in BACKGROUND_PRESSURE:
                    now = timezone.now().timestamp()
                    began = progress.setdefault("background_wait_started", now)
                    left = BACKGROUND_WAIT_SECONDS - max(0, now - began)
                    if left <= 0 or progress["service_attempts"] >= 20:
                        progress["error"] = "background_wait_budget_exceeded"
                    else:
                        delay = min(left, 120, 5 * 2 ** min(5, progress["service_attempts"] - 1))
                elif progress["service_attempts"] >= values["service_attempts"]:
                    progress["error"] = reason
                else:
                    delay = 5 * progress["service_attempts"]
            else:
                progress["service_attempts"] = 0
                progress.pop("background_wait_started", None)
                if target is None:
                    if not reason:
                        progress["documents"] = result["documents"]
                        progress["incomplete"] = result["incomplete"] or not result["documents"]
                    else:
                        progress["plan_attempts"] += 1
                        if rejected or progress["plan_attempts"] >= values["page_attempts"]:
                            progress["error"] = reason
                else:
                    attempts = entry.get("attempts", 0) + 1
                    state = "done"
                    if reason:
                        state = "failed" if rejected or attempts >= values["page_attempts"] else "retry"
                    else:
                        append_result(row, result, target[0])
                    progress["pages"][page_key(target)] = {
                        "state": state, "attempts": attempts, "seconds": round(elapsed + entry.get("seconds", 0), 3),
                        "error": reason, "cached": cache_hit,
                    }
            progress["last"] = {"document": target[0] if target else None, "page": target[1] if target else None,
                                "engine": provider, "seconds": elapsed, "error": reason}
            save_row(row, progress, values)
            current.output.pop("ocr_current", None)
            current.save(update_fields=["output"])
        if progress.get("error"):
            return False, 0
        if reason and (unavailable or not background):
            return True, delay


def page_key(target):
    return f"{target[0]}:{target[1]}"


@transaction.atomic
def resume_later(job, delay):
    current = locked_current(job.pk, job.token)
    current.runs.filter(token=job.token).update(finished_at=timezone.now())
    current.status, current.token, current.deadline = WorkItem.Status.PENDING, None, None
    current.attempts -= 1
    current.available_at = timezone.now() + timedelta(seconds=delay)
    dispatch(current)


def source(job):
    payload = job.payload
    if "extraction_job_id" in payload:
        upstream = WorkItem.objects.get(pk=payload["extraction_job_id"], kind="extraction.extract", status="DONE")
        parsed = WorkItem.objects.get(pk=upstream.payload["parse_job_id"], status="DONE").output
    else:
        upstream = WorkItem.objects.get(pk=payload["analysis_job_id"], kind="analysis.analyze", status="DONE")
        parsed = upstream.output
    if upstream.payload["message_id"] != payload["message_id"]:
        raise ValueError("Invalid OCR dependency")
    return upstream.output["attachment_ids"], parsed


def complete(job):
    from records.ocr_settings import configuration, defaults

    background = job.kind == "ocr.deep"
    ids, parsed = source(job)
    rows_by_id = Attachment.objects.filter(pk__in=ids, message_id=job.payload["message_id"]).in_bulk()
    rows = [rows_by_id[identifier] for identifier in ids]
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        values = defaults() | (current.payload.get("ocr_configuration") or configuration())
        current.payload = {**current.payload, "ocr_configuration": values}
        if current.output.pop("ocr_manual_retry", False):
            for row in rows:
                progress = progress_for(row)
                progress.pop("error", None)
                progress.pop("background_wait_started", None)
                progress.update(spent=0, plan_attempts=0, service_attempts=0,
                                pages={key: page for key, page in progress["pages"].items() if page["state"] == "done"})
                if row.details.get("ocr_progress"):
                    save_row(row, progress, values)
        current.save(update_fields=["payload", "output"])

    pending = False
    if values["enabled"] and (background or values["mode"] != "full"):
        budget = limits(job.queue, job.kind)["soft"] - 10
        if background:
            window = request_seconds(values["provider"], values["page_seconds"])
            if window + 2 >= budget:
                raise ValueError("OCR worker timeout too short for configured page timeout")
            budget = min(budget, max(window + 5, 90))
        else:
            budget = min(budget, values["foreground_seconds"])
        deadline = time.monotonic() + budget
        for row in rows:
            remaining, delay = process_attachment(job, row, values, deadline, background)
            pending |= remaining
            if background and remaining:
                resume_later(job, delay)
                return
            if delay:
                break

    failed = any(
        p.get("error") or p.get("incomplete") or any(d.get("error") for d in (p["documents"] or []))
        or any(page["state"] == "failed" for page in p["pages"].values())
        for p in map(progress_for, rows)
    )
    needs_deep = values["enabled"] and not background and (
        pending or failed or values["mode"] == "full" and any(row.details.get("ocr_required") for row in rows)
    )
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        Message.objects.select_for_update().get(pk=job.payload["message_id"])
        output = {
            "text": "\n".join([parsed["text"]] + [row.text for row in rows]),
            "attachment_ids": ids, "partial": any(row.status != "ANALYZED" for row in rows),
            "next_stage": "detection", "ocr_configuration": values,
            "ocr_revision": current.generation, "needs_deep": needs_deep,
        }
        finish(job.pk, job.token, output, terminal_error="ocr_incomplete" if background and failed else "")
        enqueue("detection.detect", {"message_id": job.payload["message_id"], "ocr_job_id": str(job.pk),
                                     "ocr_revision": current.generation}, f"detect:{job.pk}:{current.generation}")


def enqueue_initial(upstream, values):
    key = "extraction_job_id" if upstream.kind == "extraction.extract" else "analysis_job_id"
    payload = {"message_id": upstream.payload["message_id"], key: str(upstream.pk), "ocr_configuration": values}
    if values["mode"] == "full":
        enqueue("ocr.deep", payload, "ocr-deep:" + str(upstream.pk), max_attempts=3)
    else:
        enqueue("ocr.complete", payload, "ocr:" + str(upstream.pk), max_attempts=3)


def enqueue_deep(upstream):
    payload = {key: upstream.payload[key] for key in ("message_id", "extraction_job_id", "analysis_job_id")
               if key in upstream.payload}
    payload["ocr_configuration"] = upstream.output["ocr_configuration"]
    enqueue("ocr.deep", payload, "ocr-deep:" + str(upstream.pk), max_attempts=3)
