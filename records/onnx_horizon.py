"""Validate the existing pinned Horizon FP32 file on the neural worker."""
import math
import time
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

from django.db import transaction

from pipeline.models import WorkItem
from pipeline.services import enqueue, finish, locked_current
from records.models import Audit, CategoryRule, MLDataset, Setting
from records.onnx_models import SCORE_TOLERANCE, _metrics, digest_rows, validation_rows


def configurations():
    from app.horizon import fingerprint

    rows = list(CategoryRule.objects.filter(kind="horizon", enabled=True, category__active=True)
                .order_by("pk"))
    return rows, {row.pk: fingerprint(row.config) for row in rows}


@transaction.atomic
def queue_validation(actor, dataset_id):
    if not dataset_id or not MLDataset.objects.filter(pk=dataset_id).exists():
        raise ValueError("Выберите контрольную выборку Horizon.")
    row, _ = Setting.objects.select_for_update().get_or_create(pk="horizon_detection", defaults={"value": {}})
    if row.value.get("backend") == "onnx-fp32":
        raise ValueError("Перед повторной проверкой Horizon выберите PyTorch.")
    if WorkItem.objects.filter(kind="models.horizon_onnx_validate",
                               status__in=["PENDING", "RUNNING"]).exists():
        raise ValueError("Проверка Horizon уже выполняется.")
    job = enqueue("models.horizon_onnx_validate", {"dataset_id": dataset_id, "actor": str(actor.pk)},
                  "horizon-onnx-validation:" + uuid4().hex, max_attempts=1)
    Audit.objects.create(actor=actor.pk, action="horizon_onnx_validation_requested", target=str(job.pk),
                         details={"dataset_id": dataset_id})
    return job


def samples(rules, dataset):
    # Reuse the reviewed examples and balanced deterministic grouping. The
    # large shared Horizon checkpoint has no local supervised training split.
    by_category = {}
    for rule in rules:
        if rule.category_id not in by_category:
            dummy = SimpleNamespace(category_id=rule.category_id, dataset_id=None, metrics={})
            rows = validation_rows(dummy, dataset)
            by_category[rule.category_id] = [row for label in (0, 1)
                                            for row in [r for r in rows if r[2] == label][:6]]
    return by_category


def run_validation(job):
    from app.horizon import analyze_document, encoder, onnx_encoder, onnx_identity, score_pairs
    from identity.models import User

    actor = User.objects.get(pk=job.payload["actor"])
    if not actor.is_active or not actor.has_perm("identity.administer") or not actor.has_perm("identity.view_originals"):
        raise ValueError("Horizon validation authorization revoked")
    rules, rule_hashes = configurations()
    if not rules:
        raise ValueError("No enabled Horizon rules to validate")
    if len(rules) > 24:
        raise ValueError("Too many Horizon rules for a bounded validation job")
    rows = samples(rules, job.payload["dataset_id"])
    data_hash = digest_rows(rows)
    source, _ = onnx_identity()
    validation = {"passed": True, "source_sha256": source}

    def predict(backend):
        predictions = {}
        started = time.monotonic()
        for rule in rules:
            values = []
            for _, text, label in rows[rule.category_id]:
                output, errors = analyze_document(text, [rule], scorer=partial(
                    score_pairs, device="cpu", backend=backend, validation=validation))
                if errors or rule.pk not in output:
                    raise ValueError("Incomplete Horizon validation inference")
                values.append((label, output[rule.pk]))
            predictions[rule.pk] = values
        return predictions, time.monotonic() - started

    # Never keep both 1.23 GB models resident just to compare them.
    try:
        baseline, baseline_seconds = predict("pytorch")
        encoder.cache_clear()
        import gc
        gc.collect()
        optimized, optimized_seconds = predict("onnx-fp32")
    finally:
        encoder.cache_clear()
        onnx_encoder.cache_clear()
    reports = {}
    for rule in rules:
        a, b = baseline[rule.pk], optimized[rule.pk]
        max_delta = 0.
        disagreements = 0
        for (_, before), (_, after) in zip(a, b):
            delta = abs(before["confidence"] - after["confidence"])
            max_delta = max(max_delta, delta)
            if (not math.isfinite(delta) or delta > SCORE_TOLERANCE or
                    before["matched"] != after["matched"] or
                    (before["start"], before["end"]) != (after["start"], after["end"])):
                disagreements += 1
        before_metrics = _metrics([label for label, _ in a], [p["matched"] for _, p in a])
        after_metrics = _metrics([label for label, _ in b], [p["matched"] for _, p in b])
        reports[rule.pk] = {"examples": len(a), "disagreements": disagreements,
                            "max_score_delta": max_delta, "pytorch": before_metrics, "onnx": after_metrics}
    report = {"passed": all(item["disagreements"] == 0 for item in reports.values()),
              "source_sha256": source, "dataset_id": job.payload["dataset_id"],
              "dataset_sha256": data_hash, "rule_hashes": rule_hashes, "rules": reports,
              "pytorch_seconds": baseline_seconds, "onnx_seconds": optimized_seconds}
    with transaction.atomic():
        locked_current(job.pk, job.token)
        row = Setting.objects.select_for_update().get(pk="horizon_detection")
        current_rules, current_hashes = configurations()
        if (row.value.get("backend") == "onnx-fp32" or current_hashes != rule_hashes or
                digest_rows(samples(current_rules, job.payload["dataset_id"])) != data_hash):
            raise ValueError("Horizon validation configuration changed")
        row.value = {**row.value, "onnx_validation": report}
        row.save(update_fields=["value"])
        Audit.objects.create(actor=actor.pk, action="horizon_onnx_validated", target=str(job.pk),
                             details={"passed": report["passed"]})
        finish(job.pk, job.token, {"validation": report})


def validate_selection(device, backend, current):
    if backend not in {"pytorch", "onnx-fp32"}:
        raise ValueError("Неизвестный движок Horizon.")
    if backend == "onnx-fp32":
        report = current.get("onnx_validation", {})
        _, hashes = configurations()
        if device != "cpu":
            raise ValueError("ONNX Runtime FP32 для Horizon поддерживает CPU.")
        if not report.get("passed") or report.get("rule_hashes") != hashes:
            raise ValueError("Сначала выполните проверку ONNX для текущих правил Horizon.")
