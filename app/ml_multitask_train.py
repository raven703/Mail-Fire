"""Local two-head training, using the same model and windows as inference."""
import io
import json
import logging
import os
import random
import tempfile
import zipfile
from pathlib import Path

import torch
from safetensors.torch import save_file
from torch.nn.functional import cross_entropy
from transformers import AutoTokenizer, set_seed

from app.ml import group_hash
from app.ml_engines import MAX_ARTIFACT, _base_path, _binary_data, _load_binary, _offline
from app.ml_message_windows import processing_options
from app.ml_multitask import BIO, IGNORE, encode_row
from app.ml_multitask_model import MultiTaskRuBERT, predict_rows
from app.ml_multitask_runtime import validate_metadata
from app.ml_split import split_history
from app.semantic_text import VERSION
from app.span_review import training_mode

ENGINE = "rubert-multitask"
logger = logging.getLogger(__name__)


class TrainingWindowLimitError(ValueError):
    """Deterministic limit failure; cannot be repaired by retrying."""


def training_window_limit():
    try:
        cap = int(os.environ.get("MICE_MULTITASK_TRAIN_MAX_WINDOWS", "0"))
    except ValueError:
        raise TrainingWindowLimitError("MICE_MULTITASK_TRAIN_MAX_WINDOWS должен быть целым числом >= 0.") from None
    if cap < 0:
        raise TrainingWindowLimitError("MICE_MULTITASK_TRAIN_MAX_WINDOWS должен быть >= 0.")
    return cap or None


def check_window_limit(count, cap):
    if cap is not None and count > cap:
        raise TrainingWindowLimitError(f"Пример содержит {count} окон; лимит {cap}. Увеличьте MICE_MULTITASK_TRAIN_MAX_WINDOWS.")


def preflight_windows(model, tokenizer, splits, both):
    cap = training_window_limit()
    for name, rows in splits.items():
        maximum = total = 0
        for row in rows:
            inputs = row if name == "train" and both else {"text": row["text"]}
            encoded = encode_row(tokenizer, inputs, model.config.mice_text_processing,
                                 model.config.max_position_embeddings)
            count = len(encoded["windows"])
            check_window_limit(count, cap)
            maximum, total = max(maximum, count), total + count
        logger.info("Training preflight split=%s examples=%s windows=%s max_windows=%s configured_cap=%s",
                    name, len(rows), total, maximum, cap if cap is not None else "unlimited")


def initialize(category, parent):
    if parent is not None:
        manifest, model, tokenizer = _load_binary(parent)
        if manifest["category"] != category or manifest["engine"] != ENGINE:
            raise ValueError("Несовместимая исходная модель.")
        return dict(manifest), model, tokenizer
    path = _base_path("rubert")
    tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, use_fast=True)
    model = MultiTaskRuBERT.from_pretrained(path, local_files_only=True)
    config = model.config
    config.mice_text_processing = processing_options({
        "max_length": min(512, config.max_position_embeddings, tokenizer.model_max_length),
        "window_overlap": 64})
    config.mice_multitask = dict(version=1, category=category, bio_labels=list(BIO),
                                 sequence_labels=["SAFE", "THREAT"], threshold=.5,
                                 offsets="python_unicode_start_inclusive_end_exclusive",
                                 token_overlap_aggregation="mean_logits")
    return dict(engine=ENGINE, category=category, format=1,
                text_processing=config.mice_text_processing), model, tokenizer


def pack(manifest, model, tokenizer):
    validate_metadata(manifest, model.config.to_dict())
    output = io.BytesIO()
    with tempfile.TemporaryDirectory() as folder, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        root = Path(folder)
        model.config.to_json_file(root / "config.json", use_diff=False)
        save_file({k: v.detach().cpu().contiguous() for k, v in model.state_dict().items()},
                  str(root / "model.safetensors"))
        tokenizer.save_pretrained(folder)
        archive.writestr("manifest.json", json.dumps(manifest))
        for name in ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json"):
            archive.write(root / name, "model/" + name)
        if sum(entry.file_size for entry in archive.infolist()) > MAX_ARTIFACT:
            raise ValueError("Превышен размер модели.")
    return output.getvalue()


def score(tp, fp, fn):
    return {"precision": tp / max(1, tp + fp), "recall": tp / max(1, tp + fn),
            "f1": 2 * tp / max(1, 2 * tp + fp + fn), "support": tp + fn}


def evaluate(model, tokenizer, rows, category, threshold=None):
    # Evaluation compares decoded boundaries directly, without aligning gold spans.
    predictions, fragments = [], []
    for row in rows:
        scores, _, _, decoded = predict_rows(model, tokenizer, [{"text": row["text"]}], max_windows=training_window_limit())
        predictions.append(scores[0])
        fragments.append(decoded[0])
    positives = {i for i, row in enumerate(rows) if category in row["labels"]}

    def classify(cut):
        hits = {i for i, p in enumerate(predictions) if p >= cut}
        return score(len(hits & positives), len(hits - positives), len(positives - hits))

    if threshold is None:
        threshold = max((.3, .4, .5, .6, .7), key=lambda t: (classify(t)["f1"], classify(t)["recall"], t))
    expected, actual = set(), set()
    complete = 0
    for i, (row, predicted) in enumerate(zip(rows, fragments)):
        if row["span_annotation_status"] != "complete":
            continue
        complete += 1
        for dest, spans in ((expected, row["threat_spans"]), (actual, predicted)):
            dest.update((i, s["start"], s["end"]) for s in spans)
    spans = score(len(actual & expected), len(actual - expected), len(expected - actual))
    return threshold, {category: classify(threshold)}, ({"Точные границы": spans} if complete else {})


def step(model, tokenizer, row, category, both, device):
    inputs = row if both else {"text": row["text"]}
    encoded = encode_row(tokenizer, inputs, model.config.mice_text_processing, model.config.max_position_embeddings)
    windows = encoded["windows"]
    check_window_limit(len(windows), training_window_limit())
    # One message target for the strongest window. Recompute just that window
    # with gradients. Backpropagate token losses one window at a time.
    def forward(w):
        return model(**{k: torch.tensor([w[k]], device=device) for k in ("input_ids", "attention_mask")})

    best = 0
    if len(windows) > 1:
        model.eval()
        with torch.no_grad():
            best = max(range(len(windows)), key=lambda i: forward(windows[i])["logits"].softmax(-1)[0, 1].item())
    model.train()
    if not both:
        model.bert.eval()
    count = sum(x != IGNORE for w in windows for x in w["token_labels"]) if both else 0
    for i, window in enumerate(windows):
        supervised = count and any(x != IGNORE for x in window["token_labels"])
        if not supervised and i != best:
            continue
        output = forward(window)
        loss = 0
        if i == best:
            target = torch.tensor([int(category in row["labels"])], device=device)
            loss = cross_entropy(output["logits"], target)
        if supervised:
            target = torch.tensor(window["token_labels"], device=device)
            loss = loss + cross_entropy(output["token_logits"][0], target, reduction="sum", ignore_index=IGNORE) / count
        if not torch.isfinite(loss):
            raise ValueError("Некорректная ошибка обучения.")
        loss.backward()


def train_multitask(rows, engine, category, min_f1, *, mode="auto", parent_artifact=None, parent_metrics=None):
    _offline()
    set_seed(42)
    if engine != ENGINE:
        raise ValueError("Неверный движок.")
    if not 0 <= min_f1 <= 1:
        raise ValueError("Недопустимый порог F1.")
    data = {}
    for row in rows:
        key = group_hash(row["text"])
        if key in data and row != data[key] and (
                row["span_annotation_status"] != "unannotated"
                or data[key]["span_annotation_status"] != "unannotated"):
            raise ValueError("Устраните дубли с разной разметкой фрагментов.")
        data[key] = row
    partitions = _binary_data(rows, category, parent_metrics=parent_metrics)
    splits = {name: [data[group_hash(t)] for t in texts] for name, (texts, _) in partitions.items()}
    train = splits["train"]
    selected = training_mode(mode, parent_artifact is not None, train)
    both = selected == "both"
    manifest, model, tokenizer = initialize(category, parent_artifact)
    preflight_windows(model, tokenizer, splits, both)
    manifest["text_preparation_version"] = model.config.mice_text_preparation_version = VERSION
    if not both:
        model.requires_grad_(False)
        model.sequence_classifier.requires_grad_(True)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model.to(device)
    optimizer = torch.optim.AdamW([p for p in model.parameters() if p.requires_grad], lr=2e-5 if both else 1e-4)
    for _ in range(2):
        random.shuffle(train)
        for row in train:
            optimizer.zero_grad(set_to_none=True)
            step(model, tokenizer, row, category, both, device)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1., error_if_nonfinite=True)
            optimizer.step()
    history = parent_metrics or {}
    metrics = dict(engine=engine, text_preparation_version=VERSION, labels=[category], training_device=device, head_mode=selected,
                   quality_gate_min_f1=min_f1, continuation=parent_artifact is not None,
                   evaluation_history_known=parent_artifact is None or bool(
                       history.get("split_group_hashes") and history.get("evaluation_history_known", True)),
                   split_sizes={k: len(v) for k, v in splits.items()},
                   split_group_hashes=split_history({k: [group_hash(r["text"]) for r in v]
                                                     for k, v in splits.items()}, parent_metrics))
    cutoff = None
    for name in ("validation", "test"):
        cutoff, metrics[name], metrics["spans_" + name] = evaluate(model, tokenizer, splits[name], category, cutoff)
    model.config.mice_multitask["threshold"] = metrics["threshold"] = cutoff
    eligible = all(metrics[name][category]["f1"] >= min_f1 for name in ("validation", "test"))
    artifact = pack(manifest, model, tokenizer)
    del optimizer, model
    # Require compatibility with the production loader before creating a version.
    _load_binary(artifact)
    return artifact, metrics, eligible
