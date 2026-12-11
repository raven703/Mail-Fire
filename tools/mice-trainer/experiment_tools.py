"""Reproducible, sequential CLI experiments with a locked, untouched holdout.

Local trusted inputs and outputs only. No external calls, no deployment.
"""
import json
import math
import shutil
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from statistics import mean
from types import SimpleNamespace

import numpy as np

from app.ml_training_options import binary_metrics, read_profile
from dataset_tools import digest, emit, write_dataset


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_predictions(folder, split, rows, targets, scores, threshold):
    """Store identifiers and scores, not message content."""
    if not len(rows) == len(targets) == len(scores):
        raise ValueError("Prediction count mismatch")
    with (folder / f"{split}-predictions.jsonl").open("x", encoding="utf-8") as all_rows, \
            (folder / f"{split}-false-positives.jsonl").open("x", encoding="utf-8") as fp, \
            (folder / f"{split}-false-negatives.jsonl").open("x", encoding="utf-8") as fn:
        for row, label, score in zip(rows, targets, scores):
            hit = float(score) >= threshold
            record = {"id": row["id"], "group_id": row["group_id"], "label": int(label),
                      "score": float(score), "matched": bool(hit), "threshold": float(threshold)}
            line = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
            all_rows.write(line)
            if hit and not label:
                fp.write(line)
            if label and not hit:
                fn.write(line)


def validate_locked(rows, category):
    assignment = {}
    for row in rows:
        if (row.get("annotation_status", "reviewed") != "reviewed" or row.get("parse_status", "ok") != "ok"):
            raise ValueError("Experiments require reviewed annotations")
        split = row.get("split")
        if split not in ("train", "validation", "test"):
            raise ValueError("Experiments require a locked train/validation/test dataset")
        prior = assignment.setdefault(row["group_id"], split)
        if prior != split:
            raise ValueError("Group crosses locked partitions")
    for split in ("train", "validation", "test"):
        if {int(category in r["labels"]) for r in rows if r["split"] == split} != {0, 1}:
            raise ValueError(f"{split} lacks class coverage")


def development_folds(rows, category, seed, folds):
    validate_locked(rows, category)
    if folds == 1:
        return [rows]
    from sklearn.model_selection import StratifiedGroupKFold

    dev = sorted((r for r in rows if r["split"] != "test"), key=lambda r: r["id"])
    holdout = [r for r in rows if r["split"] == "test"]
    labels = np.array([int(category in r["labels"]) for r in dev])
    groups = np.array([r["group_id"] for r in dev])
    if any(len(set(groups[labels == value])) < folds for value in (0, 1)):
        raise ValueError("Insufficient independent development groups for requested folds")
    result = []
    for _, indices in StratifiedGroupKFold(n_splits=folds, shuffle=True, random_state=seed).split(
            np.zeros(len(dev)), labels, groups):
        val = set(indices.tolist())
        fold = [{**r, "split": "validation" if i in val else "train"} for i, r in enumerate(dev)] + holdout
        validate_locked(fold, category)
        result.append(fold)
    return result


def options(suite, profile, dataset, output):
    return SimpleNamespace(engine="rubert", category=suite["category"], categories=None,
                           dataset=dataset, output=output, base=Path(suite["base"]),
                           device=suite["device"], seed=suite["seed"], batch_size=None,
                           epochs=None, max_steps=None, min_f1=suite["min_f1"],
                           profile=profile, development_only=True)


def train_logged(training, args, log):
    with log.open("x", encoding="utf-8") as stream, redirect_stdout(stream), redirect_stderr(stream):
        training(args)


def run_experiments(args, read_rows, training):
    if not all(math.isfinite(x) and 0 <= x <= 1 for x in (args.min_f1, args.min_recall)):
        raise ValueError("Quality gates must be between zero and one")
    if args.seed < 0:
        raise ValueError("Seed must be nonnegative")
    rows = read_rows(args.dataset)
    folds = development_folds(rows, args.category, args.seed, args.folds)
    profiles = [read_profile(path) for path in args.profiles]
    if len({json.dumps(p, sort_keys=True) for p in profiles}) != len(profiles):
        raise ValueError("Duplicate resolved profiles")
    if len({p["target_recall"] for p in profiles}) != 1:
        raise ValueError("Comparison requires identical validation target recall")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    dataset = root / "dataset.jsonl"
    # Exact immutable snapshot; derived fold datasets remain local.
    shutil.copyfile(args.dataset, dataset)
    suite = {"format": 1, "category": args.category, "seed": args.seed, "folds": args.folds,
             "device": args.device, "base": str(args.base.resolve()),
             "dataset_sha256": digest(dataset), "min_f1": args.min_f1, "min_recall": args.min_recall,
             "profiles": [], "fold_datasets": []}
    for i, profile in enumerate(profiles, 1):
        p = root / f"profile-{i}.json"
        emit(p, profile)
        suite["profiles"].append({"index": i, "source": args.profiles[i - 1].name,
                                  "file": p.name, "sha256": digest(p)})
    for i, fold in enumerate(folds, 1):
        path = root / f"fold-{i}.jsonl"
        write_dataset(path, fold)
        suite["fold_datasets"].append({"file": path.name, "sha256": digest(path)})
    emit(root / "suite.json", suite)
    try:
        for profile in suite["profiles"]:
            for index, fold in enumerate(suite["fold_datasets"], 1):
                name = f"p{profile['index']}-f{index}"
                print(f"Training {name}", flush=True)
                train_logged(training, options(suite, root / profile["file"], root / fold["file"], root / name),
                             root / f"{name}.log")
        emit(root / "status.json", {"status": "completed"})
    except BaseException as exc:
        emit(root / "status.json", {"status": "failed", "error_type": type(exc).__name__})
        raise
    print(json.dumps(compare_suite(root), ensure_ascii=False, indent=2))


def load_suite(root):
    suite = read_json(root / "suite.json")
    if suite.get("format") != 1 or read_json(root / "status.json").get("status") != "completed":
        raise ValueError("Only completed suites can be compared or finalized")
    if digest(root / "dataset.jsonl") != suite["dataset_sha256"]:
        raise ValueError("Locked dataset changed")
    for entry in suite["profiles"] + suite["fold_datasets"]:
        if digest(root / entry["file"]) != entry["sha256"]:
            raise ValueError("Profile or fold dataset changed")
    return suite


def checked_run(root, suite, profile, index):
    folder = root / f"p{profile['index']}-f{index}"
    meta = read_json(folder / "training.json")
    if (meta["engine"] != "rubert" or meta["category_id"] != suite["category"]
            or meta["dataset_sha256"] != suite["fold_datasets"][index - 1]["sha256"]
            or meta["metrics"].get("training_profile") != read_json(root / profile["file"])
            or meta["metrics"].get("development_only") is not True
            or "test" in meta["metrics"] or meta["eligible"]):
        raise ValueError("Run is not an intact development-only experiment")
    if digest(folder / "model.zip") != meta["artifact_sha256"]:
        raise ValueError("Run artifact changed")
    if digest(folder / "split.json") != meta["split_sha256"]:
        raise ValueError("Run split changed")
    return folder, meta


def compare_suite(root):
    suite = load_suite(root)
    results = []
    for profile in suite["profiles"]:
        folds = [checked_run(root, suite, profile, i)[1]["metrics"]["validation"][suite["category"]]
                 for i in range(1, suite["folds"] + 1)]
        results.append({"index": profile["index"], "profile": profile["source"], "folds": folds,
                        "mean_average_precision": mean(m["average_precision"] for m in folds),
                        "mean_precision": mean(m["precision"] for m in folds),
                        "mean_recall": mean(m["recall"] for m in folds),
                        **{key: sum(m[key] for m in folds) for key in ("tp", "fp", "fn", "tn")}})
    return {"dataset_sha256": suite["dataset_sha256"], "category": suite["category"],
            "folds": suite["folds"], "selection_data": "development validation only",
            "profiles": results}


def compare_command(args):
    result = compare_suite(args.suite)
    if args.output:
        emit(args.output, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


def finalize(args, read_rows, training):
    """Select one profile before touching test. No repeated finalization within a suite."""
    from app.ml_engines import _load_binary, _scores
    from app.trainer_package import write_package

    root = args.suite.resolve()
    suite = load_suite(root)
    comparison = compare_suite(root)
    selected = next((p for p in suite["profiles"] if p["index"] == args.profile_index), None)
    if selected is None:
        raise ValueError("Unknown profile index")
    rows = read_rows(root / "dataset.jsonl")
    validate_locked(rows, suite["category"])
    final = root / "final"
    final.mkdir(exist_ok=False)
    emit(final / "selection.json", {"profile": selected, "comparison": comparison,
                                   "dataset_sha256": suite["dataset_sha256"],
                                   "min_f1": suite["min_f1"], "min_recall": suite["min_recall"]})
    if suite["folds"] == 1:
        folder, meta = checked_run(root, suite, selected, 1)
    else:
        folder = final / "model"
        train_logged(training, options(suite, root / selected["file"], root / "dataset.jsonl", folder),
                     final / "training.log")
        meta = read_json(folder / "training.json")
    artifact = (folder / "model.zip").read_bytes()
    if digest(folder / "model.zip") != meta["artifact_sha256"]:
        raise ValueError("Final artifact changed")
    if (meta["metrics"].get("development_only") is not True or "test" in meta["metrics"]
            or meta["engine"] != "rubert" or meta["category_id"] != suite["category"]):
        raise ValueError("Invalid selected development model")
    category = suite["category"]
    threshold = meta["metrics"]["threshold"]
    emit(final / "locked-model.json", {"artifact_sha256": meta["artifact_sha256"], "threshold": threshold})
    held = [row for row in rows if row["split"] == "test"]
    labels = np.array([int(category in row["labels"]) for row in held])
    native, model, tokenizer = _load_binary(artifact)
    if native["engine"] != "rubert" or native["category"] != category:
        raise ValueError("Native artifact metadata mismatch")
    scores = _scores("rubert", model, [row["text"] for row in held], tokenizer)
    result = binary_metrics(labels, scores, threshold)
    write_predictions(final, "test", held, labels, scores, threshold)
    metrics = dict(meta["metrics"], test={category: result})
    metrics.pop("development_only", None)
    val = metrics["validation"][category]
    eligible = (min(val["f1"], result["f1"]) >= suite["min_f1"]
                and min(val["recall"], result["recall"]) >= suite["min_recall"])
    meta.update(metrics=metrics, eligible=bool(eligible), categories=[category], thresholds=[threshold])
    report = {"status": "completed", "eligible": bool(eligible), "selected_profile": selected,
              "dataset_sha256": suite["dataset_sha256"], "artifact_sha256": meta["artifact_sha256"],
              "threshold": threshold, "validation": val, "test": result}
    emit(final / "report.json", report)
    if eligible:
        write_package(final / "models.zip", [(meta, artifact)], report)
    print(json.dumps(report, ensure_ascii=False, indent=2))


def list_runs(args):
    results = []
    for directory in sorted(args.root.iterdir()):
        if directory.is_dir() and (directory / "suite.json").is_file():
            suite = read_json(directory / "suite.json")
            status = directory / "status.json"
            results.append({"path": str(directory), "category": suite["category"],
                            "status": read_json(status)["status"] if status.is_file() else "incomplete",
                            "finalized_or_locked": (directory / "final").exists()})
    print(json.dumps(results, ensure_ascii=False, indent=2))


def register_experiment_commands(sub, read_rows, training, base):
    p = sub.add_parser("experiment", help="Local RuBERT experiment suites")
    commands = p.add_subparsers(dest="experiment_command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--dataset", type=Path, required=True)
    run.add_argument("--category", required=True)
    run.add_argument("--profiles", type=Path, nargs="+", required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--base", type=Path, default=base)
    run.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    run.add_argument("--seed", type=int, default=42)
    run.add_argument("--folds", type=int, choices=(1, 3, 5), default=1)
    run.add_argument("--min-f1", type=float, default=.7)
    run.add_argument("--min-recall", type=float, default=.95)
    run.set_defaults(func=lambda args: run_experiments(args, read_rows, training))
    compare = commands.add_parser("compare")
    compare.add_argument("--suite", type=Path, required=True)
    compare.add_argument("--output", type=Path)
    compare.set_defaults(func=compare_command)
    end = commands.add_parser("finalize")
    end.add_argument("--suite", type=Path, required=True)
    end.add_argument("--profile-index", type=int, required=True)
    end.set_defaults(func=lambda args: finalize(args, read_rows, training))
    runs = commands.add_parser("runs")
    runs.add_argument("--root", type=Path, required=True)
    runs.set_defaults(func=list_runs)
