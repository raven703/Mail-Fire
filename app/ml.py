"""Supervised baseline; artifacts are only generated internally, never uploaded."""

import hashlib
import pickle
import re
import time

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import precision_recall_fscore_support
from sklearn.multiclass import OneVsRestClassifier
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import MultiLabelBinarizer

VERSION = "tfidf-logreg-1"


def group_hash(text):
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().lower().encode()).hexdigest()


def snapshot_hash(examples):
    """Reproducible digest of the selected reviewed training corpus."""
    value = "\n".join(sorted(
        group_hash(item["text"]) + ":" + ",".join(sorted(item["labels"]))
        for item in examples
    ))
    return hashlib.sha256(value.encode()).hexdigest()


def train(examples, min_f1=0.7, *, seed=42, parent_artifact=None, parent_metrics=None,
          evaluate_test=True, target_recall=None, prediction_sink=None):
    from app.ml_split import partition

    if not 0 <= min_f1 <= 1:
        raise ValueError("Invalid F1 threshold")
    if target_recall is not None and (not np.isfinite(target_recall) or not 0 < target_recall <= 1):
        raise ValueError("Invalid target_recall")
    started = time.monotonic()
    groups = {}
    for example in examples:
        # Recompute: a caller cannot put identical text in different splits.
        key = group_hash(example["text"])
        if key in groups and sorted(groups[key]["labels"]) != sorted(example["labels"]):
            raise ValueError("Conflicting labels for identical content")
        if key in groups and (groups[key].get("group_id") != example.get("group_id")
                              or groups[key].get("split") != example.get("split")):
            raise ValueError("Identical content has conflicting group or split")
        groups[key] = example
    if len(groups) < 30:
        raise ValueError("At least 30 distinct approved examples are required")
    from app.ml_split import continuation_groups, split_history

    groups = continuation_groups(groups, parent_metrics)
    partitions = partition(groups, seed=seed)
    if partitions is None:
        keys = sorted(groups)
        rng = np.random.default_rng(seed)
        rng.shuffle(keys)
        n = len(keys)
        partitions = {
            "train": keys[: int(n * 0.6)],
            "validation": keys[int(n * 0.6) : int(n * 0.8)],
            "test": keys[int(n * 0.8) :],
        }
    labels = MultiLabelBinarizer()
    # Development-only category discovery must not depend on held-out labels.
    labels.fit([groups[k]["labels"] for name in ("train", "validation")
                for k in partitions[name]] if not evaluate_test else [e["labels"] for e in groups.values()])
    if len(labels.classes_) < (2 if evaluate_test else 1):
        raise ValueError("At least two labels required")
    previous = pickle.loads(parent_artifact) if parent_artifact is not None else None
    if previous is not None and previous["labels"] != list(labels.classes_):
        raise ValueError("Для новых или отсутствующих категорий TF-IDF обучите новую модель")
    x = {split: [groups[k]["text"] for k in members] for split, members in partitions.items()}
    y = {
        split: labels.transform([groups[k]["labels"] for k in members])
        for split, members in partitions.items()
        if evaluate_test or split != "test"
    }
    for split, matrix in y.items():
        if any(
            matrix[:, i].sum() < 1 or matrix[:, i].sum() == len(matrix) for i in range(len(labels.classes_))
        ):
            raise ValueError(f"Insufficient positive/negative label coverage in {split}; add examples")
    pipeline = Pipeline(
        [
            ("tfidf", TfidfVectorizer(ngram_range=(1, 2), max_features=50000)),
            ("classifier", OneVsRestClassifier(LogisticRegression(max_iter=500, random_state=seed))),
        ]
    )
    if parent_artifact is None:
        pipeline.fit(x["train"], y["train"])
    else:
        # Only trusted internally generated artifacts from the database are accepted.
        pipeline = previous["pipeline"]
        features = pipeline.named_steps["tfidf"].transform(x["train"])
        classifier = pipeline.named_steps["classifier"]
        if len(classifier.estimators_) != len(labels.classes_):
            raise ValueError("Несовместимый классификатор TF-IDF")
        for column, estimator in enumerate(classifier.estimators_):
            if not isinstance(estimator, LogisticRegression):
                raise ValueError("Эта модель TF-IDF не поддерживает дообучение")
            estimator.set_params(warm_start=True, max_iter=500)
            estimator.fit(features, y["train"][:, column])
    # Category thresholds are selected only on validation, never on test data.
    probabilities = pipeline.predict_proba(x["validation"])
    if len(labels.classes_) == 1:
        probabilities = probabilities[:, 1:2]
    thresholds = []
    for column in range(len(labels.classes_)):
        if target_recall is not None:
            from app.ml_training_options import select_threshold

            thresholds.append(select_threshold(y["validation"][:, column], probabilities[:, column],
                                               {"target_recall": target_recall}))
            continue
        scores = []
        for threshold in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8):
            _, _, f1, _ = precision_recall_fscore_support(
                y["validation"][:, column],
                probabilities[:, column] >= threshold,
                average="binary",
                zero_division=0,
            )
            scores.append((float(f1), threshold))
        thresholds.append(max(scores)[1])
    metrics = {
        "version": VERSION,
        "split_sizes": {k: len(v) for k, v in partitions.items()},
        "labels": list(labels.classes_),
        "thresholds": thresholds,
        "split_group_hashes": split_history(partitions, parent_metrics),
        "quality_gate_min_f1": min_f1,
        "continuation": parent_artifact is not None,
        "seed": seed,
        "training_seconds": time.monotonic() - started,
        "text_processing": {"analyzer": "word", "ngram_range": [1, 2], "max_features": 50000,
                            "truncation": False},
        "target_recall": target_recall,
        "evaluation_history_known": bool((parent_metrics or {}).get("split_group_hashes"))
            and (parent_metrics or {}).get("evaluation_history_known", True) if parent_artifact else True,
    }
    from app.ml_training_options import binary_metrics

    for split in ("validation", "test") if evaluate_test else ("validation",):
        values = probabilities if split == "validation" else pipeline.predict_proba(x[split])
        metrics[split] = {str(label): binary_metrics(y[split][:, column], values[:, column], thresholds[column])
                          for column, label in enumerate(labels.classes_)}
        if prediction_sink is not None:
            for column, label in enumerate(labels.classes_):
                prediction_sink(split, str(label), x[split], y[split][:, column], values[:, column], thresholds[column])
    if not evaluate_test:
        metrics["development_only"] = True
    eligible = evaluate_test and all(
        record["f1"] >= min_f1 for split in ("validation", "test") for record in metrics[split].values()
    )
    artifact = pickle.dumps(
        {"pipeline": pipeline, "labels": list(labels.classes_), "thresholds": thresholds}, protocol=5
    )
    return artifact, metrics, eligible


def infer(artifact, text):
    # SECURITY: only load artifacts generated by train() from the trusted DB.
    from app.model_cache import cache
    with cache.use(artifact, 'tfidf', pickle.loads) as model:
        return _infer_loaded(model, text)


def _infer_loaded(model, text):
    probabilities = model["pipeline"].predict_proba([text])[0]
    if len(model["labels"]) == 1:
        probabilities = probabilities[1:2]
    return [
        {
            "category": label,
            "confidence": float(probability),
            "threshold": threshold,
            "matched": bool(probability >= threshold),
            "uncertain": bool(abs(probability - threshold) < 0.1),
        }
        for label, probability, threshold in zip(model["labels"], probabilities, model["thresholds"])
    ]
