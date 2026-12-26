"""Portable, context-free inputs and results for attachment handlers."""
import hashlib
from pathlib import PurePosixPath


def identity(name, mime, data):
    return [hashlib.sha256(data).hexdigest(), PurePosixPath(name.lower()).suffix, mime]


def reusable_native(status, details):
    # Native extraction can finish normally while OCR is still required.
    # Preserve PARTIAL and the OCR requirement when reusing that stage.
    pending_ocr = status == "PARTIAL" and details.get("ocr_required") is True
    return (status == "ANALYZED" or pending_ocr) and not any(details.get(key) for key in
        ("error", "reason_code", "ocr_failed", "native_page_limit",
         "legacy_office_pdf_fallback", "table_notes_unavailable"))



def static_result(value):
    return all(state in {"OK", "DISABLED"} for state in value["engines"].values())


def static_filename(value, name):
    return {**value, "findings": [{**hit, **({"filename": name} if "filename" in hit else {})}
                                  for hit in value["findings"]]}


def valid_cost(cost):
    return isinstance(cost, list) and len(cost) == 2 and all(type(value) is int and value >= 0 for value in cost)
