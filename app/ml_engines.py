"""Optional fully local SetFit and RuBERT binary classifiers.

Models must be pre-staged as LOCAL directories on the training host.
No LLM, Hugging Face Hub calls, arbitrary uploaded checkpoints, or remote code.
TF-IDF remains the default engine in app.ml.
"""

import hashlib
import io
import os
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from pathlib import Path

import numpy as np
from sklearn.metrics import precision_recall_fscore_support
from sklearn.model_selection import train_test_split

SUPPORTED = {"tfidf", "setfit", "rubert"}
MAX_ARTIFACT = 600 * 1024 * 1024


@contextmanager
def _training_device(device):
    # SetFit's underlying SentenceTransformer Trainer otherwise auto-selects
    # CUDA even when the encoder was explicitly constructed on CPU.
    previous = os.environ.get("ACCELERATE_USE_CPU")
    os.environ["ACCELERATE_USE_CPU"] = "true" if device == "cpu" else "false"
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("ACCELERATE_USE_CPU", None)
        else:
            os.environ["ACCELERATE_USE_CPU"] = previous


def _offline():
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_DATASETS_OFFLINE"] = "1"
    os.environ["WANDB_DISABLED"] = "true"


def _base_path(engine):
    from app.config import settings

    config = settings()
    # Shared RuBERT-tiny2 checkpoint is the default for both engines.
    # Optional dedicated SetFit encoder remains supported for future use.
    if engine not in {"setfit", "rubert"}:
        raise ValueError("Неизвестный движок ML")
    value = (
        config.ml_setfit_base_path or config.ml_rubert_base_path
        if engine == "setfit"
        else config.ml_rubert_base_path
    )
    if not value:
        raise RuntimeError(
            f"Не задан путь к локальной базовой модели для {engine}. "
            "Укажите ML_RUBERT_BASE_PATH или ML_SETFIT_BASE_PATH."
        )
    path = Path(value).resolve()
    if not path.is_dir():
        raise RuntimeError(f"Локальная базовая модель для {engine} отсутствует: {value}")
    # Only local filesystem paths are passed to Transformers/SetFit.
    # The shared RuBERT snapshot must include SentenceTransformer modules.json
    # and pooling metadata for SetFit alongside the Hugging Face config/tokenizer.
    if engine == "setfit" and not (path / "modules.json").is_file():
        raise RuntimeError(
            "SetFit требует SentenceTransformer-совместимую модель (modules.json). "
            "Скачайте полный snapshot cointegrated/rubert-tiny2 с конфигурацией SentenceTransformers, "
            "а не один файл весов."
        )
    if engine == "rubert" and not (path / "config.json").is_file():
        raise RuntimeError("В каталоге RuBERT отсутствует config.json.")
    return str(path)


def _binary_data(examples, category_id, seed=42, parent_metrics=None):
    from app.ml import group_hash
    from app.ml_split import partition

    groups = {}
    metadata = {}
    for item in examples:
        h = group_hash(item["text"])
        label = int(category_id in item["labels"])
        if h in groups and groups[h][1] != label:
            raise ValueError("Противоречивые метки для одинакового текста")
        if h in metadata and (metadata[h].get("group_id") != item.get("group_id")
                              or metadata[h].get("split") != item.get("split")):
            raise ValueError("Identical content has conflicting group or split")
        groups[h] = (item["text"], label)
        metadata[h] = item
    data = list(groups.values())
    if len(data) < 30:
        raise ValueError("Для обучения нужны минимум 30 разных подтверждённых текстов")
    x = [v[0] for v in data]
    y = np.array([v[1] for v in data])
    if min(np.bincount(y, minlength=2)) < 6:
        raise ValueError("Нужно минимум 6 положительных и 6 отрицательных примеров")
    from app.ml_split import continuation_groups

    assigned = partition(continuation_groups(metadata, parent_metrics), seed=seed)
    if assigned is None:
        x_train, x_hold, y_train, y_hold = train_test_split(x, y, test_size=0.4, random_state=seed, stratify=y)
        x_val, x_test, y_val, y_test = train_test_split(
            x_hold, y_hold, test_size=0.5, random_state=seed, stratify=y_hold
        )
        splits = {"train": (x_train, y_train), "validation": (x_val, y_val), "test": (x_test, y_test)}
    else:
        splits = {name: ([groups[key][0] for key in keys], np.array([groups[key][1] for key in keys]))
                  for name, keys in assigned.items()}
    for name, (_, labels) in splits.items():
        if len(set(labels)) != 2:
            raise ValueError(f"Недостаточная представленность классов в {name}")
    return splits


def _bundle(folder, engine, category):
    import json

    result = io.BytesIO()
    with zipfile.ZipFile(result, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as z:
        manifest = {"engine": engine, "category": category, "format": 1}
        config_path = Path(folder) / "config.json"
        if config_path.is_file():
            processing = json.loads(config_path.read_text()).get("mice_text_processing")
            if processing is not None:
                manifest["text_processing"] = processing
        z.writestr("manifest.json", json.dumps(manifest))
        for item in Path(folder).rglob("*"):
            if item.is_file():
                z.write(item, arcname="model/" + item.relative_to(folder).as_posix())
    if result.tell() > MAX_ARTIFACT:
        raise ValueError("Обученная модель превышает лимит 600 МиБ")
    return result.getvalue()


def _scores(engine, model, texts, tokenizer=None):
    if engine == "setfit":
        probabilities = model.predict_proba(texts)
        if hasattr(probabilities, "detach"):
            probabilities = probabilities.detach().cpu().numpy()
        probabilities = np.asarray(probabilities, dtype=float)
        if probabilities.ndim == 1:
            return probabilities
        return probabilities[:, 1]
    import torch

    from app.ml_message_windows import model_processing, score_messages

    processing = model_processing(model)
    if processing is not None:
        return score_messages(model, tokenizer, texts, processing)

    model.eval()
    output = []
    for start in range(0, len(texts), 8):
        tokens = tokenizer(
            texts[start : start + 8], return_tensors="pt", truncation=True, padding=True, max_length=512
        )
        device = next(model.parameters()).device
        tokens = {name: tensor.to(device) for name, tensor in tokens.items()}
        with torch.no_grad():
            logits = model(**tokens).logits
        output.extend(torch.softmax(logits, dim=-1)[:, 1].cpu().numpy().tolist())
    return np.array(output)


def train_binary(examples, engine, category, min_f1, *, device="cpu", batch_size=8,
                 epochs=None, max_steps=None, show_progress=False, seed=42,
                 parent_artifact=None, parent_metrics=None, training_options=None,
                 evaluate_test=True, prediction_sink=None):
    """Train using native artifact formats; CPU remains the server default."""
    if engine not in {"setfit", "rubert"}:
        raise ValueError("Неизвестный нейросетевой движок")
    if not evaluate_test and (engine != "rubert" or training_options is None):
        raise ValueError("Development-only runs require a RuBERT profile")
    if training_options is not None and engine != "rubert":
        raise ValueError("Training profiles currently support RuBERT only")
    advanced_metrics = {}
    if device not in {"auto", "cpu", "cuda"}:
        raise ValueError("device must be auto, cpu or cuda")
    if not 0 <= min_f1 <= 1:
        raise ValueError("Invalid F1 threshold")
    import torch
    from transformers import set_seed

    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    set_seed(seed)
    if batch_size < 1 or (epochs is not None and epochs < 1):
        raise ValueError("batch_size and epochs must be positive")
    if max_steps is not None and max_steps != -1 and max_steps < 1:
        raise ValueError("max_steps must be -1 or positive")
    if device == "cuda":
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("CUDA requested but unavailable")
    _offline()
    splits = _binary_data(examples, category, seed=seed, parent_metrics=parent_metrics)
    x_train, y_train = splits["train"]
    with tempfile.TemporaryDirectory(prefix="mailfire-train-") as tmp:
        path = _base_path(engine) if parent_artifact is None else _extract_parent(parent_artifact, engine, category, Path(tmp) / "parent")
        output = Path(tmp) / "trained"
        if engine == "setfit":
            try:
                from datasets import Dataset
                from setfit import SetFitModel, Trainer, TrainingArguments
            except ImportError as exc:
                raise RuntimeError("Установите опциональные зависимости ml-neural") from exc
            model = SetFitModel.from_pretrained(
                path, labels=["negative", "positive"], device=device, local_files_only=True
            )
            data = Dataset.from_dict({"text": x_train, "label": list(map(int, y_train))})
            args = TrainingArguments(
                seed=seed,
                batch_size=batch_size,
                num_epochs=epochs if epochs is not None else 1,
                max_steps=max_steps if max_steps is not None else 120,
                num_iterations=5,
                end_to_end=False,
                show_progress_bar=show_progress,
                output_dir=str(Path(tmp) / "setfit-checkpoints"),
                report_to="none",
                save_strategy="no",
            )
            with _training_device(device):
                trainer = Trainer(model=model, args=args, train_dataset=data)
                # SetFit does not expose Transformers' use_cpu parameter.
                # Rebuild the underlying arguments/Accelerator before training;
                # env-only selection is insufficient in Transformers 5.x.
                if device == "cpu":
                    from dataclasses import replace

                    inner = trainer.st_trainer
                    inner.args = replace(inner.args, use_cpu=True)
                    inner.create_accelerator_and_postprocess()
                    inner.model.to("cpu")
                trainer.train()
            actual_device = model.model_body.device.type
            if actual_device != device:
                raise RuntimeError(f"SetFit trained on {actual_device}, requested {device}")
            model.save_pretrained(str(output))
        else:
            try:
                import torch
                from transformers import (
                    AutoModelForSequenceClassification,
                    AutoTokenizer,
                    Trainer,
                    TrainingArguments,
                )
            except ImportError as exc:
                raise RuntimeError("Установите опциональные зависимости ml-neural") from exc
            tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
            model = AutoModelForSequenceClassification.from_pretrained(
                path,
                num_labels=2,
                local_files_only=True,
                ignore_mismatched_sizes=parent_artifact is None,
            )

            class BinaryData(torch.utils.data.Dataset):
                def __init__(self, texts, labels):
                    self.enc = tokenizer(texts, truncation=True, max_length=512, padding=True)
                    self.labels = labels

                def __len__(self):
                    return len(self.labels)

                def __getitem__(self, index):
                    return {
                        **{k: torch.tensor(v[index]) for k, v in self.enc.items()},
                        "labels": torch.tensor(int(self.labels[index]), dtype=torch.long),
                    }

            if training_options is not None:
                from app.ml_training_options import fit_rubert

                model, advanced_metrics = fit_rubert(model, tokenizer, splits, Path(tmp), training_options,
                    device=device, seed=seed, batch_size=batch_size, epochs=epochs, max_steps=max_steps,
                    show_progress=show_progress)
            else:
                args = TrainingArguments(
                    seed=seed,
                    data_seed=seed,
                    output_dir=str(Path(tmp) / "output"),
                    num_train_epochs=epochs if epochs is not None else 2,
                    max_steps=max_steps if max_steps is not None else 150,
                    per_device_train_batch_size=batch_size,
                    save_strategy="no",
                    eval_strategy="no",
                    report_to="none",
                    use_cpu=device == "cpu",
                    disable_tqdm=not show_progress,
                )
                Trainer(model=model, args=args, train_dataset=BinaryData(x_train, y_train)).train()
            model.save_pretrained(str(output), safe_serialization=True)
            tokenizer.save_pretrained(str(output))
        metrics = {
            "engine": engine,
            "labels": [category],
            "quality_gate_min_f1": min_f1,
            "split_sizes": {key: len(value[0]) for key, value in splits.items()},
            "base_model": "local-only",
            "continuation": parent_artifact is not None,
            "evaluation_history_known": bool((parent_metrics or {}).get("split_group_hashes"))
                and (parent_metrics or {}).get("evaluation_history_known", True) if parent_artifact else True,
            "training_device": device,
            "seed": seed,
            "batch_size": batch_size,
            "epochs": epochs if epochs is not None else (1 if engine == "setfit" else 2),
            "max_steps": max_steps if max_steps is not None else (120 if engine == "setfit" else 150),
        }
        from app.ml import group_hash
        from app.ml_split import split_history

        metrics["split_group_hashes"] = split_history(
            {name: [group_hash(text) for text in texts] for name, (texts, _) in splits.items()}, parent_metrics)
        metrics.update(advanced_metrics)
        thresholds = [0.3, 0.4, 0.5, 0.6, 0.7]
        vx, vy = splits["validation"]
        if engine == "rubert":
            val_scores = _scores(engine, model, vx, tokenizer)
        else:
            val_scores = _scores(engine, model, vx)
        ranked = []
        for cutoff in thresholds:
            p, r, f, _ = precision_recall_fscore_support(
                vy, val_scores >= cutoff, average="binary", zero_division=0
            )
            ranked.append((float(f), float(r), cutoff))
        if training_options is not None:
            from app.ml_training_options import select_threshold

            threshold = select_threshold(vy, val_scores, training_options)
        else:
            threshold = max(ranked)[2]
        metrics["threshold"] = threshold
        for split in ("validation", "test") if evaluate_test else ("validation",):
            texts, targets = splits[split]
            scores = val_scores if split == "validation" else _scores(engine, model, texts, tokenizer if engine == "rubert" else None)
            p, r, f, _ = precision_recall_fscore_support(
                targets, scores >= threshold, average="binary", zero_division=0
            )
            metrics[split] = {
                category: {
                    "precision": float(p),
                    "recall": float(r),
                    "f1": float(f),
                    "support": int(sum(targets)),
                }
            }
            if training_options is not None:
                from app.ml_training_options import binary_metrics

                metrics[split][category].update(binary_metrics(targets, scores, threshold))
            if prediction_sink is not None:
                prediction_sink(split, texts, targets, scores, threshold)
        if not evaluate_test:
            metrics["development_only"] = True
        eligible = evaluate_test and all(metrics[split][category]["f1"] >= min_f1 for split in ("validation", "test"))
        artifact = _bundle(output, engine, category)
        return artifact, metrics, eligible


def _extract_parent(artifact, engine, category, folder):
    """Extract a trusted database artifact with bounded size and strict paths."""
    import json

    if len(artifact) > MAX_ARTIFACT:
        raise ValueError("Модель превышает лимит")
    with zipfile.ZipFile(io.BytesIO(artifact)) as archive:
        entries = archive.infolist()
        if (len(entries) > 300 or len({item.filename for item in entries}) != len(entries)
                or sum(item.file_size for item in entries) > MAX_ARTIFACT):
            raise ValueError("Некорректный архив модели")
        for item in entries:
            name = item.filename
            if (name != "manifest.json" and not name.startswith("model/")) or ".." in Path(name).parts or "\\" in name:
                raise ValueError("Некорректный путь в архиве модели")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("engine") != engine or manifest.get("category") != category or manifest.get("format") != 1:
            raise ValueError("Артефакт не соответствует движку и категории исходной модели")
        for item in entries:
            if item.filename.startswith("model/") and not item.is_dir():
                target = folder / item.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(item) as source, target.open('wb') as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
    path = folder / "model"
    if not (path / "config.json").is_file():
        raise ValueError("В исходной модели отсутствует config.json")
    return str(path)


def _load_binary(artifact):
    import json

    _offline()
    # Keep extracted files alive with the cached model and reclaim them on
    # eviction or failed loading instead of leaking every model into /tmp.
    temporary = tempfile.TemporaryDirectory(prefix="mailfire-local-model-")
    folder = Path(temporary.name)
    with zipfile.ZipFile(io.BytesIO(artifact)) as z:
        entries = z.namelist()
        if len(entries) > 300 or any(
            not x.startswith(("model/", "manifest.json")) or ".." in Path(x).parts for x in entries
        ):
            raise ValueError("Некорректный архив модели")
        meta = json.loads(z.read("manifest.json"))
        if meta["engine"] not in {"setfit", "rubert"}:
            raise ValueError("Неизвестный движок модели")
        if sum(item.file_size for item in z.infolist()) > MAX_ARTIFACT:
            raise ValueError("Превышен суммарный лимит распаковки модели")
        for item in z.infolist():
            if item.file_size > MAX_ARTIFACT:
                raise ValueError("Превышен лимит размера модели")
            if item.filename.startswith("model/") and not item.is_dir():
                dest = folder / item.filename
                dest.parent.mkdir(parents=True, exist_ok=True)
                with z.open(item) as source, dest.open('wb') as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)
    path = str(folder / "model")
    if meta["engine"] == "setfit":
        from setfit import SetFitModel

        model = SetFitModel.from_pretrained(path, device="cpu", local_files_only=True)
        model._mailfire_temporary = temporary
        return meta, model, None
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    model = AutoModelForSequenceClassification.from_pretrained(path, local_files_only=True)
    from app.ml_message_windows import model_processing

    if meta.get("text_processing") != model_processing(model):
        raise ValueError("Artifact text processing metadata mismatch")
    model._mailfire_temporary = temporary
    return (
        meta,
        model,
        AutoTokenizer.from_pretrained(path, local_files_only=True),
    )


def infer_binary(artifact, text, category, threshold, *, options=None, subject=""):
    from app.model_cache import cache
    with cache.use(artifact, 'neural', _load_binary) as loaded:
        return _infer_loaded(loaded, text, category, threshold, options=options, subject=subject)


def _infer_loaded(loaded, text, category, threshold, *, options=None, subject=''):
    meta, model, tokenizer = loaded
    if meta["category"] != category:
        raise ValueError("Модель относится к другой категории")
    extra = {}
    if meta["engine"] == "rubert":
        from app.ml_message_windows import model_processing

        processing = model_processing(model)
        if processing is not None:
            if options is not None:
                raise ValueError("Profile model uses frozen message processing; context overrides are not allowed")
            extra["text_processing"] = processing
    if options is None:
        score = float(_scores(meta["engine"], model, [text], tokenizer)[0])
    else:
        from app.ml_context import predict
        score, chunks, limit = predict(model, tokenizer, meta['engine'], text, subject, options)
        extra = {'fragments': chunks, 'model_context_limit': limit, 'context_options': options}
    return {
        "category": category,
        "confidence": score,
        "threshold": threshold,
        "matched": score >= threshold,
        "uncertain": abs(score - threshold) < 0.1,
        **extra,
    }
