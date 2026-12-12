"""Optional neural implementation. Imported only by the multi-task CLI/runtime."""
import numpy as np
import torch
from transformers import BertModel, BertPreTrainedModel

from app.ml_message_windows import message_logits
from app.ml_multitask import BIO, IGNORE, decode_spans, encode_row


class MultiTaskRuBERT(BertPreTrainedModel):
    def __init__(self, config):
        super().__init__(config)
        self.bert = BertModel(config)
        self.dropout = torch.nn.Dropout(config.hidden_dropout_prob)
        self.sequence_classifier = torch.nn.Linear(config.hidden_size, 2)
        self.token_classifier = torch.nn.Linear(config.hidden_size, len(BIO))
        self.post_init()

    def forward(self, input_ids, attention_mask=None, token_type_ids=None):
        encoded = self.bert(input_ids=input_ids, attention_mask=attention_mask,
                            token_type_ids=token_type_ids, return_dict=True)
        return {"logits": self.sequence_classifier(self.dropout(encoded.pooler_output)),
                "token_logits": self.token_classifier(self.dropout(encoded.last_hidden_state))}


class MultiTaskCollator:
    def __init__(self, tokenizer):
        if tokenizer.padding_side != "right":
            raise ValueError("Multi-task requires right padding")
        self.tokenizer = tokenizer

    def __call__(self, examples):
        windows, owners = [], []
        for index, example in enumerate(examples):
            windows.extend(example["windows"])
            owners.extend([index] * len(example["windows"]))
        tokens = self.tokenizer.pad([{k: w[k] for k in ("input_ids", "attention_mask")}
                                     for w in windows], padding=True, return_tensors="pt")
        size = tokens["input_ids"].shape[1]
        return {"labels": torch.tensor([e["labels"] for e in examples], dtype=torch.long),
                "message_index": torch.tensor(owners, dtype=torch.long),
                "token_labels": torch.tensor([w["token_labels"] + [IGNORE] * (size - len(w["token_labels"]))
                                              for w in windows], dtype=torch.long), **tokens}


def multitask_loss(model, inputs, sequence_weight=1.0, token_weight=1.0, positive_weight=1.0):
    tokens = {k: v for k, v in inputs.items() if k not in {"labels", "message_index", "token_labels"}}
    outputs = model(**tokens)
    logits = message_logits(outputs["logits"], inputs["message_index"], len(inputs["labels"]))
    sequence_loss = torch.nn.functional.cross_entropy(logits, inputs["labels"],
        weight=logits.new_tensor([1.0, positive_weight]))
    labels = inputs["token_labels"].reshape(-1)
    known = labels != IGNORE
    flat = outputs["token_logits"].float().reshape(-1, len(BIO))
    # cross_entropy(all ignored) is NaN. A graph-connected zero is safe.
    token_loss = torch.nn.functional.cross_entropy(flat[known], labels[known]) if known.any() else flat.sum() * 0
    return sequence_weight * sequence_loss + token_weight * token_loss, {
        "logits": logits, "sequence_loss": sequence_loss, "token_loss": token_loss}


def predict_rows(model, tokenizer, rows):
    """Mean token logits over overlapping contexts, max sequence probability."""
    model.eval()
    device = next(model.parameters()).device
    scores, predictions, encodings, fragments = [], [], [], []
    options = model.config.mice_text_processing
    for row in rows:
        encoded = encode_row(tokenizer, row, options, model.config.max_position_embeddings)
        totals = np.zeros((len(encoded["offsets"]), len(BIO)), dtype=np.float64)
        counts = np.zeros(len(totals), dtype=int)
        best = 0.0
        for window in encoded["windows"]:
            tokens = tokenizer.pad([{k: window[k] for k in ("input_ids", "attention_mask")}],
                                   padding=True, return_tensors="pt")
            with torch.inference_mode():
                output = model(**{k: v.to(device) for k, v in tokens.items()})
            best = max(best, float(output["logits"].float().softmax(-1)[0, 1].cpu()))
            values = output["token_logits"][0].float().cpu().numpy()
            for position, index in enumerate(window["token_indices"]):
                if index >= 0:
                    totals[index] += values[position]
                    counts[index] += 1
        if len(counts) and not (counts > 0).all():
            raise RuntimeError("Incomplete token window coverage")
        predicted = (totals / np.maximum(counts[:, None], 1)).argmax(-1).tolist()
        scores.append(best)
        predictions.append(predicted)
        encodings.append(encoded)
        fragments.append(decode_spans(row["text"], encoded["offsets"], predicted))
    return np.asarray(scores), predictions, encodings, fragments


def fit_multitask(model, tokenizer, rows, category, tmp, options, *, device, seed=42, max_steps=-1):
    """Existing Trainer conventions: message AP early stopping, fresh optimizer."""
    from sklearn.metrics import average_precision_score
    from transformers import EarlyStoppingCallback, Trainer, TrainingArguments

    from app.ml_training_options import class_weight, oversample_indices

    train = [r for r in rows if r["split"] == "train"]
    validation = [r for r in rows if r["split"] == "validation"]
    y = np.array([int(category in r["labels"]) for r in train])
    positive_weight = class_weight(y, options) if options["balance"] == "weighted_loss" else 1.0
    layers = options["trainable_layers"]
    if layers != "all":
        if layers > len(model.bert.encoder.layer):
            raise ValueError("Requested more trainable layers than encoder contains")
        for parameter in model.bert.parameters():
            parameter.requires_grad = False
        for layer in list(model.bert.encoder.layer)[len(model.bert.encoder.layer) - layers:]:
            for parameter in layer.parameters():
                parameter.requires_grad = True

    def dataset(subset):
        return [{"windows": encode_row(tokenizer, r, options, model.config.max_position_embeddings)["windows"],
                 "labels": int(category in r["labels"])} for r in subset]

    training = dataset(train)
    if options["balance"] == "oversampling":
        training = [training[i] for i in oversample_indices(y, seed)]

    class MultiTaskTrainer(Trainer):
        def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
            loss, outputs = multitask_loss(model, inputs, options["sequence_loss_weight"],
                                          options["token_loss_weight"], positive_weight)
            return (loss, outputs) if return_outputs else loss

        def prediction_step(self, model, inputs, prediction_loss_only, ignore_keys=None):
            inputs = self._prepare_inputs(inputs)
            with torch.no_grad(), self.compute_loss_context_manager():
                loss, outputs = self.compute_loss(model, inputs, return_outputs=True)
            if prediction_loss_only:
                return loss.detach(), None, None
            return loss.detach(), outputs["logits"].detach(), inputs["labels"].detach()

    def metrics(value):
        logits, labels = value
        return {"average_precision": float(average_precision_score(labels,
            torch.as_tensor(logits).softmax(-1)[:, 1].numpy()))}

    args = TrainingArguments(output_dir=str(tmp / "checkpoints"), seed=seed, data_seed=seed,
        num_train_epochs=options["epochs"], max_steps=max_steps,
        per_device_train_batch_size=options["batch_size"], per_device_eval_batch_size=1,
        auto_find_batch_size=options["auto_batch_size"] and device == "cuda",
        learning_rate=options["learning_rate"], weight_decay=options["weight_decay"],
        eval_strategy="epoch", save_strategy="epoch", logging_strategy="epoch",
        load_best_model_at_end=True, metric_for_best_model="average_precision", greater_is_better=True,
        save_total_limit=2, report_to="none", use_cpu=device == "cpu",
        remove_unused_columns=False, label_names=["labels"], disable_tqdm=True)
    trainer = MultiTaskTrainer(model=model, args=args, train_dataset=training, eval_dataset=dataset(validation),
        data_collator=MultiTaskCollator(tokenizer), compute_metrics=metrics,
        callbacks=[EarlyStoppingCallback(early_stopping_patience=options["early_stopping_patience"])])
    trainer.model_accepts_loss_kwargs = False
    trainer.train()
    if trainer.state.best_model_checkpoint is None:
        raise RuntimeError("No validation checkpoint was saved")
    return trainer.model, {"training_history": trainer.state.log_history,
        "best_checkpoint": tmp.joinpath(trainer.state.best_model_checkpoint).name,
        "best_validation_average_precision": trainer.state.best_metric,
        "effective_train_rows": len(training), "actual_batch_size": trainer.state.train_batch_size,
        "optimizer": "fresh AdamW; no checkpoint resume", "positive_weight": positive_weight}