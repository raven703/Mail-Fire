"""Bounded OCR stages with durable attachment checkpoints and cumulative evidence."""
import os
import re
import time
from contextlib import ExitStack
from datetime import timedelta
from pathlib import PurePosixPath

from django.db import transaction
from django.utils import timezone

from app.ocr_evidence import evidence
from app.legacy_office import CONVERSION_SECONDS, MODERN, convert
from app.ocr_formats import IMAGE_SUFFIXES, ocr_filename
from app.ocr_limits import request_seconds, retry_page_limits
from app.ocr_policy import coverage, page_key, page_targets, sample_complete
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


def progress_for(row):
    return row.details.get("ocr_progress") or {
        "documents": None, "pages": {}, "spent": 0, "plan_attempts": 0, "service_attempts": 0,
    }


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
    done, total, complete = coverage(progress)
    progress.update(done=done, total=total)
    if complete:
        row.details.pop("native_page_limit", None)
    sampled = sample_complete(progress, values)
    progress["reduced_raster"] = sum(page.get("state") == "done" and page.get("reduced_raster", False) for page in progress["pages"].values())
    progress["sampled"] = sampled
    partial = not (complete or sampled) or bool(row.details.get("error"))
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
        row.details["ocr_state"] = "sampled" if sampled else "pending"
    row.save(update_fields=["text", "status", "details", "pixel_sha256", "image_phash"])


def pixel_key(row, target):
    # Plans always depend on original bytes. Only the rendered page can be shared.
    return row.pixel_sha256 if target == (0, 1) else None


def saved_image(row, key, target):
    """Reuse single-frame evidence while its original attachment is retained."""
    if target not in (None, (0, 1)):
        return None
    field = "image_plan_key" if target is None else "image_page_key"
    pixel = pixel_key(row, target)
    identity = {"pixel_sha256": pixel} if pixel else {"blob_sha_ref_id": row.blob_sha_ref_id}
    previous = Attachment.objects.filter(
        status="ANALYZED",
        **identity,
        **{"details__ocr_progress__" + field: key},
    ).exclude(pk=row.pk).values("details", "text").first()
    if not previous:
        return None
    details = previous["details"]
    progress = details["ocr_progress"]
    docs = progress["documents"]
    if len(docs) != 1 or docs[0]["pages"] != 1 or not coverage(progress)[2]:
        return None
    if target is None:
        return {"documents": docs, "incomplete": False}
    regions = [{"record": record, "text": previous["text"][record["text_start"]:record["text_end"]]}
               for record in details.get("ocr", []) if record.get("document") == 0]
    return {"regions": regions} if regions else None


def process_attachment(job, row, values, deadline, background):
    # Keep leases through checkpoint commit, including results too large for Redis.
    with ExitStack() as leases:
        return _process_attachment(job, row, values, deadline, background, leases)


def _process_attachment(job, row, values, deadline, background, leases):
    """Return whether work remains and any requested delay before the next slice."""
    progress = progress_for(row)
    if progress.get("error") or coverage(progress)[2]:
        return False, 0
    if not row.details.get("ocr_required"):
        return False, 0
    provider = "rapidocr" if values["provider"] == "paddleocr" else values["provider"]

    data = None
    converted_name = None
    while True:
        target = None
        entry = None
        if progress["documents"] is not None:
            targets = page_targets(progress["documents"], values["mode"], background, values["sample_limit"])
            target = next((pair for pair in targets if progress["pages"].get(page_key(pair), {}).get("state")
                           not in {"done", "failed"}), None)
            if target is None:
                # Finalize checkpoints created under an older sampling policy.
                if not progress.get("sampled") and not coverage(progress)[2]:
                    with transaction.atomic():
                        locked_current(job.pk, job.token)
                        save_row(row, progress, values)
                return False, 0
            entry = progress["pages"].get(page_key(target), {})
        page_seconds, max_pixels = retry_page_limits(
            provider, values["page_seconds"], values["max_pixels"], entry or ({"error": progress.get("last", {}).get("error"), "attempts": progress["plan_attempts"]} if target is None else {}), background)
        window = request_seconds(provider, page_seconds)
        routed_name = ocr_filename(row.name, row.mime)
        revision = os.getenv("MICE_SURYA_CACHE_REVISION" if provider == "surya" else "MICE_OCR_CACHE_REVISION")
        suffix = PurePosixPath(routed_name).suffix.lower()
        if suffix in MODERN:
            converter_revision = os.getenv("MICE_LEGACY_CONVERTER_REVISION")
            revision = f"{revision}:{converter_revision}" if revision and converter_revision else None
        image = suffix in IMAGE_SUFFIXES
        name_independent = image or suffix == ".pdf"
        route = suffix if name_independent else routed_name
        pixel = pixel_key(row, target) if image else None
        # Container metadata affects plans, but exact rendered pixels can share
        # a page result, including checkpoints written before the cache changes.
        identity = [pixel, "rgb-alpha-v1"] if pixel else [row.blob_sha_ref_id, route]
        cache_key = result_cache.key("ocr-v3" if pixel else "ocr-v4", revision, [*identity, provider, target,
            max_pixels, values["cpu_budget"], page_seconds,
            os.getenv("MICE_LEGACY_CONVERTER_REVISION")])
        cached = result_cache.get(cache_key)
        if image and cache_key and cached is None:
            cached = saved_image(row, cache_key, target)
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
        # Yield between uncached pages, including when both queues share a single parser slot.
        if (background and not cache_hit and job.generation % 6 != 5
                and WorkItem.objects.filter(queue="ocr", status="PENDING", available_at__lte=timezone.now()).exists()):
            return True, 5
        lease = result_cache.reserve(cache_key, int(window) + 10) if not cache_hit else None
        if lease is False:
            with transaction.atomic():
                locked_current(job.pk, job.token)
                began = progress.setdefault("cache_wait_started", timezone.now().timestamp())
                if timezone.now().timestamp() - began >= BACKGROUND_WAIT_SECONDS:
                    progress["error"] = "cache_wait_timeout"
                save_row(row, progress, values)
            return (False, 0) if progress.get("error") else (True, 3)
        if lease:
            lease_cleanup = leases.enter_context(ExitStack())
            lease_cleanup.callback(result_cache.release, cache_key, lease)
            # Another worker may have committed between our GET and SET NX.
            cached = result_cache.get(cache_key)
            if image and cached is None:
                cached = saved_image(row, cache_key, target)
            cache_hit = isinstance(cached, dict) and (
                isinstance(cached.get("documents"), list) and cached.get("incomplete") is False
                if target is None else isinstance(cached.get("regions"), list))
        progress.pop("cache_wait_started", None)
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
        parser_called = False
        try:
            if cache_hit:
                result = cached
            else:
                if data is None:
                    data = bytes(row.blob_sha_ref.data)
                    if suffix in MODERN:
                        # The native stage has already converted this file. Keep conversion
                        # within the current slice and never replace the original blob.
                        import httpx
                        try:
                            conversion_time = min(CONVERSION_SECONDS, max(.1, deadline - time.monotonic() - window - 2))
                            data, converted_name = convert(data, routed_name, timeout=conversion_time)
                        except (ValueError, httpx.HTTPError):
                            data = None
                            raise ParserUnavailable("ocr_page", "converter", "transport") from None
                parser_called = True
                result = call("ocr_page", data, converted_name or routed_name, ocr=True, provider=provider,
                              page_seconds=page_seconds, options={"target": target, "max_pixels": max_pixels,
                                                                   "cpu_budget": values["cpu_budget"]},
                              background=background)
            reason = result.get("error", "")
            if reason:
                # The sandbox returns a diagnostic token, never parser exception text.
                reason = reason if reason in {"raster_limit", "page_unavailable", "engine_timeout", "memory_limit"} else "page_failed"
            elif not cache_hit:
                if target is None and result.get("incomplete") is False and result.get("documents") and not any(
                        doc.get("error") for doc in result["documents"]):
                    result_cache.put(cache_key, {**result, "source_name": routed_name})
                elif target is not None and isinstance(result.get("regions"), list):
                    result_cache.put(cache_key, result)
        except ParserError as exc:
            result = {}
            reason = exc.reason
            rejected = not isinstance(exc, ParserUnavailable) and reason not in {"sandbox_timeout", "sandbox_memory_limit", "sandbox_failed"}
            # A transport timeout is a failed page, not an unavailable service.
            # Preserve the token so background retries can adapt their limits.
            if reason == "timeout":
                rejected = False
            unavailable = not rejected and reason in SERVICE_ERRORS
        except ValueError:
            result = {}
            reason, rejected = "invalid_ocr_response", True
        elapsed = round(time.monotonic() - started, 3)
        if not unavailable:
            progress["spent"] += elapsed
        delay = 0
        with transaction.atomic():
            current = locked_current(job.pk, job.token)
            from pipeline.ocr_cache_stats import record_attempt
            record_attempt(current.output, eligible=bool(cache_key), hit=cache_hit, called=parser_called)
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
                        if image and cache_key and not result["incomplete"]:
                            progress["image_plan_key"] = cache_key
                        if (cache_hit and name_independent and len(result["documents"]) == 1
                                and (image or result.get("source_name") == result["documents"][0]["name"])):
                            result["documents"][0]["name"] = routed_name
                        if image and not result["incomplete"] and len(result["documents"]) == 1:
                            doc = result["documents"][0]
                            if (doc["pages"] == 1 and not doc.get("error")
                                    and re.fullmatch("[0-9a-f]{64}", str(doc.get("pixel_sha256")))):
                                row.pixel_sha256 = doc["pixel_sha256"]
                                if re.fullmatch("[0-9a-f]{16}", str(doc.get("phash"))):
                                    row.image_phash = doc["phash"]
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
                        if image and cache_key and target == (0, 1) and len(progress["documents"]) == 1:
                            progress["image_page_key"] = cache_key
                        if cache_hit:
                            progress["cache_hits"] = progress.get("cache_hits", 0) + 1
                    progress["pages"][page_key(target)] = {
                        "state": state, "attempts": attempts, "seconds": round(elapsed + entry.get("seconds", 0), 3),
                        "error": reason, "cached": cache_hit, "max_pixels": max_pixels, "page_seconds": page_seconds,
                        "reduced_raster": max_pixels < values["max_pixels"],
                    }
            progress["last"] = {"document": target[0] if target else None, "page": target[1] if target else None,
                                "engine": provider, "seconds": elapsed, "error": reason}
            if target is not None and not reason and not cache_hit:
                records = [region["record"] for region in result.get("regions", [])]
                progress["last"]["timings"] = {
                    "page_total": result.get("page_total_seconds"),
                    "engine_init": sum(record.get("init_seconds", 0) for record in records),
                    "inference": sum(record.get("inference_seconds", 0) for record in records),
                }
            save_row(row, progress, values)
            current.output.pop("ocr_current", None)
            current.save(update_fields=["output"])
        if lease:
            lease_cleanup.close()
        if progress.get("error"):
            return False, 0
        if reason and (unavailable or not background):
            return True, delay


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
    selected = job.payload.get("full_attachment")
    work = [rows_by_id[selected]] if selected else rows
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        values = defaults() | (current.payload.get("ocr_configuration") or configuration())
        manual_retry = current.output.pop("ocr_manual_retry", False)
        if manual_retry:
            # Keep provider, mode and sampling policy of already committed pages.
            live = configuration()
            for key in ("page_seconds", "foreground_seconds", "attachment_seconds", "page_attempts", "service_attempts", "cpu_budget"):
                values[key] = live[key]
        current.payload = {**current.payload, "ocr_configuration": values}
        if manual_retry or (selected and not current.output.get("manual_started")):
            if selected:
                current.output["manual_started"] = True
            for row in work:
                progress = progress_for(row)
                progress.pop("error", None)
                progress.pop("background_wait_started", None)
                progress.pop("cache_wait_started", None)
                progress.update(spent=0, plan_attempts=0, service_attempts=0,
                                pages={key: page for key, page in progress["pages"].items() if page["state"] == "done"})
                if row.details.get("ocr_progress"):
                    save_row(row, progress, values)
        current.save(update_fields=["payload", "output"])

    pending = False
    if values["enabled"] and (background or values["mode"] != "full"):
        budget = limits(job.queue, job.kind)["soft"] - 10
        if background:
            provider = "rapidocr" if values["provider"] == "paddleocr" else values["provider"]
            window = request_seconds(provider, max(values["page_seconds"], 60))
            if window + 2 >= budget:
                raise ValueError("OCR worker timeout too short for configured page timeout")
            # Plans have no entry to adapt yet; reserve the configured window too.
            budget = min(budget, max(window + CONVERSION_SECONDS + 5, 90))
        else:
            budget = min(budget, values["foreground_seconds"])
        deadline = time.monotonic() + budget
        for row in work:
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
        for p in map(progress_for, work)
    )
    needs_deep = values["enabled"] and not background and (
        pending or values["mode"] == "full" and any(row.details.get("ocr_required") for row in rows)
    )
    with transaction.atomic():
        current = locked_current(job.pk, job.token)
        message = Message.objects.select_for_update().get(pk=job.payload["message_id"])
        from pipeline.ocr_cache_stats import COUNTERS
        output = {
            **{key: current.output[key] for key in COUNTERS if key in current.output},
            "text": "\n".join([parsed["text"]] + [row.text for row in rows]),
            "attachment_ids": ids, "partial": any(row.status != "ANALYZED" for row in rows),
            "next_stage": "ocr_deep" if needs_deep else "detection", "ocr_configuration": values,
            "ocr_revision": current.generation, "needs_deep": needs_deep,
        }
        finish(job.pk, job.token, output, terminal_error="ocr_incomplete" if background and failed else "")
        if needs_deep:
            enqueue_deep(current, values=values, content_id=message.content_id)
        else:
            enqueue("detection.detect", {"message_id": message.pk, "content_id": message.content_id,
                                         "ocr_job_id": str(job.pk), "ocr_revision": current.generation},
                    f"detect:{job.pk}:{current.generation}")


def enqueue_initial(upstream, values, *, content_id=None):
    key = "extraction_job_id" if upstream.kind == "extraction.extract" else "analysis_job_id"
    payload = {"message_id": upstream.payload["message_id"], key: str(upstream.pk), "ocr_configuration": values}
    if content_id:
        payload["content_id"] = content_id
    if values["mode"] == "full":
        enqueue("ocr.deep", payload, "ocr-deep:" + str(upstream.pk), max_attempts=3)
    else:
        enqueue("ocr.complete", payload, "ocr:" + str(upstream.pk), max_attempts=3)


def enqueue_deep(upstream, *, values=None, content_id=None):
    payload = {key: upstream.payload[key] for key in ("message_id", "extraction_job_id", "analysis_job_id")
               if key in upstream.payload}
    payload["ocr_configuration"] = values if values is not None else upstream.output["ocr_configuration"]
    if content_id:
        payload["content_id"] = content_id
    enqueue("ocr.deep", payload, "ocr-deep:" + str(upstream.pk), max_attempts=3)
