"""Development-only threat spans and window alignment; no neural imports here."""
import json

from app.ml import group_hash
from app.ml_message_windows import processing_options
from app.ml_split import partition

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


def read_rows(path, category):
    """Never normalize/strip text: offsets address the original Python string."""
    rows, ids, hashes = [], set(), set()
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"Line {number}: expected object")
        for field in ("id", "group_id", "text"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"Line {number}: missing {field}")
        labels = row.get("labels")
        if not isinstance(labels, list) or labels not in ([], [category]):
            raise ValueError(f"Line {number}: expected binary threat labels")
        if row.get("split") not in {"train", "validation", "test"}:
            raise ValueError("Multi-task datasets require locked train/validation/test splits")
        if row.get("annotation_status", "reviewed") != "reviewed" or row.get("parse_status", "ok") != "ok":
            raise ValueError("Only reviewed, parsed records are supported")
        _, spans = validate_annotation(row)
        if spans and not labels:
            raise ValueError("SAFE message cannot contain threat spans")
        key = group_hash(row["text"])
        if row["id"] in ids or key in hashes:
            raise ValueError("Duplicate id or normalized text")
        ids.add(row["id"])
        hashes.add(key)
        rows.append(row)
    if not rows:
        raise ValueError("Empty multi-task dataset")
    from app.semantic_text import dataset_version
    dataset_version(rows)
    partition({group_hash(r["text"]): r for r in rows}, seed=42)
    return rows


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
    if overlap is None or size > min(limit, tokenizer.model_max_length):
        raise ValueError("Multi-task requires windows within model/tokenizer capacity")
    if not tokenizer.is_fast or tokenizer.num_special_tokens_to_add(pair=False) != 2:
        raise ValueError("Multi-task requires a fast BERT tokenizer with two special tokens")
    encoded = tokenizer(row["text"], add_special_tokens=False, truncation=False,
                        return_offsets_mapping=True)
    ids, offsets = encoded["input_ids"], encoded["offset_mapping"]
    targets = token_targets(offsets, row)
    windows, seen = [], set()
    budget = size - 2
    for start in range(0, max(1, len(ids)), budget - overlap):
        indices = list(range(start, min(start + budget, len(ids))))
        labels = [targets[i] if i not in seen else IGNORE for i in indices]
        seen.update(indices)
        sequence = [tokenizer.cls_token_id, *ids[start:start + budget], tokenizer.sep_token_id]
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


def annotation_metrics(rows, encodings, predictions):
    """Partial positives cannot establish precision or exact-span false alarms."""
    complete = dict(tp=0, fp=0, fn=0, tn=0, correct=0, known=0)
    partial = dict(correct=0, known=0, positive=0, detected_positive=0)
    span_counts = dict(tp=0, fp=0, fn=0, messages=0)
    for row, encoded, predicted in zip(rows, encodings, predictions):
        status = row.get("span_annotation_status", "unannotated")
        target = encoded["token_labels"]
        if len(target) != len(predicted):
            raise ValueError("One prediction per original token is required")
        if status == "complete":
            for truth, hit in zip(target, predicted):
                if truth == IGNORE:
                    continue
                complete["known"] += 1
                complete["correct"] += int(truth == hit)
                complete["tp" if truth > 0 and hit > 0 else "fn" if truth > 0
                         else "fp" if hit > 0 else "tn"] += 1
            # Compare at token-aligned boundaries, not impossible subword cuts.
            gold = {(s["start"], s["end"]) for s in decode_spans(row["text"], encoded["offsets"], target)}
            found = {(s["start"], s["end"]) for s in decode_spans(row["text"], encoded["offsets"], predicted)}
            span_counts["tp"] += len(gold & found)
            span_counts["fp"] += len(found - gold)
            span_counts["fn"] += len(gold - found)
            span_counts["messages"] += 1
        elif status == "partial":
            for truth, hit in zip(target, predicted):
                if truth == IGNORE:
                    continue
                partial["known"] += 1
                partial["correct"] += int(truth == hit)
                partial["positive"] += int(truth > 0)
                partial["detected_positive"] += int(truth > 0 and hit > 0)

    def rates(counts):
        tp, fp, fn = (counts[k] for k in ("tp", "fp", "fn"))
        return {**counts, "precision": tp / (tp + fp) if tp + fp else None,
                "recall": tp / (tp + fn) if tp + fn else None,
                "f1": 2 * tp / (2 * tp + fp + fn) if 2 * tp + fp + fn else None}

    return {"complete_token": {**rates(complete),
                "bio_accuracy": complete["correct"] / complete["known"] if complete["known"] else None},
            "complete_span_token_aligned": rates(span_counts),
            "partial_token": {**partial, "precision": None, "f1": None,
                "bio_accuracy": partial["correct"] / partial["known"] if partial["known"] else None,
                "annotated_positive_recall": partial["detected_positive"] / partial["positive"]
                if partial["positive"] else None}}