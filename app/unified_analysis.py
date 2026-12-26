"""One isolated request owns the deterministic analysis of one mail."""
import base64
import hashlib
from copy import deepcopy
import time
import uuid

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
    for name, mime, data in raw:
        key = (hashlib.sha256(data).digest(), name, mime)
        previous = native_cache.get(key)
        if (previous is not None and budget[0] + previous[2] <= settings().max_objects
                and budget[1] + previous[3] <= settings().max_expanded_bytes):
            text, details, objects, expanded = previous
            budget[0] += objects
            budget[1] += expanded
            details = deepcopy(details)
            status = "ANALYZED"
        else:
            before = budget.copy()
            text, status, details = extract(data, name, budget=budget, mime=mime, use_ocr=False, precharged=True)
            if status == "ANALYZED" and not details.get("ocr_required") and not details.get("error"):
                native_cache[key] = (text, details, budget[0] - before[0], budget[1] - before[1])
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
    if any(engines.values()):
        objects = [("body", "body.txt", parsed["text"].encode(), None)]
        objects.extend((row["id"], name, data, row["text"]) for row, (name, _, data) in zip(rows, raw))
        for identifier, name, data, extracted_text in objects:
            try:
                scanned = static_scan(data, name, engines=engines, extracted_text=extracted_text)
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
            "timings": timings}
