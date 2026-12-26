"""One isolated request owns the deterministic analysis of one mail."""
import base64
import hashlib
import json
from copy import deepcopy
import time
import uuid

from app.attachment_results import reusable_native, identity, static_filename, static_result, valid_cost
from app.config import settings


def analyze_message(payload, ocr):
    from app.mail import parse_mail
    from app.extraction import extract, ocr_filename
    from app.ocr_evidence import evidence
    from app.detection_evidence import analyze
    from app.advanced_detectors import static_scan

    started = time.monotonic()
    original = base64.b64decode(payload.pop("original"), validate=True)
    if not original or len(original) > settings().max_message_bytes:
        raise ValueError("Message limit")
    config = payload["configuration"]
    parsed = parse_mail(original)
    from app.rule_scope import with_direction
    config = with_direction(config, parsed["sender"], parsed["recipients"])
    del original
    timings = {"mail": time.monotonic() - started}
    raw = parsed.pop("attachments")
    if len(raw) > settings().max_objects:
        raise ValueError("Attachment count limit")
    rows, documents = [], [{"id": "body", "text": parsed["text"]}]
    # Reserve every original before descending into any container. An archive
    # may exhaust the expansion budget without hiding later mail attachments.
    budget = [len(raw), sum(len(data) for _, _, data in raw)]
    if budget[1] > settings().max_expanded_bytes:
        raise ValueError("Attachment extraction limit")
    start = time.monotonic()
    native_cache = {}
    shared = payload.get("attachment_cache") if not payload["ocr_enabled"] else None
    accounting, fingerprints = [], []
    for index, (name, mime, data) in enumerate(raw):
        fingerprint = identity(name, mime, data)
        fingerprints.append(fingerprint)
        key = tuple(fingerprint)
        candidate = shared[index] if shared is not None and index < len(shared) else None
        if not candidate or candidate["identity"] != fingerprint:
            candidate = {}
        previous = native_cache.get(key) or candidate.get("native")
        reused = isinstance(previous, dict) and valid_cost(previous.get("cost")) and (
            budget[0] + previous["cost"][0] <= settings().max_objects
            and budget[1] + previous["cost"][1] <= settings().max_expanded_bytes
        )
        cost = None
        if reused:
            text, details = previous["text"], deepcopy(previous["details"])
            budget[0] += previous["cost"][0]
            budget[1] += previous["cost"][1]
            status = previous["status"]
        else:
            before = budget.copy()
            text, status, details = extract(data, name, budget=budget, mime=mime, use_ocr=False, precharged=True)
            if reusable_native(status, details):
                cost = [budget[0] - before[0], budget[1] - before[1]]
                native_cache[key] = {"text": text, "status": status, "details": details, "cost": cost}
        accounting.append({"native_hit": reused, "native_cost": cost})
        required = bool(details.get("ocr_required"))
        attempted = required and payload["ocr_enabled"]
        if attempted:
            result = ocr(data, ocr_filename(name, mime))
            if result["status"] == "FAILED" and text.strip() and details.get("text_provenance_version") == 1:
                # A rejected OCR object must not erase already extracted native
                # text. Transport failures still follow the broker retry path.
                status = "PARTIAL"
                details = {**details, "ocr_failed": True,
                           "error": result["details"].get("error") or "OCR extraction failed"}
            else:
                text, status, details = result["text"], result["status"], result["details"]
        details = {**details, **evidence(details, status, required=required,
                                        enabled=payload["ocr_enabled"], attempted=attempted)}
        identifier = str(uuid.uuid4())
        rows.append({"id": identifier, "name": name, "mime": mime, "text": text,
                     "status": status, "details": details})
        documents.append({"id": identifier, "text": text})
    timings["extraction_ocr"] = time.monotonic() - start
    start = time.monotonic()
    combined = "\n".join(d["text"] for d in documents)
    result = analyze({"text": combined, "configuration": config, "documents": documents,
                      "attachments": rows})
    timings["detection"] = time.monotonic() - start
    start = time.monotonic()
    enabled = config["settings"].get("detectors", {})
    engines = {key: enabled.get(key, True) for key in ("static_files", "secrets")}
    cache_bytes = 0
    if any(engines.values()):
        objects = [("body", "body.txt", parsed["text"].encode(), None)]
        objects.extend((row["id"], name, data, row["text"]) for row, (name, _, data) in zip(rows, raw))
        for index, (identifier, name, data, extracted_text) in enumerate(objects, start=-1):
            try:
                entry = accounting[index] if index >= 0 else None
                candidate = shared[index] if shared is not None and 0 <= index < len(shared) else None
                previous = candidate.get("static") if candidate and candidate["identity"] == fingerprints[index] else None
                digest = hashlib.sha256((extracted_text or "").encode()).hexdigest() if entry is not None else None
                if previous is not None and previous["text_sha"] == digest:
                    scanned = static_filename(previous["result"], name)
                    entry["static_hit"] = True
                else:
                    if entry is not None:
                        entry["static_hit"] = False
                    scanned = static_scan(data, name, engines=engines, extracted_text=extracted_text)
                    if candidate and candidate.get("store") and static_result(scanned):
                        value = {"text_sha": digest, "result": static_filename(scanned, "")}
                        size = len(json.dumps(value, ensure_ascii=False).encode())
                        if size <= 256 * 1024 and cache_bytes + size <= 2 * 1024**2:
                            entry["static"] = value
                            cache_bytes += size
                result["findings"].extend({**hit, "document_id": identifier} for hit in scanned["findings"])
                for engine, state in scanned["engines"].items():
                    if state not in {"OK", "DISABLED"}:
                        result["engine_errors"].append({"engine": engine, "error": state})
            except Exception as exc:
                result["engine_errors"].append({"engine": "static_scan", "error": type(exc).__name__})
    else:
        result["skipped_checks"].extend(engines)
    # Encode only after the helpers have released their IPC buffers.
    for row, (_, _, data) in zip(rows, raw):
        row["data"] = base64.b64encode(data).decode()
        result["findings"].extend(row["details"].get("findings", []))
    timings["static_scan"] = time.monotonic() - start
    return {"parsed": parsed, "attachments": rows, "text": combined, "evidence": result,
            "timings": timings, **({"attachment_cache": accounting} if shared is not None else {})}
