"""Shared semantic normalization and explicit, rule-local exclusions."""
import hashlib
import re
from time import monotonic

from app.semantic_text import PreparedText, prepare
from app.text_normalizer import configuration, normalized_variant, VERSION


def with_offsets(text, value, offsets, stats):
    return PreparedText(value, text.source, offsets, {
        **text.stats, **stats, "prepared_chars": len(value),
        "text_sha256": hashlib.sha256(value.encode()).hexdigest(),
    })


def normalized_input(text, config, *, preview=False):
    """Reuse the original source map; generated changes never invent coordinates."""
    text = prepare(text)
    cfg = configuration(config)
    if not cfg["enabled"] or (not cfg["apply_neural"] and not preview):
        return text
    tick = monotonic()
    value, ranges, changes = normalized_variant(str(text), cfg["sensitivity"])
    offsets, changed = [], []
    for i, (a, b) in enumerate(ranges):
        source_points = text.offsets[a:b]
        # Map only proven literal, contiguous ranges.
        point = source_points[0] if b == a+1 and source_points else None
        if b != a+1 or str(text)[a:b] != value[i]:
            changed.append((i, i+1))
        if i and ranges[i-1][1] != a:
            changed.append((max(0, i-1), i+1))
        offsets.append(point)
    if changes and not changed and value:
        changed = [(0, len(value))]
    stats = {"version": VERSION, "transforms": changes, "deterministic_ms":
             round((monotonic()-tick)*1000, 3)}
    deterministic = value
    if cfg["rut5_enabled"]:
        from app.rut5_normalizer import restore
        try:
            edits, info = restore(value, changed, cfg["rut5_scope"])
            for a, b, replacement in reversed(edits):
                old = value[a:b]
                value = value[:a] + replacement + value[b:]
                from difflib import SequenceMatcher
                mapped = [None] * len(replacement)
                for x, y, length in SequenceMatcher(None, old, replacement, autojunk=False).get_matching_blocks():
                    mapped[y:y+length] = offsets[a+x:a+x+length]
                offsets[a:b] = mapped
            if not preview:
                info.pop("candidates", None)
            stats["rut5"] = info
        except Exception as exc:
            # Deterministic analysis still runs, but degradation is visible.
            stats["rut5"] = {"error": type(exc).__name__, "accepted": 0}
    if preview:
        stats["deterministic_text"] = deterministic
    return with_offsets(text, value, offsets, {"normalization": stats})


def exclusion_ranges(text, phrases):
    """Literal whole phrases, case-insensitive; no morphology or substring stems."""
    hits = []
    for phrase in phrases:
        phrase = phrase.strip()
        if not phrase:
            continue
        pattern = r"(?<!\w)" + r"\s+".join(re.escape(p) for p in phrase.split()) + r"(?!\w)"
        hits.extend((m.start(), m.end()) for m in re.finditer(pattern, text, re.IGNORECASE))
    merged = []
    for a, b in sorted(set(hits)):
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
        else:
            merged.append((a, b))
    return merged


def apply_input_exclusions(text, config):
    text = prepare(text)
    if config.get("ml_exclusion_mode", "off") != "input":
        return text
    ranges = exclusion_ranges(text, config.get("exclude_phrases", ()))
    if not ranges:
        return text
    chars, offsets = list(text), list(text.offsets)
    # Preserve length and line boundaries, so exact context projections stay valid.
    for a, b in ranges:
        for i in range(a, b):
            if chars[i] not in "\r\n":
                chars[i], offsets[i] = " ", None
    return with_offsets(text, "".join(chars), offsets,
                        {"ml_exclusions": {"mode": "input", "count": len(ranges),
                                           "ranges": [{"start": a, "end": b} for a, b in ranges]}})


def exclude_evidence(prediction, text, config):
    """Filter only located BIO evidence; never erase a classification decision."""
    if config.get("ml_exclusion_mode", "off") != "evidence" or not prediction:
        return prediction
    ranges = exclusion_ranges(text, config.get("exclude_phrases", ()))
    if not ranges:
        return prediction
    def allowed(span):
        a, b = span.get("start"), span.get("end")
        return not (type(a) is int and type(b) is int and
                    any(x <= a and b <= y for x, y in ranges))
    spans = prediction.get("threat_spans", [])
    kept = [span for span in spans if allowed(span)]
    return {**prediction, "threat_spans": kept,
            "original_threat_spans": text.mapped_spans(kept),
            "ml_exclusions": {"mode": "evidence", "count": len(spans)-len(kept)}}


def preview(text, config):
    prepared = prepare(text)
    result = normalized_input(prepared, config, preview=True)
    stats = result.stats.get("normalization", {})
    return {"original": text, "prepared": str(prepared),
            "deterministic": stats.get("deterministic_text", str(prepared)),
            "model_input": str(result) if configuration(config)["apply_neural"] else str(prepared),
            "normalization": {k: v for k, v in stats.items() if k != "deterministic_text"},
            "rut5_text": str(result)}


def source_window(text, base, start, end):
    """Project a normalized window to the original prepared input for LLM."""
    if text is base or str(text) == str(base):
        return start, end
    points = [point for point in text.offsets[start:end] if point is not None]
    if not points:
        return 0, 0
    lo, hi = min(a for a, _ in points), max(b for _, b in points)
    selected = [i for i, point in enumerate(base.offsets)
                if point is not None and point[0] < hi and point[1] > lo]
    return (selected[0], selected[-1] + 1) if selected else (0, 0)
