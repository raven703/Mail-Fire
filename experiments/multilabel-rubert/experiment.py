"""Offline A/B/C experiment. Private inputs/weights stay outside this checkout."""

import argparse
import gc
import hashlib
import importlib.util
import json
import os
import random
import time
import zipfile
from pathlib import Path

os.environ.update(
    HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_DATASETS_OFFLINE="1", TOKENIZERS_PARALLELISM="false"
)
import numpy as np
import torch
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.neighbors import NearestNeighbors
from transformers import AutoModelForSequenceClassification, AutoTokenizer, set_seed

CATEGORIES = ["pack-ru2-financial-plans", "pack-ru2-pricing", "THREAT"]
SPLITS = ("train", "validation", "test")


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def read(path):
    return [json.loads(s) for s in Path(path).read_text().splitlines() if s.strip()]


def counts(y, scores, threshold):
    y = np.asarray(y, dtype=bool)
    pred = np.asarray(scores) >= threshold
    tp, fp = int((y & pred).sum()), int((~y & pred).sum())
    fn, tn = int((y & ~pred).sum()), int((~y & ~pred).sum())
    return dict(
        TP=tp,
        FP=fp,
        FN=fn,
        TN=tn,
        n=len(y),
        precision=tp / max(1, tp + fp),
        recall=tp / max(1, tp + fn),
        f1=2 * tp / max(1, 2 * tp + fp + fn),
        f2=5 * tp / max(1, 5 * tp + 4 * fn + fp),
    )


def select(y, scores, objective):
    candidates = np.unique(np.r_[0.0, 1.0, scores])

    def rank(t):
        m = counts(y, scores, t)
        return m[objective], m["recall"], m["precision"], float(t)

    return float(max(candidates, key=rank))


def masked_loss(logits, targets, mask, positive_weights, task_weights):
    loss = torch.nn.functional.binary_cross_entropy_with_logits(
        logits.float(), targets, reduction="none", pos_weight=positive_weights
    )
    # Global observed-count normalization gives each task equal total mass
    # despite different dataset sizes; missing labels contribute exactly zero.
    return (loss * mask * task_weights).sum() / logits.shape[0]


def load_data(args):
    original = read(args.b6000)
    split = json.loads(Path(args.b6000_split).read_text())
    mapping = {r["id"]: r["split"] for r in split}
    assert len(mapping) == len(original) == 6000
    rows = []
    for r in original:
        assert set(r["labels"]) <= set(CATEGORIES[:2])
        rows.append(
            dict(
                text=(r["subject"].strip() + "\n" + r["body"].strip()).strip(),
                group="B:" + r["group_id"],
                split=mapping[r["id"]],
                y=[int(c in r["labels"]) for c in CATEGORIES[:2]] + [0],
                mask=[1, 1, 0],
            )
        )
    for s in SPLITS:
        for r in read(Path(args.threat) / f"adapted-{s}.jsonl"):
            assert r["split"] == s and r["labels"] in (["SAFE"], ["THREAT"])
            rows.append(
                dict(
                    text=r["text"],
                    group="T:" + r["group_id"],
                    split=s,
                    y=[0, 0, int("THREAT" in r["labels"])],
                    mask=[0, 0, 1],
                )
            )
    groups, hashes = {}, {}
    for r in rows:
        assert groups.setdefault(r["group"], r["split"]) == r["split"], "Group leakage"
        key = hashlib.sha256(" ".join(r["text"].lower().split()).encode()).hexdigest()
        assert hashes.setdefault(key, r["split"]) == r["split"], "Exact normalized leakage"
    # Structural audit only: similarities are not model features or labels.
    vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(3, 5), max_features=100000, dtype=np.float32)
    x = vectorizer.fit_transform([r["text"] for r in rows])
    near = {}
    for i, s in enumerate(SPLITS):
        for t in SPLITS[i + 1 :]:
            a = np.array([i for i, r in enumerate(rows) if r["split"] == s])
            b = np.array([i for i, r in enumerate(rows) if r["split"] == t])
            nn = NearestNeighbors(n_neighbors=1, metric="cosine", n_jobs=4).fit(x[a])
            distances, _ = nn.kneighbors(x[b])
            near[s + ":" + t] = dict(
                max_similarity=float(1 - distances.min()),
                rows_at_or_above_078=int((distances[:, 0] <= 0.22).sum()),
            )
    audit = dict(
        total=len(rows),
        group_isolation=True,
        normalized_exact_isolation=True,
        similarity_audit=near,
        observed_labels={},
        unknown_labels={},
    )
    for s in SPLITS:
        subset = [r for r in rows if r["split"] == s]
        audit["observed_labels"][s] = {
            c: dict(
                positive=sum(r["y"][j] * r["mask"][j] for r in subset),
                negative=sum((1 - r["y"][j]) * r["mask"][j] for r in subset),
            )
            for j, c in enumerate(CATEGORIES)
        }
        audit["unknown_labels"][s] = {
            c: sum(1 - r["mask"][j] for r in subset) for j, c in enumerate(CATEGORIES)
        }
    return rows, audit


@torch.inference_mode()
def predict(model, tokenizer, rows, binary=False):
    model.eval()
    output = []
    device = next(model.parameters()).device
    for start in range(0, len(rows), 16):
        tokens = tokenizer(
            [r["text"] for r in rows[start : start + 16]],
            padding=True,
            truncation=True,
            max_length=512,
            return_tensors="pt",
        ).to(device)
        logits = model(**tokens).logits.float()
        p = logits.softmax(-1)[:, 1:2] if binary else logits.sigmoid()
        output.append(p.cpu().numpy())
    return np.concatenate(output)


def train(args, rows, name, columns, epochs):
    set_seed(42)
    tr = [r for r in rows if r["split"] == "train" and any(r["mask"][j] for j in columns)]
    y = np.array([[r["y"][j] for j in columns] for r in tr], dtype=np.float32)
    mask = np.array([[r["mask"][j] for j in columns] for r in tr], dtype=np.float32)
    positives = (y * mask).sum(0)
    observed = mask.sum(0)
    pw = torch.tensor((observed - positives) / positives, device="cuda")
    tw = torch.tensor(len(tr) / (len(columns) * observed), device="cuda")
    tokenizer = AutoTokenizer.from_pretrained(args.base, local_files_only=True)
    model = AutoModelForSequenceClassification.from_pretrained(
        args.base,
        num_labels=len(columns),
        local_files_only=True,
        ignore_mismatched_sizes=True,
        problem_type="multi_label_classification",
    ).cuda()
    model.config.id2label = {k: CATEGORIES[j] for k, j in enumerate(columns)}
    model.config.label2id = {v: k for k, v in model.config.id2label.items()}
    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-5, weight_decay=0.01)
    steps = epochs * ((len(tr) + 7) // 8)
    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lambda step: max(0.0, 1 - step / steps))
    start = time.monotonic()
    losses = []
    for epoch in range(epochs):
        indices = list(range(len(tr)))
        random.Random(42 + epoch).shuffle(indices)
        model.train()
        total = 0.0
        for k in range(0, len(indices), 8):
            batch = indices[k : k + 8]
            tokens = tokenizer(
                [tr[i]["text"] for i in batch],
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            ).to("cuda")
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                logits = model(**tokens).logits
                loss = masked_loss(
                    logits,
                    torch.tensor(y[batch], device="cuda"),
                    torch.tensor(mask[batch], device="cuda"),
                    pw,
                    tw,
                )
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optimizer.step()
            scheduler.step()
            total += float(loss.detach())
        losses.append(total / ((len(tr) + 7) // 8))
        print(name, "epoch", epoch + 1, "loss", losses[-1], flush=True)
    folder = Path(args.private_output) / name
    folder.mkdir()
    model.save_pretrained(folder)
    tokenizer.save_pretrained(folder)
    del optimizer, scheduler, model
    gc.collect()
    torch.cuda.empty_cache()
    # Always measure serialized/reloaded weights, not the in-memory trainer.
    model = AutoModelForSequenceClassification.from_pretrained(folder, local_files_only=True).cuda()
    validation = [r for r in rows if r["split"] == "validation"]
    scores = predict(model, tokenizer, validation)
    thresholds = {}
    for objective in ("f2", "f1"):
        thresholds[objective] = {}
        for k, j in enumerate(columns):
            keep = np.array([r["mask"][j] == 1 for r in validation])
            thresholds[objective][CATEGORIES[j]] = select(
                np.array([r["y"][j] for r in validation])[keep], scores[keep, k], objective
            )
    info = dict(
        columns=columns,
        epochs=epochs,
        steps=steps,
        seed=42,
        batch_size=8,
        positive_weights=pw.cpu().tolist(),
        task_weights=tw.cpu().tolist(),
        losses=losses,
        training_seconds=time.monotonic() - start,
        weights_sha256=sha(folder / "model.safetensors"),
        thresholds=thresholds,
    )
    save(folder / "threshold-lock.json", info)
    del model
    gc.collect()
    torch.cuda.empty_cache()
    return info


def compatibility(args, trained):
    path = Path(args.runtime) / "app/trainer_package.py"
    spec = importlib.util.spec_from_file_location("package_audit", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = dict(source_sha256=sha(path), checks={})
    for name, info in trained.items():
        labels = [CATEGORIES[j] for j in info["columns"]]
        thresholds = [info["thresholds"]["f2"][c] for c in labels]
        meta = dict(
            format=1,
            engine="rubert",
            category_id=None,
            categories=labels,
            thresholds=thresholds,
            eligible=False,
            versions=module.versions(),
            metrics=dict(labels=labels, thresholds=thresholds),
        )
        try:
            module.validate_model(meta)
        except ValueError as exc:
            result["checks"][name] = dict(supported=False, error=str(exc))
        else:
            raise AssertionError("Unexpected multilabel acceptance: investigate before publication")
    for name, folder in zip(("A-finance", "A-pricing", "A-threat"), args.specialists):
        meta = json.loads((Path(folder) / "training.json").read_text())
        meta.update(categories=meta["metrics"]["labels"], thresholds=[meta["metrics"]["threshold"]])
        module.validate_model(meta)
        result["checks"][name] = dict(metadata_accepted=True)
    return result


def run(args):
    output = Path(args.private_output)
    output.mkdir(parents=True, exist_ok=False)
    os.chmod(output, 0o700)
    torch.set_num_threads(4)
    assert torch.cuda.is_available() and "4060" in torch.cuda.get_device_name(0)
    rows, audit = load_data(args)
    save(output / "data-audit.json", audit)
    # Stop on high-similarity cross-split records: never silently repair frozen tests.
    assert not any(v["rows_at_or_above_078"] for v in audit["similarity_audit"].values()), (
        "Near leakage requires review"
    )
    protocol = dict(
        seed=42,
        device=torch.cuda.get_device_name(0),
        torch=torch.__version__,
        base_source=json.loads((Path(args.base) / "mice-source.json").read_text()),
        primary_objective="validation F2, ties recall, precision, threshold",
        secondary_objective="validation F1, ties recall, precision, threshold",
        loss="masked BCEWithLogits, pos_weight=negative/positive; equal task mass",
        missing="B6000 threat unknown; THREAT finance/pricing unknown; never negative",
        learning_rate=2e-5,
        weight_decay=0.01,
        max_length=512,
        schedule="linear decay, no warmup",
        epochs=dict(B=4, C=2),
        model_selection="fixed final epoch; no test selection",
        inputs={str(p): sha(p) for p in (args.b6000, args.b6000_split)},
        script_sha256=sha(__file__),
    )
    save(output / "protocol.json", protocol)
    trained = {"B": train(args, rows, "B", [0, 1, 2], 4), "C": train(args, rows, "C", [0, 1], 2)}
    # Lock ALL thresholds before the first test forward pass (including A).
    validation = [r for r in rows if r["split"] == "validation"]
    specialist_scores, specialist_info = {}, {}
    for j, folder in enumerate(args.specialists):
        folder = Path(folder)
        meta = json.loads((folder / "training.json").read_text())
        assert sha(folder / "model.zip") == meta["artifact_sha256"]
        extracted = output / f"A-{j}"
        with zipfile.ZipFile(folder / "model.zip") as archive:
            # Only known, hashed local artifacts, never user-supplied archives.
            for entry in archive.infolist():
                assert not Path(entry.filename).is_absolute() and ".." not in Path(entry.filename).parts
            archive.extractall(extracted)
        tok = AutoTokenizer.from_pretrained(extracted / "model", local_files_only=True)
        model = AutoModelForSequenceClassification.from_pretrained(
            extracted / "model", local_files_only=True
        ).cuda()
        scores = predict(model, tok, validation, binary=True)[:, 0]
        specialist_scores[j] = scores
        keep = np.array([r["mask"][j] == 1 for r in validation])
        y = np.array([r["y"][j] for r in validation])[keep]
        specialist_info[CATEGORIES[j]] = dict(
            artifact_sha256=meta["artifact_sha256"],
            original_threshold=meta["metrics"]["threshold"],
            thresholds={obj: select(y, scores[keep], obj) for obj in ("f2", "f1")},
        )
        del model
        torch.cuda.empty_cache()
    save(
        output / "all-thresholds-locked.json",
        dict(trained=trained, specialists=specialist_info, test_forward_passes=0),
    )
    results = {obj: {variant: {} for variant in ("A", "B", "C")} for obj in ("f2", "f1", "original_A")}
    test = [r for r in rows if r["split"] == "test"]
    all_scores = {}
    for name, columns in [("A", [0, 1, 2]), ("B", [0, 1, 2]), ("C", [0, 1])]:
        for j in columns:
            folder = output / f"A-{j}" / "model" if name == "A" else output / name
            tok = AutoTokenizer.from_pretrained(folder, local_files_only=True)
            model = AutoModelForSequenceClassification.from_pretrained(folder, local_files_only=True).cuda()
            raw = predict(model, tok, test, binary=name == "A")
            s = raw[:, 0 if name == "A" else j]
            all_scores[name, j] = s
            keep = np.array([r["mask"][j] == 1 for r in test])
            y = np.array([r["y"][j] for r in test])[keep]
            c = CATEGORIES[j]
            for obj in ("f2", "f1"):
                threshold = (specialist_info[c] if name == "A" else trained[name])["thresholds"][obj]
                if name != "A":
                    threshold = threshold[c]
                results[obj][name][c] = dict(threshold=threshold, **counts(y, s[keep], threshold))
            if name == "A":
                threshold = specialist_info[c]["original_threshold"]
                results["original_A"]["A"][c] = dict(threshold=threshold, **counts(y, s[keep], threshold))
            del model
            torch.cuda.empty_cache()
    for obj in ("f2", "f1"):
        results[obj]["C"]["THREAT"] = dict(results[obj]["A"]["THREAT"])
    results["original_A"] = results["original_A"]["A"]
    paired = {}
    for name in ("B", "C"):
        paired[name] = {}
        for j, c in enumerate(CATEGORIES):
            keep = np.array([r["mask"][j] == 1 and r["y"][j] == 1 for r in test])
            a = all_scores["A", j] >= specialist_info[c]["thresholds"]["f2"]
            b = a if name == "C" and j == 2 else all_scores[name, j] >= trained[name]["thresholds"]["f2"][c]
            paired[name][c] = dict(
                new_misses=int((keep & a & ~b).sum()), recovered_misses=int((keep & ~a & b).sum())
            )
    comparison = dict(
        status="completed",
        protocol=protocol,
        data_audit=audit,
        trained=trained,
        specialists=specialist_info,
        results=results,
        paired_positive_errors=paired,
        compatibility=compatibility(args, trained),
    )
    save(output / "metrics.json", comparison)
    print(json.dumps(results["f2"], indent=2), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("b6000", "b6000-split", "threat", "base", "runtime", "private-output"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--specialists", nargs=3, required=True)
    run(p.parse_args())
