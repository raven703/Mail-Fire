"""Opt-in local RuBERT training options; native artifact format is unchanged."""
import json
import math
from pathlib import Path

import numpy as np
from sklearn.metrics import average_precision_score, precision_recall_curve

DEFAULTS = {
    "epochs": 10, "batch_size": 16, "auto_batch_size": True,
    "learning_rate": 2e-5, "weight_decay": 0.01,
    "balance": "weighted_loss", "positive_weight": "auto",
    "early_stopping_patience": 2, "trainable_layers": "all",
    "target_recall": 0.95,
    "max_length": 512, "window_overlap": None,
}


def read_profile(path, *, multitask=False):
    import yaml

    path = Path(path)
    text = path.read_text(encoding="utf-8")
    value = json.loads(text) if path.suffix.lower() == ".json" else yaml.safe_load(text)
    defaults = dict(DEFAULTS)
    if multitask:
        defaults.update(window_overlap=128, balance="oversampling", sequence_loss_weight=1.0, token_loss_weight=1.0)
    if not isinstance(value, dict) or set(value) - defaults.keys():
        raise ValueError("Unknown or invalid profile fields")
    config = {**defaults, **value}
    from app.ml_message_windows import processing_options

    processing_options(config)
    for key in ("epochs", "batch_size", "early_stopping_patience"):
        if type(config[key]) is not int or config[key] < 1:
            raise ValueError(f"{key} must be a positive integer")
    for key in ("learning_rate", "weight_decay", "target_recall"):
        x = config[key]
        if type(x) not in (int, float) or not math.isfinite(x) or not 0 <= x <= 1:
            raise ValueError(f"Invalid {key}")
    if config["learning_rate"] == 0 or config["target_recall"] == 0:
        raise ValueError("Learning rate and recall must be positive")
    if type(config["auto_batch_size"]) is not bool:
        raise ValueError("auto_batch_size must be boolean")
    if config["balance"] not in ("none", "weighted_loss", "oversampling"):
        raise ValueError("Invalid balance")
    weight = config["positive_weight"]
    if weight != "auto" and (type(weight) not in (int, float) or not math.isfinite(weight) or weight <= 0):
        raise ValueError("Invalid positive weight")
    layers = config["trainable_layers"]
    if layers != "all" and (type(layers) is not int or layers < 0):
        raise ValueError("Invalid trainable layers")
    if multitask:
        for key in ("sequence_loss_weight", "token_loss_weight"):
            if type(config[key]) not in (int, float) or not math.isfinite(config[key]) or config[key] <= 0:
                raise ValueError(f"{key} must be finite and positive for joint training")
        if config["window_overlap"] is None:
            raise ValueError("Multi-task requires window_overlap")
    return config


def class_weight(labels, options):
    counts = np.bincount(labels, minlength=2)
    if min(counts) == 0:
        raise ValueError("Training needs both classes")
    return float(counts[0] / counts[1] if options["positive_weight"] == "auto" else options["positive_weight"])


def oversample_indices(labels, seed):
    rng = np.random.default_rng(seed)
    groups = [np.flatnonzero(labels == label) for label in (0, 1)]
    if not all(len(g) for g in groups):
        raise ValueError("Training needs both classes")
    n = max(map(len, groups))
    indices = np.concatenate([np.concatenate([g, rng.choice(g, n - len(g), replace=True)]) for g in groups])
    return rng.permutation(indices)


def select_threshold(labels, scores, options):
    precision, recall, thresholds = precision_recall_curve(labels, scores)
    candidates = [(float(p), float(r), float(t)) for p, r, t in zip(precision, recall, thresholds)
                  if r >= options["target_recall"]]
    if not candidates:
        raise ValueError("No validation threshold meets target recall")
    return max(candidates)[2]


def fit_rubert(model, tokenizer, splits, tmp, options, *, device, seed, batch_size, epochs, max_steps, show_progress):
    import torch
    from transformers import EarlyStoppingCallback, Trainer, TrainingArguments

    from app.ml_message_windows import MessageCollator, encode_message, message_loss, processing_options

    processing = processing_options(options)
    # Saved in each checkpoint and the final HF config, including exported ZIPs.
    model.config.mice_text_processing = processing

    train_x, train_y = splits["train"]
    val_x, val_y = splits["validation"]
    weight = class_weight(train_y, options) if options["balance"] == "weighted_loss" else 1.0
    if options["balance"] == "oversampling":
        indices = oversample_indices(train_y, seed)
        train_x, train_y = [train_x[i] for i in indices], train_y[indices]
    layers = options["trainable_layers"]
    if layers != "all":
        encoder = model.base_model.encoder.layer
        if layers > len(encoder):
            raise ValueError("Requested more trainable layers than encoder contains")
        for p in model.base_model.parameters():
            p.requires_grad = False
        for layer in list(encoder)[len(encoder) - layers:]:
            for p in layer.parameters():
                p.requires_grad = True

    class Dataset(torch.utils.data.Dataset):
        def __init__(self, texts, labels):
            self.bags = [encode_message(tokenizer, text, processing, model.config.max_position_embeddings)
                         for text in texts]
            self.labels = labels
        def __len__(self):
            return len(self.labels)
        def __getitem__(self, index):
            return {"windows": self.bags[index], "labels": int(self.labels[index])}

    class MessageTrainer(Trainer):
        def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
            loss, outputs = message_loss(model, inputs, weight)
            return (loss, outputs) if return_outputs else loss

        def prediction_step(self, model, inputs, prediction_loss_only, ignore_keys=None):
            inputs = self._prepare_inputs(inputs)
            with torch.no_grad(), self.compute_loss_context_manager():
                loss, outputs = self.compute_loss(model, inputs, return_outputs=True)
            if prediction_loss_only:
                return loss.detach(), None, None
            return loss.detach(), outputs["logits"].detach(), inputs["labels"].detach()

    def metrics(eval_prediction):
        logits, labels = eval_prediction
        if isinstance(logits, tuple):
            logits = logits[0]
        scores = torch.softmax(torch.as_tensor(logits), dim=-1)[:, 1].numpy()
        return {"average_precision": float(average_precision_score(labels, scores))}

    args = TrainingArguments(
        seed=seed, data_seed=seed, output_dir=str(tmp / "checkpoints"),
        num_train_epochs=epochs if epochs is not None else options["epochs"],
        max_steps=max_steps if max_steps is not None else -1,
        per_device_train_batch_size=batch_size, per_device_eval_batch_size=4,
        auto_find_batch_size=options["auto_batch_size"] and device == "cuda",
        learning_rate=options["learning_rate"], weight_decay=options["weight_decay"],
        eval_strategy="epoch", save_strategy="epoch", logging_strategy="epoch",
        load_best_model_at_end=True, metric_for_best_model="average_precision",
        greater_is_better=True, save_total_limit=2, report_to="none",
        use_cpu=device == "cpu", disable_tqdm=not show_progress,
        remove_unused_columns=False, label_names=["labels"],
    )
    trainer = MessageTrainer(model=model, args=args, train_dataset=Dataset(train_x, train_y),
                          eval_dataset=Dataset(val_x, val_y), compute_metrics=metrics,
                          data_collator=MessageCollator(tokenizer),
                          callbacks=[EarlyStoppingCallback(early_stopping_patience=options["early_stopping_patience"])])
    trainer.model_accepts_loss_kwargs = False
    trainer.train()
    if trainer.state.best_model_checkpoint is None:
        raise RuntimeError("No validation checkpoint was saved")
    history = trainer.state.log_history
    return trainer.model, {"training_profile": options, "positive_weight": weight,
                           "text_processing": processing,
                           "effective_train_rows": len(train_y),
                           "actual_batch_size": trainer.state.train_batch_size,
                           "best_validation_average_precision": trainer.state.best_metric,
                           "best_checkpoint": Path(trainer.state.best_model_checkpoint).name,
                           "training_history": history}


def binary_metrics(labels, scores, threshold):
    """Metrics at the frozen threshold, including ranking quality and raw counts."""
    labels = np.asarray(labels, dtype=int)
    scores = np.asarray(scores, dtype=float)
    if not math.isfinite(threshold) or not 0 <= threshold <= 1:
        raise ValueError("Invalid classifier threshold")
    if labels.shape != scores.shape or set(labels.tolist()) != {0, 1}:
        raise ValueError("Evaluation requires both classes and one score per row")
    if not np.isfinite(scores).all() or np.any((scores < 0) | (scores > 1)):
        raise ValueError("Invalid classifier scores")
    hit = scores >= threshold
    tp = int(np.sum(hit & (labels == 1)))
    fp = int(np.sum(hit & (labels == 0)))
    fn = int(np.sum(~hit & (labels == 1)))
    tn = int(np.sum(~hit & (labels == 0)))
    return {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": tp / max(1, tp + fp), "recall": tp / (tp + fn),
            "f1": 2 * tp / max(1, 2 * tp + fp + fn),
            "support": tp + fn, "average_precision": float(average_precision_score(labels, scores)),
            "false_positive_rate": fp / (fp + tn)}
