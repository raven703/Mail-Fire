"""Threat spans and window alignment shared with Trainer; no neural imports here."""
from app.ml_message_windows import processing_options

BIO = ("O", "B-THREAT", "I-THREAT")
IGNORE = -100


def validate_annotation(row):
    text = row["text"]
    status = row.get("span_annotation_status", "unannotated")
    if status not in {"complete", "partial", "unannotated"}:
        raise ValueError("Invalid span_annotation_status")
    spans = row.get("threat_spans", [])
    if not isinstance(spans, list):
        raise ValueError("threat_spans must be a list")
    previous = 0
    for span in spans:
        if not isinstance(span, dict) or set(span) != {"start", "end"}:
            raise ValueError("Each threat span needs start/end only")
        start, end = span["start"], span["end"]
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text):
            raise ValueError("Invalid Python Unicode span coordinates")
        if start < previous or not text[start:end].strip():
            raise ValueError("Spans must be sorted, nonoverlapping and nonempty")
        previous = end
    return status, spans



def token_targets(offsets, row):
    """All intersecting subwords are supervised; unknown text is never O.

    Boundaries inside a subword expand to that token. Distinct spans must not
    address the same token. BIO is global, independent of window boundaries.
    """
    status, spans = validate_annotation(row)
    labels = [0 if status == "complete" else IGNORE for _ in offsets]
    if status == "unannotated":
        return labels
    occupied = set()
    for span in spans:
        indices = [i for i, (start, end) in enumerate(offsets)
                   if start < span["end"] and end > span["start"] and end > start]
        if not indices or occupied.intersection(indices):
            raise ValueError("Span is unalignable or shares a subword with another span")
        for n, index in enumerate(indices):
            labels[index] = 1 if n == 0 else 2
        occupied.update(indices)
    return labels


def encode_row(tokenizer, row, options, limit):
    processing = processing_options(options)
    size, overlap = processing["max_length"], processing["window_overlap"]
    if overlap is None:
        raise ValueError("Multi-task requires windows")
    if size > min(limit, tokenizer.model_max_length):
        from app.inference_diagnostics import InferenceLimit
        raise InferenceLimit("inference_token_limit", max_window_tokens=size,
                             model_token_limit=min(limit, tokenizer.model_max_length))
    if not tokenizer.is_fast or tokenizer.num_special_tokens_to_add(pair=False) != 2:
        raise ValueError("Multi-task requires a fast BERT tokenizer with two special tokens")
    # This call intentionally tokenizes the full message before windowing.
    # Suppress only the tokenizer length warning for this call, not model errors.
    encoded = tokenizer(row["text"], add_special_tokens=False, truncation=False,
                        return_offsets_mapping=True, verbose=False)
    ids, offsets = encoded["input_ids"], encoded["offset_mapping"]
    targets = token_targets(offsets, row)
    windows, seen = [], set()
    budget = size - 2
    for start in range(0, max(1, len(ids)), budget - overlap):
        indices = list(range(start, min(start + budget, len(ids))))
        labels = [targets[i] if i not in seen else IGNORE for i in indices]
        seen.update(indices)
        sequence = [tokenizer.cls_token_id, *ids[start:start + budget], tokenizer.sep_token_id]
        if len(sequence) > min(size, limit, tokenizer.model_max_length):
            from app.inference_diagnostics import InferenceLimit
            raise InferenceLimit("inference_token_limit", token_count=len(sequence),
                                 model_token_limit=min(size, limit, tokenizer.model_max_length))
        windows.append({"input_ids": sequence, "attention_mask": [1] * len(sequence),
                        "token_labels": [IGNORE, *labels, IGNORE],
                        "token_indices": [-1, *indices, -1]})
        if start + budget >= len(ids):
            break
    return {"windows": windows, "offsets": offsets, "token_labels": targets}


def decode_spans(text, offsets, predictions):
    """Repair orphan I as B and reconstruct global, deduplicated character spans."""
    result, active = [], False
    for (start, end), label in zip(offsets, predictions):
        if end <= start:
            continue
        if label == 0:
            active = False
        elif label == 1 or not result or not active:
            result.append({"start": start, "end": end})
            active = True
        else:
            result[-1]["end"] = end
    return [{**span, "text": text[span["start"]:span["end"]]} for span in result]
