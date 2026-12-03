"""Read-only provenance, export and native-runtime checks; never opens a DB."""

import argparse
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import torch
from experiment import CATEGORIES, counts, load_data, predict, read, save, sha
from transformers import AutoModelForSequenceClassification, AutoTokenizer


def main(args):
    root = Path(args.private_output)
    comparison = json.loads((root / "metrics.json").read_text())
    rows, _ = load_data(args)
    validation = [r for r in rows if r["split"] == "validation"]
    shared = json.loads(Path(args.b6000_split).read_text())
    provenance = {}
    originals = {r["id"]: r for r in read(args.b6000)}
    sys.path.insert(0, args.runtime)
    from app.ml import group_hash

    for folder in args.specialists[:2]:
        folder = Path(folder)
        meta = json.loads((folder / "training.json").read_text())
        native = json.loads((folder / "split.json").read_text())
        assert [{k: r[k] for k in ("id", "group_id", "split")} for r in native] == shared
        for r in native:
            original = originals[r["id"]]
            text = (original["subject"].strip() + "\n" + original["body"].strip()).strip()
            assert group_hash(text) == r["text_sha256"] and original["labels"] == r["labels"]
        provenance[folder.name] = dict(
            original_splits_match=True,
            all_text_hashes_and_labels_match=True,
            raw_dataset_sha256=sha(args.b6000),
            trainer_prepared_dataset_sha256=meta["dataset_sha256"],
            note="Trainer hashes normalized temporary .job-input.jsonl, not the raw source JSONL",
        )
    for s in ("train", "validation", "test"):
        p = Path(args.threat) / f"adapted-{s}.jsonl"
        provenance["THREAT-" + s] = dict(sha256=sha(p), rows=len(read(p)))
        originals_threat = read(Path(args.threat_original) / f"{s}.jsonl")
        adapted = read(p)
        assert len(originals_threat) == len(adapted)
        for original, row in zip(originals_threat, adapted):
            text = (
                original["subject"].replace("[REDACTED]", "").strip()
                + "\n"
                + original["body"].replace("[REDACTED]", "").strip()
            ).strip()
            assert row["text"] == text and row["id"] == original["id"]
            assert row["group_id"] == original["group_id"] and row["split"] == original["split"]
            assert row["labels"] == [original["label"]]
        provenance["THREAT-" + s]["original_text_labels_groups_splits_match"] = True
    validation_metrics = {}
    for variant, columns in [("A", [0, 1, 2]), ("B", [0, 1, 2]), ("C", [0, 1])]:
        validation_metrics[variant] = {}
        for j in columns:
            folder = root / f"A-{j}" / "model" if variant == "A" else root / variant
            tok = AutoTokenizer.from_pretrained(folder, local_files_only=True)
            model = AutoModelForSequenceClassification.from_pretrained(folder, local_files_only=True).cuda()
            raw = predict(model, tok, validation, binary=variant == "A")
            s = raw[:, 0 if variant == "A" else j]
            keep = np.array([r["mask"][j] == 1 for r in validation])
            y = np.array([r["y"][j] for r in validation])[keep]
            c = CATEGORIES[j]
            threshold = comparison["results"]["f2"][variant][c]["threshold"]
            validation_metrics[variant][c] = dict(threshold=threshold, **counts(y, s[keep], threshold))
            del model
            torch.cuda.empty_cache()
    validation_metrics["C"]["THREAT"] = validation_metrics["A"]["THREAT"]
    # Import package utilities and runtime ONLY; no Django setup/settings/ORM.
    sys.path.insert(0, args.runtime)
    from app.ml_engines import _bundle
    from app.ml_runtime import infer_models
    from app.trainer_package import write_package

    native_checks = {}
    probe = validation[0]["text"]
    for j, folder in enumerate(args.specialists):
        folder = Path(folder)
        meta = json.loads((folder / "training.json").read_text())
        model = SimpleNamespace(
            id=j,
            engine=meta["engine"],
            category_id=meta["category_id"],
            artifact=(folder / "model.zip").read_bytes(),
            metrics=meta["metrics"],
        )
        predictions, errors = infer_models([model], probe)
        assert not errors and len(predictions) == 1 and predictions[0]["category"] == CATEGORIES[j]
        tok = AutoTokenizer.from_pretrained(root / f"A-{j}" / "model", local_files_only=True)
        native = AutoModelForSequenceClassification.from_pretrained(
            root / f"A-{j}" / "model", local_files_only=True
        ).cuda()
        confidence = float(predict(native, tok, [validation[0]], binary=True)[0, 0])
        assert abs(confidence - predictions[0]["confidence"]) < 1e-5
        native_checks[CATEGORIES[j]] = dict(
            native_cpu_prediction_matches_gpu=True,
            absolute_difference=abs(confidence - predictions[0]["confidence"]),
        )
        del native
        torch.cuda.empty_cache()
    package_checks = {}
    for variant in ("B", "C"):
        info = comparison["trained"][variant]
        labels = [CATEGORIES[j] for j in info["columns"]]
        thresholds = [info["thresholds"]["f2"][c] for c in labels]
        artifact = _bundle(root / variant, "rubert", None)
        (root / f"{variant}-experimental.zip").write_bytes(artifact)
        meta = dict(
            format=1,
            engine="rubert",
            category_id=None,
            categories=labels,
            thresholds=thresholds,
            eligible=False,
            versions={},
            metrics=dict(labels=labels, thresholds=thresholds),
        )
        try:
            write_package(root / f"{variant}-native-package-rejected.zip", [(meta, artifact)], {})
        except ValueError as exc:
            assert str(exc) == "Binary model category mismatch"
            package_checks[variant] = dict(
                native_export_rejected=True,
                reason=str(exc),
                artifact_sha256=hashlib.sha256(artifact).hexdigest(),
            )
        else:
            raise AssertionError("Unexpected export acceptance")
        model = SimpleNamespace(
            id=variant, engine="rubert", category_id=None, artifact=artifact, metrics=meta["metrics"]
        )
        predictions, errors = infer_models([model], probe)
        assert not predictions and errors
        package_checks[variant]["native_runtime_rejected"] = True
    result = dict(
        provenance=provenance,
        validation_f2=validation_metrics,
        native_specialist_parity=native_checks,
        experimental_exports=package_checks,
        source_fingerprints={
            p: sha(Path(args.runtime) / p)
            for p in (
                "app/ml_engines.py",
                "app/ml_runtime.py",
                "app/trainer_package.py",
                "records/trainer_import.py",
                "records/models.py",
                "pipeline/inference.py",
            )
        },
    )
    save(root / "verification.json", result)
    print("VERIFICATION PASS", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("b6000", "b6000-split", "threat", "threat-original", "runtime", "private-output"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--specialists", nargs=3, required=True)
    main(p.parse_args())
