"""Explicit ONNX export/validation jobs and backend selection.

Only a reviewed, content-addressed artifact can be selected. Source models,
category identities, thresholds and existing training remain unchanged.
"""
import hashlib
import json
import math
import time
from uuid import uuid4

from django.db import transaction
from django.db.models import Q

from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.models import Audit, CategoryRule, InferenceArtifact, MLDataset, MLModel, TrainingExample
from records.model_artifacts import register

SUPPORTED = {"rubert", "rubert-multitask", "setfit"}
BACKEND = "onnx-fp32"
MAX_EXAMPLES_PER_CLASS = 32
MIN_EXAMPLES_PER_CLASS = 6
SCORE_TOLERANCE = 0.0001


def validation_rows(model, dataset):
    from app.ml import group_hash
    from app.semantic_text import prepare

    history = model.metrics.get("split_group_hashes", {})
    train_hashes = set(history.get("train", ())) | set(history.get("validation", ()))
    test_hashes = set(history.get("test", ()))
    if str(model.dataset_id) == str(dataset) and not test_hashes:
        raise ValueError("Для проверки ONNX требуется отдельная выборка или известное разбиение test.")
    rows = TrainingExample.objects.filter(dataset_id=dataset, approved=True).order_by("pk")
    if not MLDataset.objects.filter(pk=dataset).exists():
        raise ValueError("Выберите существующую контрольную выборку.")
    groups, candidates = {}, {0: [], 1: []}
    for index, row in enumerate(rows.values("text", "labels")[:10001].iterator(chunk_size=16)):
        if index >= 10000:
            raise ValueError("Контрольная выборка превышает 10000 примеров.")
        key = group_hash(row["text"])
        if key in train_hashes or (str(model.dataset_id) == str(dataset) and key not in test_hashes):
            continue
        label = int(model.category_id in row["labels"])
        if key in groups:
            if groups[key] != label:
                raise ValueError("Противоречивые метки контрольной выборки.")
            continue
        groups[key] = label
        chosen = candidates[label]
        if len(chosen) >= MAX_EXAMPLES_PER_CLASS and key >= chosen[-1][0]:
            continue
        if len(row["text"]) > 250000:
            raise ValueError("Контрольный текст превышает лимит анализа.")
        text = str(prepare(row["text"]))
        if not text.strip():
            continue
        chosen.append((key, text, label))
        chosen.sort(key=lambda item: item[0])
        del chosen[MAX_EXAMPLES_PER_CLASS:]
    result = []
    for label in (0, 1):
        chosen = candidates[label]
        if len(chosen) < MIN_EXAMPLES_PER_CLASS:
            raise ValueError("Для проверки ONNX требуется не менее 6 положительных и 6 отрицательных примеров.")
        result.extend(chosen)
    return result


def digest_rows(rows):
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def rule_options(model):
    rows = CategoryRule.objects.filter(kind="ml", enabled=True).filter(
        Q(config__model_sha256=model.artifact_sha256) | Q(category_id=model.category_id)
    ).order_by("pk").values_list("config", flat=True)
    options = [{"context": None, "threshold": float(model.metrics["threshold"]), "dual": None}]
    for config in rows:
        binding = config.get("model_sha256")
        if binding and binding != model.artifact_sha256:
            continue
        cutoff = float(model.metrics["threshold"]) if config.get("model_thresholds", "min_confidence" not in config) else float(config.get("min_confidence", .7))
        context = config.get("context") if binding else None
        dual = cutoff if binding and config.get("dual_threshold") else None
        options.append({"context": context, "threshold": cutoff, "dual": dual})
    if model.engine in {"rubert", "setfit"}:
        options.append({"context": {"text_mode": "windows", "context_size": 512, "overlap": .25},
                        "threshold": float(model.metrics["threshold"]), "dual": None})
    unique = {json.dumps(item, sort_keys=True): item for item in options}
    if len(unique) > 24:
        raise ValueError("Слишком много различных конфигураций правил для одного контрольного прогона.")
    return list(unique.values())


def _metrics(expected, observed):
    from sklearn.metrics import precision_recall_fscore_support

    p, r, f, _ = precision_recall_fscore_support(expected, observed, average="binary", zero_division=0)
    return {"precision": float(p), "recall": float(r), "f1": float(f),
            "false_positive": sum(a == 0 and b == 1 for a, b in zip(expected, observed)),
            "false_negative": sum(a == 1 and b == 0 for a, b in zip(expected, observed))}


def _predict(loaded, text, category, base_threshold, spec):
    from app.ml_engines import _infer_loaded

    def classify(part):
        subject = "Контрольный пример" if (spec["context"] or {}).get("include_subject") else ""
        return _infer_loaded(loaded, part, category, base_threshold, options=spec["context"], subject=subject)

    result = classify(text)
    if spec["dual"] is not None:
        from app.ml_dual import confirm
        result = confirm(text, result, base_threshold, spec["dual"], classify)
    elif result.get("coverage") != "incomplete":
        result["matched"] = result["confidence"] >= spec["threshold"]
    return result


def compare(source, target, rows, model, options):
    """Check all selected configurations, complete evidence and unchanged cutoffs."""
    labels, original, optimized = [], [], []
    original_seconds = optimized_seconds = max_delta = 0.
    disagreements = 0
    base_threshold = float(model.metrics["threshold"])
    if not math.isfinite(base_threshold) or not 0 <= base_threshold <= 1:
        raise ValueError("Invalid source threshold")
    for _, text, label in rows:
        for index, spec in enumerate(options):
            started = time.monotonic()
            a = _predict(source, text, model.category_id, base_threshold, spec)
            original_seconds += time.monotonic() - started
            started = time.monotonic()
            b = _predict(target, text, model.category_id, base_threshold, spec)
            optimized_seconds += time.monotonic() - started
            delta = abs(a["confidence"] - b["confidence"])
            max_delta = max(max_delta, delta)
            if (not math.isfinite(delta) or delta > SCORE_TOLERANCE or
                    a.get("matched") != b.get("matched") or
                    a.get("coverage") == "incomplete" or b.get("coverage") == "incomplete" or
                    a.get("threat_spans", []) != b.get("threat_spans", []) or
                    [(p["start"], p["end"]) for p in a.get("fragments", [])] !=
                    [(p["start"], p["end"]) for p in b.get("fragments", [])]):
                disagreements += 1
            if index == 0:
                labels.append(label)
                original.append(int(bool(a["matched"])))
                optimized.append(int(bool(b["matched"])))
    before, after = _metrics(labels, original), _metrics(labels, optimized)
    min_f1 = float(model.metrics.get("quality_gate_min_f1", 0))
    return {"passed": disagreements == 0 and after["f1"] >= min_f1
            and after["recall"] >= before["recall"] and after["precision"] >= before["precision"],
            "examples": len(rows), "configurations": len(options), "disagreements": disagreements,
            "max_score_delta": max_delta, "pytorch": before, "onnx": after,
            "pytorch_seconds": original_seconds, "onnx_seconds": optimized_seconds,
            "quality_gate_min_f1": min_f1}


@transaction.atomic
def queue_export(actor, model_id, dataset_id):
    model = MLModel.objects.select_for_update().defer("artifact").get(pk=model_id)
    if model.engine not in SUPPORTED or model.metrics.get("smoke_only") or not model.category_id:
        raise ValueError("Эта модель не поддерживает ONNX FP32.")
    if not dataset_id or not MLDataset.objects.filter(pk=dataset_id).exists():
        raise ValueError("Выберите контрольную выборку.")
    if WorkItem.objects.filter(kind="models.onnx_export", payload__model_id=model_id,
                               status__in=["PENDING", "RUNNING"]).exists():
        raise ValueError("Экспорт этой модели уже выполняется.")
    # Do not silently replace an active variant during a new validation.
    if (model.inference_config or {}).get("backend") == BACKEND:
        raise ValueError("Перед повторным экспортом выберите PyTorch.")
    job = enqueue("models.onnx_export", {"model_id": model.pk, "source_sha256": model.artifact_sha256,
                  "dataset_id": dataset_id, "actor": str(actor.pk)}, "onnx-export:" + uuid4().hex,
                  max_attempts=1)
    Audit.objects.create(actor=actor.pk, action="model_onnx_export_requested", target=model.pk,
                         details={"job": str(job.pk), "dataset_id": dataset_id})
    return job


def run_export(job):
    from identity.models import User
    from app.ml_engines import _load_binary
    from app.onnx_fp32 import export_loaded, load_bundle

    actor = User.objects.get(pk=job.payload["actor"])
    if not actor.is_active or not actor.has_perm("identity.administer") or not actor.has_perm("identity.view_originals"):
        raise ValueError("Export authorization revoked")
    model = MLModel.objects.get(pk=job.payload["model_id"])
    if (model.engine not in SUPPORTED or model.metrics.get("smoke_only") or
            model.artifact_sha256 != job.payload["source_sha256"]):
        raise ValueError("Source model changed")
    raw = bytes(model.artifact)
    if hashlib.sha256(raw).hexdigest() != model.artifact_sha256:
        raise ValueError("Source artifact checksum mismatch")
    rows = validation_rows(model, job.payload["dataset_id"])
    options = rule_options(model)
    source = _load_binary(raw)
    del raw
    started = time.monotonic()
    artifact = export_loaded(source, model.artifact_sha256)
    export_seconds = time.monotonic() - started
    target = load_bundle(artifact, model.artifact_sha256, model.engine)
    report = compare(source, target, rows, model, options)
    report.update(dataset_id=job.payload["dataset_id"], dataset_sha256=digest_rows(rows),
                  rule_options_sha256=digest_rows(options), export_seconds=export_seconds,
                  source_threshold=float(model.metrics["threshold"]))
    with transaction.atomic():
        locked_current(job.pk, job.token)
        current = MLModel.objects.select_for_update().defer("artifact").get(pk=model.pk)
        if (current.artifact_sha256 != model.artifact_sha256 or
                current.metrics.get("threshold") != model.metrics.get("threshold") or
                digest_rows(rule_options(current)) != report["rule_options_sha256"] or
                digest_rows(validation_rows(current, job.payload["dataset_id"])) != report["dataset_sha256"] or
                (current.inference_config or {}).get("backend") == BACKEND):
            raise ValueError("Source or validation configuration changed during export")
        variant = {"source_sha256": current.artifact_sha256, "validation": report}
        if report["passed"]:
            sha, size = register(artifact)
            variant.update(sha256=sha, size=size)
        current.inference_config = {"backend": "pytorch", "onnx": variant}
        current.save(update_fields=["inference_config"])
        Audit.objects.create(actor=actor.pk, action="model_onnx_export_finished", target=model.pk,
                             details={"job": str(job.pk), "passed": report["passed"]})
        finish(job.pk, job.token, {"model_id": model.pk, "validation": report})


@transaction.atomic
def select_backend(actor, model_id, backend):
    from app.onnx_fp32 import reference

    model = MLModel.objects.select_for_update().defer("artifact").get(pk=model_id)
    if model.engine not in SUPPORTED or model.metrics.get("smoke_only") or backend not in {"pytorch", BACKEND}:
        raise ValueError("Неизвестный или неподдерживаемый движок.")
    config = {**(model.inference_config or {}), "backend": backend}
    if backend == BACKEND:
        try:
            ref = reference(config, model.artifact_sha256)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("Сначала выполните экспорт ONNX и проверку качества.") from exc
        validation = config["onnx"]["validation"]
        if (validation.get("source_threshold") != model.metrics.get("threshold") or
                validation.get("rule_options_sha256") != digest_rows(rule_options(model))):
            raise ValueError("Настройки модели или правил изменились. Повторите проверку ONNX.")
        if not InferenceArtifact.objects.filter(pk=ref.sha256).exists():
            raise ValueError("Артефакт ONNX отсутствует.")
    model.inference_config = config
    model.save(update_fields=["inference_config"])
    Audit.objects.create(actor=actor.pk, action="model_inference_backend", target=model.pk,
                         details={"backend": backend, "source_sha256": model.artifact_sha256})
