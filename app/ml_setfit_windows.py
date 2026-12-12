"""Two-stage SetFit with message-level contrastive supervision and bounded windows."""
import gc
import time

import numpy as np

from app.ml_message_windows import encode_message, processing_options


def setfit_processing(model):
    value = getattr(model.model_body[0].auto_model.config, "mice_text_processing", None)
    if value is None:
        return None
    expected = {**processing_options(value), "aggregation": "mean_embedding"}
    if value != expected:
        raise ValueError("Unsupported SetFit message processing metadata")
    return expected


def message_embedding(body, bag, window_batch_size, *, checkpoint=False):
    from torch.utils.checkpoint import checkpoint as recompute

    total = None
    for start in range(0, len(bag), window_batch_size):
        # Only bounded token inputs survive until recomputation (no attention activations).
        tokens = body.tokenizer.pad(bag[start:start + window_batch_size], padding=True, return_tensors="pt")
        tokens = {k: v.to(body.device) for k, v in tokens.items()}
        def forward(ids, mask):
            features = {"input_ids": ids.to(body.device), "attention_mask": mask.to(body.device)}
            return body(features)["sentence_embedding"].sum(dim=0)
        part = (recompute(forward, tokens["input_ids"], tokens["attention_mask"], use_reentrant=False)
                if checkpoint else forward(tokens["input_ids"], tokens["attention_mask"]))
        total = part if total is None else total + part
    return total / len(bag)


def embeddings(model, bags, window_batch_size):
    import torch

    model.model_body.eval()
    with torch.inference_mode():
        values = torch.stack([message_embedding(model.model_body, bag, window_batch_size) for bag in bags])
        if model.normalize_embeddings:
            values = torch.nn.functional.normalize(values, dim=-1)
        return values.cpu().numpy()


def score_setfit(model, texts):
    processing = setfit_processing(model)
    body = model.model_body
    bags = [encode_message(body.tokenizer, text, processing, body[0].auto_model.config.max_position_embeddings)
            for text in texts]
    # One window at inference is safe even after a training OOM; never truncate.
    values = embeddings(model, bags, 1)
    return np.asarray(model.model_head.predict_proba(values))[:, 1]


def is_cuda_oom(exc):
    text = str(exc).lower()
    return "out of memory" in text and ("cuda" in text or "cudnn" in text)


def retry_cuda(attempt, batch_size, enabled, cleanup):
    """The attempt owns all CUDA objects; traceback is released before retry."""
    history = []
    while True:
        try:
            return attempt(batch_size), history
        except RuntimeError as exc:
            if not enabled or not is_cuda_oom(exc) or batch_size == 1:
                raise
            history.append({"batch_size": batch_size, "error": str(exc)})
        batch_size = max(1, batch_size // 2)
        gc.collect()
        cleanup()
        print(f"CUDA OOM: restarting SetFit from initial weights with batch_size={batch_size}", flush=True)


def fit_setfit(path, splits, tmp, options, *, device, seed, batch_size, epochs, max_steps, show_progress):
    import torch
    from setfit import SetFitModel
    from setfit.sampler import ContrastiveDataset
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score
    from transformers import set_seed

    from app.ml_training_options import class_weight, oversample_indices

    if not 0 < options["target_recall"] <= 1:
        raise ValueError("Invalid target_recall")
    processing = {**processing_options(options), "aggregation": "mean_embedding"}
    train_x, train_y = splits["train"]
    val_x, val_y = splits["validation"]
    if options["balance"] == "oversampling":
        indices = oversample_indices(train_y, seed)
        train_x, train_y = [train_x[i] for i in indices], train_y[indices]
    weight = class_weight(train_y, options) if options["balance"] == "weighted_loss" else 1.0
    started = time.monotonic()
    if device == "cuda":
        torch.cuda.reset_peak_memory_stats()

    def attempt(size):
        set_seed(seed)
        model = SetFitModel.from_pretrained(path, labels=["negative", "positive"], device=device,
                                           local_files_only=True)
        body = model.model_body
        body.max_seq_length = processing["max_length"]
        config = body[0].auto_model.config
        config.mice_text_processing = processing
        layers = options["trainable_layers"]
        if layers != "all":
            encoder = body[0].auto_model.encoder.layer
            if layers > len(encoder):
                raise ValueError("Requested more trainable layers than encoder contains")
            for parameter in body.parameters():
                parameter.requires_grad = False
            for layer in list(encoder)[len(encoder) - layers:]:
                for parameter in layer.parameters():
                    parameter.requires_grad = True
        bags = [encode_message(body.tokenizer, text, processing, config.max_position_embeddings) for text in train_x]
        val_bags = [encode_message(body.tokenizer, text, processing, config.max_position_embeddings) for text in val_x]
        pairs = list(ContrastiveDataset(list(range(len(bags))), list(map(int, train_y)), multilabel=False, num_iterations=5))
        optimizer = torch.optim.AdamW([p for p in body.parameters() if p.requires_grad],
                                     lr=options["learning_rate"], weight_decay=options["weight_decay"])
        best, stale, steps, history = -1.0, 0, 0, []
        checkpoint_path = tmp / "setfit-best.pt"
        count = epochs if epochs is not None else options["epochs"]
        for epoch in range(count):
            body.train()
            losses = []
            for start in range(0, len(pairs), size):
                optimizer.zero_grad(set_to_none=True)
                batch = pairs[start:start + size]
                left, right = [], []
                for pair in batch:
                    left.append(message_embedding(body, bags[pair["sentence_1"]], size, checkpoint=True))
                    right.append(message_embedding(body, bags[pair["sentence_2"]], size, checkpoint=True))
                similarity = torch.nn.functional.cosine_similarity(torch.stack(left), torch.stack(right))
                targets = similarity.new_tensor([p["label"] for p in batch])
                loss = torch.nn.functional.mse_loss(similarity, targets)
                loss.backward()
                optimizer.step()
                losses.append(float(loss.detach()))
                steps += 1
                if max_steps is not None and max_steps > 0 and steps >= max_steps:
                    break
            model.model_head = LogisticRegression(random_state=seed, max_iter=1000,
                                                   class_weight={0: 1.0, 1: weight})
            model.model_head.fit(embeddings(model, bags, size), train_y)
            scores = model.model_head.predict_proba(embeddings(model, val_bags, size))[:, 1]
            ap = float(average_precision_score(val_y, scores))
            record = {"epoch": epoch + 1, "step": steps, "loss": float(np.mean(losses)),
                      "validation_average_precision": ap}
            history.append(record)
            if show_progress:
                print(record, flush=True)
            if ap > best:
                best, stale = ap, 0
                torch.save(body.state_dict(), checkpoint_path)
                best_head = model.model_head
            else:
                stale += 1
            if stale >= options["early_stopping_patience"] or (max_steps is not None and max_steps > 0 and steps >= max_steps):
                break
        body.load_state_dict(torch.load(checkpoint_path, map_location=device, weights_only=True))
        model.model_head = best_head
        return model, {"training_profile": options, "text_processing": processing,
                       "actual_batch_size": size, "window_batch_size": size,
                       "effective_train_rows": len(train_y), "positive_weight": weight,
                       "num_iterations": 5, "best_validation_average_precision": best,
                       "training_history": history, "optimizer_steps": steps}

    (model, metrics), retries = retry_cuda(attempt, batch_size,
        options["auto_batch_size"] and device == "cuda", torch.cuda.empty_cache)
    metrics.update(oom_retries=retries, training_seconds=time.monotonic() - started,
                   peak_vram_allocated_bytes=torch.cuda.max_memory_allocated() if device == "cuda" else 0,
                   peak_vram_reserved_bytes=torch.cuda.max_memory_reserved() if device == "cuda" else 0)
    return model, metrics