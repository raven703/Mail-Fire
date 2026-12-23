"""Persist/display OCR evidence and filter text using parser-owned provenance."""
from pathlib import PurePath

OCR_MIN_CONFIDENCE = .60

LABELS = {
    "done": "Выполнен", "empty": "Текст не найден",
    "not_required": "Не требуется", "skipped": "Пропущен",
    "sampled": "Проверена выборка", "error": "Ошибка", "pending": "Ожидает", "unknown": "Нет данных",
}
ENGINES = {"rapidocr": "RapidOCR", "tesseract": "Tesseract", "surya": "Surya"}


def pages(details):
    records = details.get("ocr", [])
    return [p for p in records if isinstance(p, dict)] if isinstance(records, list) else []


def evidence(details, status, *, required=None, enabled=None, attempted=False):
    details = details if isinstance(details, dict) else {}
    records = pages(details)
    engines = sorted({p.get("engine") or p.get("backend") for p in records
                      if isinstance(p.get("engine") or p.get("backend"), str)
                      and (p.get("engine") or p.get("backend"))})
    if details.get("ocr_failed") is True or ((attempted or records) and status in {"FAILED", "ENCRYPTED", "UNSUPPORTED"}):
        state = "error"
    elif records:
        state = "done" if any(str(b.get("text", "")).strip()
                              for p in records for b in (p.get("blocks") or [])
                              if isinstance(b, dict)) else "empty"
    elif attempted:
        state = "unknown"
    elif required and enabled is False:
        state = "skipped"
    elif required and enabled is True:
        state = "pending"
    elif required is False and status == "ANALYZED":
        state = "not_required"
    else:
        state = "unknown"
    return {"ocr_state": state, "ocr_engines": engines}


def display(details, status):
    details = details if isinstance(details, dict) else {}
    meta = details if details.get("ocr_state") in LABELS else evidence(details, status)
    state = meta["ocr_state"]
    saved_engines = meta.get("ocr_engines", [])
    engines = ", ".join(ENGINES.get(e, e) for e in saved_engines if isinstance(e, str)) if isinstance(saved_engines, list) else ""
    return LABELS[state], engines or ("Нет данных" if state in {"done", "empty", "error", "unknown"} else "—")


def filter_provenance_text(text, details, records):
    """Use exact parser offsets, not substring search, for mixed documents.

    Native spans remain available when individual OCR pages cannot be aligned.
    Unknown non-whitespace gaps are never sent to models as trusted text.
    """
    def valid(start, end):
        return type(start) is int and type(end) is int and 0 <= start <= end <= len(text)

    def stats(reason, accepted=0, skipped=0):
        return {"reason": reason, "accepted": accepted, "skipped": skipped}

    native = details.get("native_text_ranges")
    if not isinstance(native, list) or any(not isinstance(r, list) or len(r) != 2 or not valid(*r) for r in native):
        return "", stats("ocr_alignment_unknown")
    ranges = sorted((a, b) for a, b in native if a < b)
    if any(b > c for (_, b), (c, _) in zip(ranges, ranges[1:])):
        return "", stats("ocr_alignment_unknown")
    accepted = skipped = 0
    known = list(ranges)
    keep = list(ranges)
    raw_records = details.get("ocr", [])
    unknown = not isinstance(raw_records, list) or len(raw_records) != len(records)
    for page in records:
        a, b = page.get("text_start"), page.get("text_end")
        blocks = page.get("blocks")
        if not valid(a, b) or any(a < end and start < b for start, end in known):
            unknown = True
            continue
        if a < b:
            known.append((a, b))
        if not isinstance(blocks, list) or any(
                not isinstance(block, dict) or not isinstance(block.get("text"), str) for block in blocks):
            unknown = True
            continue
        separator = " " if (page.get("engine") or page.get("backend")) == "tesseract" else "\n"
        if text[a:b] != separator.join(block["text"] for block in blocks):
            unknown = True
            continue
        offset = a
        for block in blocks:
            value = block["text"]
            confidence = block.get("confidence")
            if value.strip():
                if type(confidence) in (int, float) and OCR_MIN_CONFIDENCE <= confidence <= 1:
                    keep.append((offset, offset + len(value)))
                    accepted += 1
                else:
                    skipped += 1
            offset += len(value) + len(separator)
    # Check provenance completeness without allocating a per-character map.
    cursor = 0
    for a, b in sorted(known):
        if text[cursor:a].strip():
            unknown = True
        cursor = max(cursor, b)
    if text[cursor:].strip():
        unknown = True
    if not records and (details.get("ocr_state") in {"done", "empty", "error"} or
                        details.get("ocr_state") == "unknown" and details.get("ocr_required")):
        unknown = True
    # Keep offsets and separators. Mask untrusted non-whitespace between spans.
    pieces, cursor = [], 0
    for a, b in sorted(keep):
        pieces.extend(("".join(c if c.isspace() else " " for c in text[cursor:a]), text[a:b]))
        cursor = b
    pieces.append("".join(c if c.isspace() else " " for c in text[cursor:]))
    filtered = "".join(pieces)
    if details.get("ocr_state") == "error" or details.get("ocr_failed") is True:
        return filtered, stats("ocr_failed", accepted, skipped)
    if unknown:
        return filtered, stats("ocr_alignment_unknown", accepted, skipped)
    if not records:
        return filtered, None
    return filtered, stats("ocr_low_confidence" if skipped else "ocr_empty" if not filtered.strip() else "",
                           accepted, skipped)


def filter_ocr_text(text, details, filename=""):
    """Mask unreliable OCR blocks while retaining verified native text and offsets."""
    details = details if isinstance(details, dict) else {}
    records = pages(details)
    if type(details.get("text_provenance_version")) is int and details["text_provenance_version"] == 1:
        return filter_provenance_text(text, details, records)
    image = PurePath(filename.lower()).suffix in {".png", ".jpg", ".jpeg", ".gif", ".tif", ".tiff", ".bmp", ".webp"}
    if not records:
        ocr_used = details.get("ocr_state") in {"done", "error"} or (
            details.get("ocr_state") == "unknown" and (details.get("ocr_engines") or details.get("ocr_required")))
        if text.strip() and (image or ocr_used):
            return "", {"reason": "ocr_alignment_unknown", "skipped": 0, "accepted": 0}
        return text, None
    cursor = 0
    masked = []
    skipped = accepted = 0
    for page in records:
        raw_blocks = page.get("blocks", [])
        if not isinstance(raw_blocks, list) or any(
                not isinstance(b, dict) or not isinstance(b.get("text"), str) for b in raw_blocks):
            return "", {"reason": "ocr_alignment_unknown", "skipped": skipped, "accepted": 0}
        blocks = raw_blocks
        if not blocks or not any(b["text"].strip() for b in blocks):
            continue
        separator = " " if (page.get("engine") or page.get("backend")) == "tesseract" else "\n"
        # Locate whole OCR page before masking individual blocks; never search
        # and remove a single matching phrase from native text.
        page_text = separator.join(b["text"] for b in blocks)
        start = text.find(page_text, cursor)
        if start < 0 or text.find(page_text, start + 1) >= 0:
            # Extraction may have normalized the combined document. Do not send
            # text with an unverified OCR/native boundary to the models.
            return "", {"reason": "ocr_alignment_unknown", "skipped": skipped + len(blocks), "accepted": 0}
        offset = start
        for block in blocks:
            value = block["text"]
            confidence = block.get("confidence")
            if type(confidence) not in (int, float) or not OCR_MIN_CONFIDENCE <= confidence <= 1:
                masked.append((offset, offset + len(value)))
                skipped += 1
            else:
                accepted += 1
            offset += len(value) + len(separator)
        cursor = start + len(page_text)
    pieces, cursor = [], 0
    for start, end in masked:
        pieces.extend((text[cursor:start], " " * (end - start)))
        cursor = end
    pieces.append(text[cursor:])
    filtered = "".join(pieces)
    if image and text.strip() and not accepted and not skipped:
        return "", {"reason": "ocr_alignment_unknown", "skipped": 0, "accepted": 0}
    return filtered, {"reason": "ocr_low_confidence" if skipped else "ocr_empty" if not filtered.strip() else "",
                      "skipped": skipped, "accepted": accepted}
