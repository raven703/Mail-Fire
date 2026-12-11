"""Local-only dataset preparation. No generated training content or network access."""
import csv
import hashlib
import json
from collections import Counter
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path

from app.ml import group_hash

MAX_EML_BYTES = 20 * 1024 * 1024


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def emit(path, value):
    with path.open("x", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        if tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def eml_row(path, root, labels):
    if path.stat().st_size > MAX_EML_BYTES:
        raise ValueError(f"EML exceeds size limit: {path.name}")
    msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
    part = msg.get_body(preferencelist=("plain", "html"))
    body = part.get_content() if part is not None else ""
    if not isinstance(body, str):
        raise ValueError(f"Invalid text body: {path.name}")
    if part is not None and part.get_content_type() == "text/html":
        parser = PlainHTML()
        parser.feed(body)
        body = "".join(parser.parts)
    text = (str(msg.get("Subject", "")) + "\n" + body).strip()
    if not text:
        raise ValueError(f"Empty message text: {path.name}")
    key = group_hash(text)
    references = str(msg.get("References", "")).split()
    thread = references[0] if references else str(msg.get("In-Reply-To", "") or msg.get("Message-ID", "")).strip()
    group = hashlib.sha256(thread.encode()).hexdigest() if thread else key
    return {"id": key, "group_id": group, "labels": sorted(set(labels)), "text": text}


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
    result = {"id": ident, "group_id": group, "labels": sorted(labels), "text": text.strip()}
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
        if key in seen:
            first = seen[key]
            if first["labels"] != row["labels"] or first.get("split") != row.get("split"):
                raise ValueError("Duplicate content has conflicting labels or split; resolve manually")
            groups.union(first["group_id"], row["group_id"])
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
    if fmt == "eml":
        files = sorted(path.rglob("*.eml")) if path.is_dir() else [path]
        for file in files:
            if file.is_symlink() or not file.is_file():
                raise ValueError("EML input must be a regular file")
            yield eml_row(file, path, labels)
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
    labels = [] if args.negative else args.label
    if args.format == "eml" and labels is None:
        raise ValueError("EML import requires explicit --label or --negative")
    rows, dup = deduplicate(raw_rows(args.input, args.format, labels))
    write_dataset(args.output, rows)
    print(json.dumps({**describe(rows), "duplicates_removed": len(dup),
                      "dataset_sha256": digest(args.output)}, ensure_ascii=False))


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
    if args.format == "jsonl":
        write_dataset(args.output, rows)
    else:
        with args.output.open("x", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["id", "group_id", "labels", "text", "split"])
            writer.writeheader()
            for row in rows:
                writer.writerow({**row, "labels": json.dumps(row["labels"], ensure_ascii=False)})
    print(json.dumps({"rows": len(rows), "sha256": digest(args.output)}))


def register_dataset_commands(sub, read_rows):
    parser = sub.add_parser("dataset", help="Local dataset preparation")
    commands = parser.add_subparsers(dest="dataset_command", required=True)
    p = commands.add_parser("import")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--format", choices=("eml", "csv", "jsonl"), required=True)
    p.add_argument("--output", type=Path, required=True)
    label = p.add_mutually_exclusive_group()
    label.add_argument("--label", action="append")
    label.add_argument("--negative", action="store_true")
    p.set_defaults(func=import_dataset)
    p = commands.add_parser("merge", help="Merge and remove exact duplicates; reject conflicting labels")
    p.add_argument("--inputs", type=Path, nargs="+", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=merge_dataset)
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
        p.set_defaults(func=lambda args, f=func: f(args, read_rows))
