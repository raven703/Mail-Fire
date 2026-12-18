"""Explicit ONNX export/validation jobs and backend selection.

Only a reviewed, content-addressed artifact can be selected. Source models,
category identities, thresholds and existing training remain unchanged.
"""
import hashlib
import json
import math
import time
from uuid import uuid4

from django.db import connection, transaction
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
# Only these explicit source coverage refusals are nonfatal in a backend
# comparison. Do not suppress arbitrary ValueErrors or ONNX-only failures.
MULTITASK_COVERAGE_ERRORS = frozenset({
    "Incomplete multi-task analysis: window limit exceeded",
    "Incomplete multi-task analysis: text limit exceeded",
})


def export_error_detail(exc, frames):
    """Persist known safe causes; never expose text from validation examples."""
    safe = {
        'Custom ONNX domains are not supported',
        'Dual thresholds require rubert-multitask',
        'Export authorization revoked',
        'External ONNX tensor files are forbidden',
        'Incomplete multi-task analysis: text limit exceeded',
        'Incomplete multi-task analysis: window limit exceeded',
        'Invalid ONNX archive contents',
        'Invalid ONNX artifact identity or size',
        'Invalid ONNX model context limit',
        'Invalid ONNX thread budget',
        'Invalid SetFit binary head',
        'Invalid SetFit head dtype',
        'Invalid SetFit head shape',
        'Invalid dual thresholds',
        'Invalid source threshold',
        'Missing ONNX graph input',
        'Missing model token IDs',
        'Multi-task processing is fixed by artifact metadata',
        'Nonfinite multi-task logits',
        'Nonfinite multi-task score',
        'Nonfinite or invalid classifier output',
        'Nonfinite or non-FP32 ONNX output',
        'Nonstandard or quantized ONNX graph',
        'ONNX archive exceeds limits',
        'ONNX bundle exceeds artifact size limit',
        'ONNX classifier smoke failed',
        'ONNX graph did not produce finite FP32 outputs of the expected shape',
        'ONNX graph exceeds artifact size limit',
        'ONNX graph signature mismatch',
        'ONNX manifest exceeds limit',
        'ONNX numerical smoke comparison failed',
        'ONNX output count mismatch',
        'ONNX requires a local fast tokenizer',
        'ONNX source or format mismatch',
        'ONNX variant is unavailable or not validated',
        'Only FP32 floating point weights are supported',
        'Only frozen standard ONNX inference graphs are supported',
        'SetFit default prompts are not supported',
        'Source artifact checksum mismatch',
        'Source model changed',
        'Source or validation configuration changed during export',
        'Sparse ONNX attributes are not supported',
        'Sparse initializers are not supported',
        'Unexpected ONNX input type',
        'Unexpected ONNX output type',
        'Unexpected ONNX tokenizer inputs',
        'Unknown inference backend',
        'Unsupported ONNX model architecture',
        'Unsupported SetFit classification head',
        'Unsupported tokenizer file',
        'Модель относится к другой категории',
    }
    location = f" ({frames[-1].name}:{frames[-1].lineno})" if frames else ""
    if isinstance(exc, ValueError) and str(exc) in safe:
        return f"{type(exc).__name__}: {exc}{location}"
    return f"{type(exc).__name__}{location}"


def validation_rows(model, dataset=None):
    """Automatic, bounded comparison sample; training rows are allowed.

    Do not describe this sample as independent evaluation. Keep optional
    dataset parameter only for old already queued jobs.
    """
    from app.ml import group_hash
    from app.semantic_text import prepare

    rows = TrainingExample.objects.filter(approved=True)
    if dataset and MLDataset.objects.filter(pk=dataset).exists():
        rows = rows.filter(dataset_id=dataset)
    groups, candidates = {}, {0: {}, 1: {}}
    conflicts = set()
    for label in (1, 0):
        pool = rows.filter(labels__contains=[model.category_id]) if label else rows.exclude(labels__contains=[model.category_id])
        for row in pool.order_by("pk").values("text", "labels")[:10000].iterator(chunk_size=16):
            if len(candidates[label]) >= MAX_EXAMPLES_PER_CLASS:
                break
            if len(row["text"]) > 250000:
                continue
            key = group_hash(row["text"])
            if key in conflicts:
                continue
            if key in groups:
                if groups[key] != label:
                    conflicts.add(key)
                    candidates[groups[key]].pop(key, None)
                continue
            text = str(prepare(row["text"]))
            if not text.strip():
                continue
            groups[key] = label
            candidates[label][key] = (key, text, label)
    return [row for label in (0, 1) for _, row in sorted(candidates[label].items())]


def sample_warnings(rows):
    positives = sum(row[2] == 1 for row in rows)
    negatives = len(rows) - positives
    warnings = []
    if not rows:
        warnings.append("Нет утверждённых примеров: сравнение на размеченных данных не выполнено.")
    elif min(positives, negatives) < MIN_EXAMPLES_PER_CLASS:
        warnings.append(f"Мало примеров: положительных {positives}, отрицательных {negatives}.")
    return warnings


def technically_ready(report):
    """Legacy successful reports remain valid; new reports separate smoke and comparison."""
    return isinstance(report, dict) and (report.get("technical_passed") is True
        or ("technical_passed" not in report and report.get("passed") is True))


def selection_warnings(model):
    report = (model.inference_config or {}).get("onnx", {}).get("validation", {})
    warnings = list(report.get("warnings", []))
    if technically_ready(report) and (report.get("source_threshold") != model.metrics.get("threshold")
            or report.get("rule_options_sha256") != digest_rows(rule_options(model))):
        warnings.append("Пороги или правила изменились после сравнения. Отчёт относится к прежней конфигурации.")
    return warnings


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
    disagreements = skipped_comparisons = skipped_examples = 0
    base_threshold = float(model.metrics["threshold"])
    if not math.isfinite(base_threshold) or not 0 <= base_threshold <= 1:
        raise ValueError("Invalid source threshold")
    for _, text, label in rows:
        skipped = False
        for index, spec in enumerate(options):
            started = time.monotonic()
            try:
                a = _predict(source, text, model.category_id, base_threshold, spec)
            except ValueError as exc:
                if model.engine != "rubert-multitask" or str(exc) not in MULTITASK_COVERAGE_ERRORS:
                    raise
                skipped = True
                skipped_comparisons += 1
                # A baseline refusal applies to the whole example, including
                # rule-specific comparisons (all use fixed artifact windows).
                if index == 0:
                    skipped_comparisons += len(options) - 1
                    break
                continue
            finally:
                original_seconds += time.monotonic() - started
            started = time.monotonic()
            b = _predict(target, text, model.category_id, base_threshold, spec)
            optimized_seconds += time.monotonic() - started
            if not all(math.isfinite(p["confidence"]) and 0 <= p["confidence"] <= 1 for p in (a, b)):
                raise ValueError("Nonfinite or invalid classifier output")
            delta = abs(a["confidence"] - b["confidence"])
            max_delta = max(max_delta, delta)
            if (not math.isfinite(delta) or delta > SCORE_TOLERANCE or
                    a.get("matched") != b.get("matched") or
                    a.get("coverage") == "incomplete" or b.get("coverage") == "incomplete" or
                    a.get("threat_spans", []) != b.get("threat_spans", []) or
                    [(p["start"], p["end"]) for p in a.get("fragments", [])] !=
                    [(p["start"], p["end"]) for p in b.get("fragments", [])]):
                disagreements += 1
            if index == 0 and a.get("coverage") != "incomplete" and b.get("coverage") != "incomplete":
                labels.append(label)
                original.append(int(bool(a["matched"])))
                optimized.append(int(bool(b["matched"])))
        skipped_examples += int(skipped)
    before, after = (_metrics(labels, original), _metrics(labels, optimized)) if labels else (None, None)
    min_f1 = float(model.metrics.get("quality_gate_min_f1", 0))
    return {"passed": bool(labels) and disagreements == 0 and skipped_comparisons == 0,
            "metrics_basis": "automatic_comparison_not_independent",
            "examples": len(labels), "selected_examples": len(rows),
            "positive": sum(labels), "negative": len(labels) - sum(labels),
            "skipped_examples": skipped_examples, "skipped_comparisons": skipped_comparisons,
            "configurations": len(options), "disagreements": disagreements,
            "max_score_delta": max_delta, "pytorch": before, "onnx": after,
            "pytorch_seconds": original_seconds, "onnx_seconds": optimized_seconds,
            "quality_gate_min_f1": min_f1}


@transaction.atomic
def queue_export(actor, model_id, dataset_id=None):
    model = MLModel.objects.select_for_update().defer("artifact").get(pk=model_id)
    if model.engine not in SUPPORTED or model.metrics.get("smoke_only") or not model.category_id:
        raise ValueError("Эта модель не поддерживает ONNX FP32.")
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
    rows = validation_rows(model, job.payload.get("dataset_id"))
    all_options = rule_options(model)
    options = all_options[:24]
    warnings = sample_warnings(rows)
    if len(all_options) > len(options):
        warnings.append("Сравнены первые 24 конфигурации правил; остальные не проверялись.")
    source = _load_binary(raw)
    del raw
    started = time.monotonic()
    smoke = {}
    artifact = export_loaded(source, model.artifact_sha256, smoke_report=smoke)
    export_seconds = time.monotonic() - started
    target = load_bundle(artifact, model.artifact_sha256, model.engine)
    # Exercise the actual classifier adapter even with no approved examples.
    baseline = options[0]
    probe = _predict(target, "Технический тест инференса модели.", model.category_id,
                     float(model.metrics["threshold"]), baseline)
    if not math.isfinite(probe["confidence"]) or not 0 <= probe["confidence"] <= 1 or probe.get("coverage") == "incomplete":
        raise ValueError("ONNX classifier smoke failed")
    report = compare(source, target, rows, model, options)
    if report["pytorch"] is not None and report["onnx"] is not None and any(
            report["onnx"][key] < report["pytorch"][key] for key in ("precision", "recall", "f1")):
        warnings.append("На автоматически подобранных примерах метрики ONNX ниже метрик PyTorch.")
    if report["skipped_examples"]:
        warnings.append(
            f"Пропущено примеров из-за лимита покрытия PyTorch: {report['skipped_examples']} "
            f"(сравнений: {report['skipped_comparisons']}). "
            f"Сравнено: {report['examples']} из {report['selected_examples']}."
        )
        if not report["examples"]:
            warnings.append("Нет примеров, полностью проверенных обеими моделями.")
        elif min(report["positive"], report["negative"]) < MIN_EXAMPLES_PER_CLASS:
            warnings.append(f"После исключений мало примеров: положительных {report['positive']}, "
                            f"отрицательных {report['negative']}.")
    if report["disagreements"]:
        warnings.append(f"Расхождения или неполные оценки PyTorch и ONNX: {report['disagreements']}.")
    if not smoke.get("numerically_close", False):
        warnings.append("Численное расхождение при техническом экспорте.")
    report.update(technical_passed=True, warnings=warnings, smoke=smoke,
                  dataset_id=job.payload.get("dataset_id"), dataset_sha256=digest_rows(rows),
                  rule_options_sha256=digest_rows(all_options), export_seconds=export_seconds,
                  source_threshold=float(model.metrics["threshold"]))
    with transaction.atomic():
        locked_current(job.pk, job.token)
        current = MLModel.objects.select_for_update().defer("artifact").get(pk=model.pk)
        if (current.artifact_sha256 != model.artifact_sha256 or
                current.metrics.get("threshold") != model.metrics.get("threshold") or
                digest_rows(rule_options(current)) != report["rule_options_sha256"] or
                (current.inference_config or {}).get("backend") == BACKEND):
            raise ValueError("Source or validation configuration changed during export")
        variant = {"source_sha256": current.artifact_sha256, "validation": report}
        sha, size = register(artifact)
        variant.update(sha256=sha, size=size)
        current.inference_config = {"backend": "pytorch", "onnx": variant}
        current.save(update_fields=["inference_config"])
        Audit.objects.create(actor=actor.pk, action="model_onnx_export_finished", target=model.pk,
                             details={"job": str(job.pk), "passed": report["passed"]})
        finish(job.pk, job.token, {"model_id": model.pk, "validation": report})


@transaction.atomic
def select_backend(actor, model_id, backend, *, acknowledge=False):
    from app.onnx_fp32 import reference

    model = MLModel.objects.select_for_update().defer("artifact").get(pk=model_id)
    if model.engine not in SUPPORTED or model.metrics.get("smoke_only") or backend not in {"pytorch", BACKEND}:
        raise ValueError("Неизвестный или неподдерживаемый движок.")
    config = {**(model.inference_config or {}), "backend": backend}
    if backend == BACKEND:
        try:
            ref = reference(config, model.artifact_sha256)
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError("Сначала выполните экспорт ONNX и техническую проверку.") from exc
        warnings = selection_warnings(model)
        if warnings and (model.inference_config or {}).get("backend") != BACKEND and not acknowledge:
            raise ValueError("Подтвердите переключение ONNX с предупреждениями.")
        # Verify the stored bytes, not just the presence of the content-addressed
        # row. Read bounded chunks so switching does not load a large graph in web.
        with connection.cursor() as cursor:
            cursor.execute("SELECT octet_length(data) FROM inference_artifacts WHERE sha256 = %s FOR SHARE", [ref.sha256])
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Артефакт ONNX отсутствует.")
            if row[0] != ref.size:
                raise ValueError("Размер артефакта ONNX не совпадает.")
            checksum = hashlib.sha256()
            for offset in range(1, ref.size + 1, 1024 * 1024):
                cursor.execute("SELECT substring(data FROM %s FOR %s) FROM inference_artifacts WHERE sha256 = %s",
                               [offset, 1024 * 1024, ref.sha256])
                checksum.update(cursor.fetchone()[0])
            if checksum.hexdigest() != ref.sha256:
                raise ValueError("Контрольная сумма артефакта ONNX не совпадает.")
    model.inference_config = config
    model.save(update_fields=["inference_config"])
    Audit.objects.create(actor=actor.pk, action="model_inference_backend", target=model.pk,
                         details={"backend": backend, "source_sha256": model.artifact_sha256,
                                  "warnings_acknowledged": bool(acknowledge)})
