"""Opt-in second pass for multi-task inference; never discard the primary text."""
import math
import re
from time import monotonic

from app.check_diagnostics import unavailable
from app.inference_diagnostics import failure

MAX_CHECKS = 3
MAX_CONTEXT_CHARS = 1600
# Explicit field labels, not arbitrary boilerplate removal. Keep full text too.
FIELD = re.compile(r"(?im)(?:^|(?<=\s))(?:сообщение|message|резюме поиска|search summary)\s*:\s*")
BOUNDARY = re.compile(r"\n\s*\n|(?<=[.!?…])\s+(?=[А-ЯA-ZЁ])|\n+(?=[А-ЯA-ZЁ])")
WORDS = re.compile(r"\w+", re.UNICODE)


def candidates(text, spans, exact_spans=()):
    """Return bounded complete local blocks, in original prepared coordinates."""
    blocks = []
    start = 0
    for m in BOUNDARY.finditer(text):
        blocks.append((start, m.start()))
        start = m.end()
    blocks.append((start, len(text)))
    # Never slice a long unpunctuated block in the middle of an assertion.
    rows = []
    for span in (*spans, *exact_spans):
        a, b = span.get("start"), span.get("end")
        if type(a) is not int or type(b) is not int or not 0 <= a < b <= len(text):
            continue
        # A single newline can be a mail soft wrap inside an assertion or
        # condition. Prefer the whole paragraph before sentence neighbours.
        paragraph_start = 0
        paragraph_end = len(text)
        for boundary in re.finditer(r"\n\s*\n", text):
            if boundary.end() <= a:
                paragraph_start = boundary.end()
            elif boundary.start() >= b:
                paragraph_end = boundary.start()
                break
        rows.append((paragraph_start, paragraph_end, "local_context", paragraph_end - paragraph_start))
        indices = [i for i, (x, y) in enumerate(blocks) if x < b and y > a]
        if not indices:
            continue
        first, last = indices[0], indices[-1]
        x, y = blocks[first][0], blocks[last][1]
        # Include adjacent sentences if bounded; do not strip a nearby negation.
        if first and y - blocks[first - 1][0] <= MAX_CONTEXT_CHARS:
            x = blocks[first - 1][0]
        if last + 1 < len(blocks) and blocks[last + 1][1] - x <= MAX_CONTEXT_CHARS:
            y = blocks[last + 1][1]
        rows.append((x, y, "local_context", b - a))
    fields = list(FIELD.finditer(text))
    for i, m in enumerate(fields):
        # A labelled body field ends at the next field, or the document end.
        # Search summaries are one line; do not consume the next notification.
        end = fields[i + 1].start() if i + 1 < len(fields) else len(text)
        if "резюме" in m.group().lower() or "summary" in m.group().lower():
            line = text.find("\n", m.end(), end)
            if line != -1:
                end = line
        rows.append((m.end(), end, "labelled_content", end - m.end()))
    result, seen = [], set()
    for a, b, source, weight in sorted(rows, key=lambda x: (x[2] != "labelled_content", -x[3], x[0])):
        part = text[a:b]
        left = len(part) - len(part.lstrip())
        right = len(part.rstrip())
        a, b = a + left, a + right
        part = text[a:b]
        if not part or len(part) > MAX_CONTEXT_CHARS or len(WORDS.findall(part)) < 3:
            continue
        if part == text or part in seen:
            continue
        seen.add(part)
        result.append({"start": a, "end": b, "source": source})
        if len(result) == MAX_CHECKS:
            break
    return result


def confirm(text, primary, lower, upper, classify, exact_spans=()):
    """Keep provenance; errors are incomplete, not negative results."""
    if not all(type(v) in (int, float) and math.isfinite(v) for v in (lower, upper, primary["confidence"])) or not 0 <= lower < upper <= 1:
        raise ValueError("Invalid dual thresholds")
    score = primary["confidence"]
    if not 0 <= score <= 1:
        raise ValueError("Invalid primary score")
    trace = {"primary_score": score, "model_threshold": lower, "rule_threshold": upper,
             "bio_spans": primary.get("threat_spans", []), "checks": [],
             "primary_input_chars": len(text), "primary_word_count": len(WORDS.findall(text))}
    result = {**primary, "dual_threshold": trace}
    result.update(threshold=upper, matched=score >= upper)
    if primary.get("coverage") in {"sampled", "incomplete"}:
        trace["decision"] = "incomplete"
        result.update(coverage="incomplete", matched=None, reason_code="attachment_sampling"
                      if primary["coverage"] == "sampled" else primary.get("reason_code", "inference_error"))
        return result
    if score >= upper:
        trace["decision"] = "primary_confirmed"
        return result
    if score < lower:
        trace["decision"] = "below_model_threshold"
        return result
    errors = []
    for row in candidates(text, trace["bio_spans"], exact_spans):
        a, b = row["start"], row["end"]
        context = text[a:b]
        started = monotonic()
        try:
            local = classify(context)
            if local.get("coverage") in {"sampled", "incomplete"}:
                error = {"error": local.get("error", "dual_context_incomplete"),
                         "reason_code": "attachment_sampling" if local["coverage"] == "sampled"
                         else local.get("reason_code", "inference_error"),
                         "inference_diagnostics": local.get("inference_diagnostics")}
            else:
                value = local["confidence"]
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                    raise ValueError("Invalid local score")
                trace["checks"].append({**row, "score": value})
                continue
        except Exception as exc:
            error = failure(exc, context, started)
        errors.append(error)
        trace["checks"].append({**row, **error})
    best = max((row for row in trace["checks"] if "score" in row),
               key=lambda row: row["score"], default=None)
    if best and best["score"] >= upper:
        trace["decision"] = "context_confirmed"
        result["confidence"] = best["score"]
        result["matched"] = True
        result["confirmed_context"] = best
    elif errors:
        trace["decision"] = "incomplete"
        result.update(unavailable("inference_error", errors), matched=None)
    else:
        trace["decision"] = "unconfirmed"
    return result
