"""Development-only shared-encoder RuBERT sequence/BIO CLI; test stays closed."""
import argparse
import hashlib
import io
import json
import tempfile
import time
import zipfile
from pathlib import Path

from app.ml_message_windows import processing_options
from app.ml_multitask import BIO, annotation_metrics, read_rows
from app.ml_training_options import read_profile

ENGINE = "rubert-multitask"
CATEGORY = "pack-ru2-explosive-threat"


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def export_package(model_dir, output):
    """Wrap an existing final artifact without training, loading weights or tuning."""
    from app.trainer_package import digest as artifact_digest, safe_entries, validate_model, write_package

    training = json.loads((model_dir / "training.json").read_text(encoding="utf-8"))
    if training.get("engine") != ENGINE or training.get("artifact") != "model.zip":
        raise ValueError("Not a multi-task artifact")
    raw = (model_dir / "model.zip").read_bytes()
    if artifact_digest(raw) != training.get("artifact_sha256"):
        raise ValueError("Artifact SHA-256 mismatch")
    metrics = dict(training["metrics"])
    category = training["category_id"]
    if "labels" in metrics and metrics["labels"] != [category]:
        raise ValueError("Binary model category mismatch")
    metrics["labels"] = [category]
    meta = {**training, "metrics": metrics, "categories": [category],
            "thresholds": [metrics["threshold"]]}
    validate_model(meta)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        safe_entries(archive)
        if set(archive.namelist()) != {"manifest.json", "model/config.json", "model/model.safetensors",
                                       "model/tokenizer.json", "model/tokenizer_config.json"}:
            raise ValueError("Multi-task accepts only local safetensors and tokenizer JSON")
        native = json.loads(archive.read("manifest.json"))
        config = json.loads(archive.read("model/config.json"))
    if (native.get("format") != 1 or native.get("engine") != ENGINE or native.get("category") != category
            or config.get("mice_multitask", {}).get("category") != category):
        raise ValueError("Multi-task artifact category/engine mismatch")
    if config["mice_multitask"].get("threshold") != metrics["threshold"]:
        raise ValueError("Multi-task artifact threshold differs from training metadata")
    # Keep the original training record verbatim as JSON data, including all
    # exploratory metrics and the historical runtime compatibility statement.
    report = {"status": "completed", "operation": "package-existing-multitask",
              "development_only": True, "eligible": False, "training": training}
    return write_package(output, [(meta, raw)], report)


def export(args):
    manifest = export_package(args.model, args.output)
    print(json.dumps({"package": str(args.output.resolve()), "manifest": manifest},
                     ensure_ascii=False, indent=2))


def subset_for_smoke(rows):
    """Small real plumbing check, not a quality experiment; never selects test."""
    selected = {}
    train = [r for r in rows if r["split"] == "train"]
    # Include statuses available in input, both classes and one long message.
    for status in ("complete", "partial", "unannotated"):
        candidate = next((r for r in train if r.get("span_annotation_status", "unannotated") == status), None)
        if candidate:
            selected[candidate["id"]] = candidate
    selected[max(train, key=lambda r: len(r["text"]))["id"]] = max(train, key=lambda r: len(r["text"]))
    for split in ("train", "validation"):
        for label in (False, True):
            candidates = [r for r in rows if r["split"] == split and bool(r["labels"]) == label]
            for row in candidates[:2]:
                selected[row["id"]] = row
    return list(selected.values())


def validate(args):
    rows = read_rows(args.dataset, args.category)
    summary = {"dataset_sha256": digest(args.dataset), "rows": len(rows), "splits": {}}
    for split in ("train", "validation", "test"):
        subset = [r for r in rows if r["split"] == split]
        counts = {s: sum(r.get("span_annotation_status", "unannotated") == s for r in subset)
                  for s in ("complete", "partial", "unannotated")}
        summary["splits"][split] = {"rows": len(subset), "span_status": counts}
        if split != "test" and {bool(r["labels"]) for r in subset} != {False, True}:
            raise ValueError(f"{split} requires both sequence classes")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return rows, summary


def training(args):
    rows, summary = validate(args)
    options = read_profile(args.profile, multitask=True)
    if args.max_steps != -1 and args.max_steps < 1:
        raise ValueError("max_steps must be -1 or positive")
    if args.command == "smoke":
        rows = subset_for_smoke(rows)
        options.update(batch_size=1, auto_batch_size=False)
        steps = 2
    else:
        steps = args.max_steps
    if args.output.exists():
        raise FileExistsError(args.output)
    if not args.base.is_dir():
        raise ValueError("Base must be a pre-staged local RuBERT-tiny2 directory")
    from app.ml_engines import _bundle, _offline, _training_device

    _offline()
    import torch
    from experiment_tools import write_predictions
    from transformers import AutoTokenizer, set_seed

    from app.ml_multitask_model import MultiTaskRuBERT, fit_multitask, predict_rows
    from app.ml_training_options import binary_metrics, select_threshold
    from app.trainer_package import versions

    if args.device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but unavailable; no CPU fallback")
    set_seed(args.seed)
    tokenizer = AutoTokenizer.from_pretrained(str(args.base), local_files_only=True, use_fast=True)
    model = MultiTaskRuBERT.from_pretrained(str(args.base), local_files_only=True)
    model.config.mice_text_processing = processing_options(options)
    from app.semantic_text import dataset_version
    preparation_version = dataset_version(rows)
    model.config.mice_text_preparation_version = preparation_version
    model.config.mice_multitask = {"version": 1, "bio_labels": list(BIO), "sequence_labels": ["SAFE", "THREAT"],
        "sequence_loss_weight": options["sequence_loss_weight"], "token_loss_weight": options["token_loss_weight"],
        "offsets": "python_unicode_start_inclusive_end_exclusive", "token_overlap_aggregation": "mean_logits",
        "token_loss_overlap": "first_occurrence_only", "category": args.category}
    model.to(args.device)
    if args.device == "cuda":
        torch.cuda.reset_peak_memory_stats()
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="mice-multitask-") as temporary, _training_device(args.device):
        tmp = Path(temporary)
        model, info = fit_multitask(model, tokenizer, rows, args.category, tmp, options,
                                    device=args.device, seed=args.seed, max_steps=steps)
        validation = [r for r in rows if r["split"] == "validation"]
        scores, predictions, encodings, fragments = predict_rows(model, tokenizer, validation)
        labels = [int(args.category in r["labels"]) for r in validation]
        threshold = select_threshold(labels, scores, options)
        model.config.mice_multitask["threshold"] = threshold
        saved = tmp / "model"
        model.save_pretrained(str(saved), safe_serialization=True)
        tokenizer.save_pretrained(str(saved))
        artifact = _bundle(saved, ENGINE, args.category)
        if args.command == "smoke":
            import numpy as np

            from app.ml_engines import _extract_parent

            path = _extract_parent(artifact, ENGINE, args.category, tmp / "reload")
            restored = MultiTaskRuBERT.from_pretrained(path, local_files_only=True).to(args.device)
            restored_tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, use_fast=True)
            again, again_predictions, _, again_fragments = predict_rows(restored, restored_tokenizer, validation)
            np.testing.assert_allclose(again, scores, rtol=1e-6, atol=1e-7)
            if again_predictions != predictions or again_fragments != fragments:
                raise RuntimeError("Exported multi-task predictions differ after reload")
            info["smoke_artifact_parity"] = True
            del restored, restored_tokenizer
    args.output.mkdir(parents=True, exist_ok=False)
    (args.output / "model.zip").write_bytes(artifact)
    dump(args.output / "profile.json", options)
    dump(args.output / "split.json", [{"id": r["id"], "group_id": r["group_id"], "split": r["split"],
        "text_sha256": hashlib.sha256(r["text"].encode()).hexdigest()} for r in rows])
    write_predictions(args.output, "validation", validation, labels, scores, threshold)
    with (args.output / "validation-spans.jsonl").open("x", encoding="utf-8") as stream:
        for row, score, spans in zip(validation, scores, fragments):
            stream.write(json.dumps({"id": row["id"], "score": float(score), "matched": bool(score >= threshold),
                "threshold": threshold, "threat_spans": spans,
                "span_annotation_status": row.get("span_annotation_status", "unannotated")}, ensure_ascii=False) + "\n")
    metrics = {**info, "development_only": True, "test_evaluated": False,
        "smoke_only": args.command == "smoke", "threshold": threshold,
        "validation": {args.category: binary_metrics(labels, scores, threshold)},
        "token_validation": annotation_metrics(validation, encodings, predictions),
        "training_seconds": time.monotonic() - start, "device": args.device,
        "peak_vram_allocated_bytes": torch.cuda.max_memory_allocated() if args.device == "cuda" else None}
    meta = {"format": 1, "engine": ENGINE, "category_id": args.category, "artifact": "model.zip",
        "artifact_sha256": hashlib.sha256(artifact).hexdigest(), "dataset_sha256": summary["dataset_sha256"],
        "eligible": False, "runtime_compatibility": "Trainer multitask only; not production MICE runtime",
        "seed": args.seed, "max_steps": steps, "metrics": metrics, "versions": versions()}
    meta['text_preparation_version'] = preparation_version
    metrics['text_preparation_version'] = preparation_version
    dump(args.output / "training.json", meta)
    package = args.output / "models.zip"
    export_package(args.output, package)
    print(json.dumps({"output": str(args.output), "package": str(package.resolve()), "metrics": metrics},
                     ensure_ascii=False, indent=2))


def predict(args):
    from app.ml_engines import _extract_parent, _offline

    meta = json.loads((args.model / "training.json").read_text())
    if meta.get("engine") != ENGINE or meta.get("artifact") != "model.zip":
        raise ValueError("Not a multi-task artifact")
    raw = (args.model / "model.zip").read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta["artifact_sha256"]:
        raise ValueError("Artifact SHA-256 mismatch")
    _offline()
    import torch
    from transformers import AutoTokenizer

    from app.ml_multitask_model import MultiTaskRuBERT, predict_rows

    if args.device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but unavailable")
    with tempfile.TemporaryDirectory(prefix="mice-multitask-predict-") as tmp:
        path = _extract_parent(raw, ENGINE, meta["category_id"], Path(tmp))
        model = MultiTaskRuBERT.from_pretrained(path, local_files_only=True).to(args.device)
        tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, use_fast=True)
        config = model.config.mice_multitask
        if config["version"] != 1 or config["bio_labels"] != list(BIO):
            raise ValueError("Unsupported multi-task metadata")
        from app.semantic_text import prepare
        scores, _, _, fragments = predict_rows(model, tokenizer, [{"text": prepare(args.text)}])
        threshold = config["threshold"]
    result = {"category": meta["category_id"], "score": float(scores[0]), "threshold": threshold,
              "matched": bool(scores[0] >= threshold), "threat_spans": fragments[0]}
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main(argv=None):
    home = Path.home() / "mice-trainer-data"
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("validate", "train", "smoke"):
        p = commands.add_parser(command)
        p.add_argument("--dataset", type=Path, required=True)
        p.add_argument("--category", default=CATEGORY)
        p.set_defaults(func=validate if command == "validate" else training)
        if command != "validate":
            p.add_argument("--output", type=Path, required=True)
            p.add_argument("--base", type=Path, default=home / "base_models/rubert-tiny2")
            p.add_argument("--device", choices=("cuda", "cpu"), default="cuda")
            p.add_argument("--profile", type=Path, default=Path(__file__).with_name("profiles") / "multitask.yaml")
            p.add_argument("--seed", type=int, default=42)
            p.add_argument("--max-steps", type=int, default=-1)
    p = commands.add_parser("export", help="Package an existing model without training or changing weights")
    p.add_argument("--model", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.set_defaults(func=export)
    p = commands.add_parser("predict")
    p.add_argument("--model", type=Path, required=True)
    p.add_argument("--text", required=True)
    p.add_argument("--device", choices=("cuda", "cpu"), default="cpu")
    p.add_argument("--output", type=Path)
    p.set_defaults(func=predict)
    args = parser.parse_args(argv)
    return args.func(args)