"""Local-only dataset preparation. No generated training content or network access."""
import csv
import hashlib
import json
import re
import sys
import gc
from collections import Counter
from pathlib import Path

from app.ml import group_hash

MAX_EML_BYTES = 20 * 1024 * 1024
PRELIMINARY_LABELS = ("positive", "hard_negative", "negative", "unknown")
REVIEW_FIELDS = ("subject", "body", "sources", "annotation_status", "parse_status", "text_preparation_version", "text_preparation")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def emit(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


def eml_row(path, root, labels):
    # Compatibility wrapper for callers importing a single EML.
    from app.trainer_mail import MailReader

    return MailReader().read(path, root.name, labels)[0]


class Groups:
    def __init__(self):
        self.parents = {}

    def find(self, key):
        self.parents.setdefault(key, key)
        while self.parents[key] != key:
            self.parents[key] = self.parents[self.parents[key]]
            key = self.parents[key]
        return key

    def union(self, a, b):
        a, b = sorted((self.find(a), self.find(b)))
        self.parents[b] = a


def normalize(row):
    if not isinstance(row, dict):
        raise ValueError("Expected a row object")
    if "text" not in row:
        subject, body = row.get("subject", ""), row.get("body", "")
        if not isinstance(subject, str) or not isinstance(body, str):
            raise ValueError("Invalid subject/body")
        row = {**row, "text": (subject.strip() + "\n" + body.strip()).strip()}
    text, labels = row.get("text"), row.get("labels")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Missing text")
    if (not isinstance(labels, list) or not all(isinstance(v, str) and v.strip() for v in labels)
            or len(set(labels)) != len(labels)):
        raise ValueError("Invalid labels (must be a JSON list)")
    key = group_hash(text.strip())
    ident, group = row.get("id") or key, row.get("group_id") or key
    if not all(isinstance(v, str) and v.strip() for v in (ident, group)):
        raise ValueError("Invalid id or group")
    result = {"id": ident, "group_id": group, "labels": sorted(labels),
              "text": text if row.get('text_preparation_version') else text.strip()}
    for field in REVIEW_FIELDS:
        if field in row:
            result[field] = row[field]
    if row.get("split"):
        if row["split"] not in ("train", "validation", "test"):
            raise ValueError("Invalid split")
        result["split"] = row["split"]
    return result


def deduplicate(rows):
    groups, seen, ids = Groups(), {}, {}
    duplicates = []
    for raw in rows:
        row = normalize(raw)
        key = group_hash(row["text"])
        if row["id"] in ids and ids[row["id"]] != key:
            raise ValueError("Same id refers to different content")
        ids[row["id"]] = key
        for source in row.get("sources", []):
            if source.get("root_id"):
                groups.union(row["group_id"], source["root_id"])
        if key in seen:
            first = seen[key]
            if first["labels"] != row["labels"] or first.get("split") != row.get("split"):
                raise ValueError("Duplicate content has conflicting labels or split; resolve manually")
            groups.union(first["group_id"], row["group_id"])
            if first.get("annotation_status", "parse_status") != row.get("annotation_status", "parse_status"):
                raise ValueError("Duplicate content has conflicting annotation status")
            if "sources" in row:
                first.setdefault("sources", []).extend(s for s in row["sources"] if s not in first["sources"])
            duplicates.append({"kept_id": first["id"], "duplicate_id": row["id"]})
        else:
            seen[key] = row
    result = list(seen.values())
    if not result:
        raise ValueError("Empty dataset")
    assignments = {}
    for row in result:
        row["group_id"] = groups.find(row["group_id"])
        if "split" in row:
            previous = assignments.setdefault(row["group_id"], row["split"])
            if previous != row["split"]:
                raise ValueError("Merged group crosses existing splits")
    return result, duplicates


def raw_rows(path, fmt, labels):
    if fmt in ("eml", "msg", "auto"):
        from app.trainer_mail import MailReader

        reader = MailReader()
        files = sorted(p for p in path.rglob("*") if p.suffix.lower() in (".eml", ".msg")) if path.is_dir() else [path]
        for file in files:
            yield from reader.read(file, path.name, labels)
    elif fmt == "csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                if row.get("labels"):
                    row["labels"] = json.loads(row["labels"])
                elif labels is not None:
                    row["labels"] = labels
                else:
                    raise ValueError("CSV requires labels column or explicit --label/--negative")
                yield {k: v for k, v in row.items() if v is not None and v != ""}
    else:
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if labels is not None and "labels" not in row:
                        row["labels"] = labels
                    yield row


def write_dataset(path, rows):
    with path.open("x", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")


def describe(rows):
    labels = sorted({c for r in rows for c in r["labels"]})
    return {"rows": len(rows), "groups": len({r["group_id"] for r in rows}),
            "unlabeled_rows": sum(not r["labels"] for r in rows),
            "categories": {c: {"positive": sum(c in r["labels"] for r in rows),
                                "positive_groups": len({r["group_id"] for r in rows if c in r["labels"]}),
                                "negative": sum(c not in r["labels"] for r in rows)} for c in labels},
            "splits": dict(Counter(r.get("split", "unassigned") for r in rows))}


def import_dataset(args):
    from app.trainer_mail import MailImportError, MailReader
    from app.semantic_text import prepare_row

    reader = MailReader(**{key: getattr(args, key, default) for key, default in (
        ("max_depth", 5), ("max_messages", 100), ("max_file_bytes", MAX_EML_BYTES),
        ("max_extracted_bytes", 50 * 1024 * 1024), ("max_total_bytes", 256 * 1024 * 1024))})
    try:
        review = getattr(args, "review_folders", False)
        labels = [] if args.negative else args.label
        if review:
            if args.format not in ("eml", "msg", "auto") or args.label is not None or args.negative:
                raise ValueError("--review-folders requires mail format and no final label arguments")
            folders = [args.input / name for name in PRELIMINARY_LABELS]
            if not all(p.is_dir() and not p.is_symlink() for p in folders):
                raise ValueError("Expected positive, hard_negative, negative and unknown directories")
        else:
            folders = [args.input]
        summary = {}
        if args.format in ("eml", "msg", "auto"):
            if not review and labels is None:
                raise ValueError("Mail import requires explicit --label or --negative")
            files = [(folder, file) for folder in folders for file in
                     (sorted(p for p in folder.rglob("*") if p.suffix.lower() in (".eml", ".msg"))
                      if folder.is_dir() else [folder])]
            registry = getattr(args, "error_registry", None) or args.output.with_suffix(".errors.jsonl")
            counts = Counter()
            input_formats = Counter(file.suffix.lower()[1:] for _, file in files)
            preliminary = Counter(folder.name for folder, _ in files)
            def imported():
                with registry.open("x", encoding="utf-8") as errors:
                    for index, (folder, file) in enumerate(files, 1):
                        batch = reader.read(file, folder.name, None if review else labels)
                        counts[reader.status] += 1
                        if reader.issues:
                            errors.write(json.dumps({"file": str(file.resolve()), "status": reader.status,
                                                     "issues": reader.issues}, ensure_ascii=False) + "\n")
                            errors.flush()
                        yield from (prepare_row(row) for row in batch)
                        del batch
                        if index % 100 == 0 or index == len(files):
                            print(f"Import {index}/{len(files)} ok={counts['ok']} partial={counts['partial']} failed={counts['failed']}", file=sys.stderr, flush=True)
                            gc.collect()
            rows, dup = deduplicate(imported())
            summary = {"input_files": dict(input_formats), "input_total": len(files),
                       "source_status": dict(counts), "balance_ok": sum(counts.values()) == len(files),
                       "input_preliminary_labels": dict(preliminary), "error_registry": str(registry),
                       "extracted_texts": sum(reader.stats["formats"].values()),
                       "record_preliminary_labels": dict(Counter(label for row in rows for label in
                           {s["preliminary_label"] for s in row.get("sources", [])})),
                       "record_parse_status": dict(Counter(r.get("parse_status", "ok") for r in rows))}
        else:
            rows, dup = deduplicate(prepare_row(row) for row in raw_rows(args.input, args.format, labels))
        write_dataset(args.output, rows)
        print(json.dumps({**describe(rows), "duplicates_removed": len(dup),
                          "dataset_sha256": digest(args.output), **reader.stats, **summary,
                          "jsonl_bytes": args.output.stat().st_size}, ensure_ascii=False))
    except (ValueError, OSError) as exc:
        if not isinstance(exc, MailImportError) and not reader.stats["errors"]:
            reader.stats["errors"] += 1
        print(json.dumps({**reader.stats, "status": "failed", "error": str(exc)}))
        raise


def merge_dataset(args):
    rows, dup = deduplicate(r for path in args.inputs for r in raw_rows(path, "jsonl", None))
    write_dataset(args.output, rows)
    print(json.dumps({**describe(rows), "duplicates_removed": len(dup),
                      "dataset_sha256": digest(args.output)}, ensure_ascii=False))


def inspect_dataset(args, read_rows):
    rows = read_rows(args.input)
    result = {**describe(rows), "dataset_sha256": digest(args.input)}
    if args.output:
        emit(args.output, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def grouped_split(rows, category, seed):
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold

    rows = sorted(rows, key=lambda row: row["id"])
    if any(r.get("annotation_status", "reviewed") != "reviewed" or r.get("parse_status", "ok") != "ok" for r in rows):
        raise ValueError("Review pending annotations before splitting")
    if any("split" in row for row in rows):
        raise ValueError("Input already has split assignments; do not silently repartition")
    labels = np.array([int(category in row["labels"]) for row in rows])
    groups = np.array([row["group_id"] for row in rows])
    if any(len(set(groups[labels == value])) < 5 for value in (0, 1)):
        raise ValueError("Need at least five independent groups represented in each class for 5-fold split")
    folds = list(StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=seed).split(
        np.zeros(len(rows)), labels, groups))
    assigned = {}
    for fold, (_, indices) in enumerate(folds):
        name = "validation" if fold == 0 else "test" if fold == 1 else "train"
        for index in indices:
            assigned[int(index)] = name
    result = [{**row, "split": assigned[i]} for i, row in enumerate(rows)]
    for name in ("train", "validation", "test"):
        if {int(category in r["labels"]) for r in result if r["split"] == name} != {0, 1}:
            raise ValueError(f"{name} lacks class coverage; review independent groups manually")
    return result


def split_dataset(args, read_rows):
    rows = grouped_split(read_rows(args.input), args.category, args.seed)
    write_dataset(args.output, rows)
    print(json.dumps({**describe(rows), "dataset_sha256": digest(args.output),
                      "source_sha256": digest(args.input), "seed": args.seed}, ensure_ascii=False))


def audit_dataset(args, read_rows):
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer

    if not 0 < args.threshold <= 1:
        raise ValueError("Threshold must be in (0, 1]")
    rows = read_rows(args.input)
    if len(rows) > 10000:
        raise ValueError("Audit limit is 10000 rows; do not silently sample")
    matrix = TfidfVectorizer(analyzer="char", ngram_range=(3, 5), max_features=100000,
                             dtype=np.float32).fit_transform([r["text"] for r in rows])
    groups = Groups()
    pairs = []
    pair_count = 0
    cross_split = 0
    for start in range(0, len(rows), 64):
        block = (matrix[start:start + 64] @ matrix.T).tocoo()
        for i, j, score in zip(block.row, block.col, block.data):
            i, j = int(i) + start, int(j)
            if i >= j or score < args.threshold:
                continue
            a, b = rows[i], rows[j]
            groups.union(a["group_id"], b["group_id"])
            pair_count += 1
            crossed = bool(a.get("split") and b.get("split") and a["split"] != b["split"])
            cross_split += crossed
            if len(pairs) < 10000:
                pairs.append({"id_a": a["id"], "id_b": b["id"], "similarity": float(score),
                              "same_labels": a["labels"] == b["labels"], "cross_split": crossed})
    result = {"dataset_sha256": digest(args.input), "threshold": args.threshold, "pair_count": pair_count,
              "cross_split_pairs": cross_split, "pairs": pairs, "pairs_truncated": pair_count > len(pairs),
              "note": "Lexical near-duplicate candidates only; manual semantic review is still required."}
    if args.grouped_output:
        if any("split" in r for r in rows):
            raise ValueError("Cannot regroup a locked split")
        write_dataset(args.grouped_output, [{**r, "group_id": groups.find(r["group_id"])} for r in rows])
    emit(args.output, result)
    print(json.dumps({k: v for k, v in result.items() if k != "pairs"}, ensure_ascii=False))


def export_dataset(args, read_rows):
    rows = read_rows(args.input)
    if getattr(args, "anonymize", False):
        if args.format != "jsonl" or not args.redactions:
            raise ValueError("Anonymized export requires JSONL and --redactions JSON string list")
        replacements = json.loads(args.redactions.read_text(encoding="utf-8"))
        if not isinstance(replacements, list) or not all(isinstance(s, str) and s.strip() for s in replacements):
            raise ValueError("Redactions must be a JSON list of nonempty sensitive strings")

        def redact(text):
            for value in sorted(replacements, key=len, reverse=True):
                text = re.sub(re.escape(value), "[REDACTED]", text, flags=re.IGNORECASE)
            text = re.sub(r"https?://[^\s<>]+", "[URL]", text, flags=re.IGNORECASE)
            text = re.sub(r"[\w.+-]+@[\w.-]+\.[\w-]+", "[EMAIL]", text)
            return re.sub(r"(?<!\w)\+?\d[\d ()-]{7,}\d(?!\w)", "[NUMBER]", text)

        rows = [{"id": r["id"], "subject": redact(r.get("subject", "")),
                 "body": redact(r.get("body", r["text"])),
                 "preliminary_labels": sorted({s["preliminary_label"] for s in r.get("sources", [])}),
                 "annotation_status": r.get("annotation_status", "pending"),
                 "parse_status": r.get("parse_status", "ok"),
                 "message_structure": [{key: s[key] for key in
                     ("format", "depth", "parent_id", "root_id", "location", "text_origin") if key in s}
                     for s in r.get("sources", [])]} for r in rows]
        write_dataset(args.output, rows)
        print(json.dumps({"rows": len(rows), "manual_privacy_review_required": True}))
        return
    if args.format == "jsonl":
        write_dataset(args.output, rows)
    else:
        with args.output.open("x", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "group_id", "labels", "text", "split"])
            writer.writeheader()
            for row in rows:
                writer.writerow({**{k: row[k] for k in writer.fieldnames if k in row},
                                 "labels": json.dumps(row["labels"], ensure_ascii=False)})
    print(json.dumps({"rows": len(rows), "sha256": digest(args.output)}))


def apply_labels(args, read_rows):
    """Apply explicitly reviewed annotations, never infer labels from folders."""
    rows = read_rows(args.input)
    updates = {}
    for line in args.annotations.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if (not isinstance(item, dict) or set(item) != {"id", "labels"}
                or not isinstance(item["id"], str) or item["id"] in updates):
            raise ValueError("Expected unique annotation objects with id and labels only")
        normalize({"id": item["id"], "text": "validation", "labels": item["labels"]})
        updates[item["id"]] = item["labels"]
    if not updates or updates.keys() - {r["id"] for r in rows}:
        raise ValueError("Empty annotations or unknown IDs")
    for row in rows:
        if row["id"] in updates:
            row.update(labels=sorted(updates[row["id"]]), annotation_status="reviewed")
    write_dataset(args.output, rows)
    print(json.dumps({"rows": len(rows), "updated": len(updates),
                      "pending": sum(r.get("annotation_status", "parse_status") == "pending" for r in rows)}))


def register_dataset_commands(sub, read_rows):
    parser = sub.add_parser("dataset", help="Local dataset preparation")
    commands = parser.add_subparsers(dest="dataset_command", required=True)
    p = commands.add_parser("import")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--format", choices=("auto", "eml", "msg", "csv", "jsonl"), default="auto")
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--review-folders", action="store_true", help="Import four preliminary EML/MSG folders without final labels")
    p.add_argument("--error-registry", type=Path, help="Local issue JSONL; default beside output")
    p.add_argument("--max-depth", type=int, default=5)
    p.add_argument("--max-messages", type=int, default=100, help="Messages per source, including root")
    p.add_argument("--max-file-bytes", type=int, default=MAX_EML_BYTES)
    p.add_argument("--max-extracted-bytes", type=int, default=50 * 1024 * 1024)
    p.add_argument("--max-total-bytes", type=int, default=256 * 1024 * 1024)
    label = p.add_mutually_exclusive_group()
    label.add_argument("--label", action="append")
    label.add_argument("--negative", action="store_true")
    p.set_defaults(func=import_dataset)
    p = commands.add_parser("merge", help="Merge and remove exact duplicates; reject conflicting labels")
    p.add_argument("--inputs", type=Path, nargs="+", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=merge_dataset)
    p = commands.add_parser("apply-labels", help="Apply explicitly reviewed JSONL labels by ID")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--annotations", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=lambda args: apply_labels(args, read_rows))
    for name, func in (("inspect", inspect_dataset), ("split", split_dataset),
                       ("audit", audit_dataset), ("export", export_dataset)):
        p = commands.add_parser(name)
        p.add_argument("--input", type=Path, required=True)
        p.add_argument("--output", type=Path, required=name != "inspect")
        if name == "split":
            p.add_argument("--category", required=True)
            p.add_argument("--seed", type=int, default=42)
        elif name == "audit":
            p.add_argument("--threshold", type=float, default=.9)
            p.add_argument("--grouped-output", type=Path, help="Explicitly merge lexical candidate groups before split")
        elif name == "export":
            p.add_argument("--format", choices=("csv", "jsonl"), required=True)
            p.add_argument("--anonymize", action="store_true")
            p.add_argument("--redactions", type=Path, help="Local JSON list of names, organizations and other sensitive strings")
        p.set_defaults(func=lambda args, f=func: f(args, read_rows))
