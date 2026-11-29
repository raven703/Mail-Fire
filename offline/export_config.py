"""One repeatable-read READ ONLY snapshot. Never save any source-side object."""
import hashlib
import json
import re

from django.core import serializers
from django.db import connection, transaction
from records.models import Category, CategoryRule, Policy, Setting, MLModel

ALLOWED = {"detectors", "normalizer", "semantic_detection", "horizon_detection",
           "ocr", "retention", "performance_deployment", "dlp_rulepack"}


def sanitize(value):
    if isinstance(value, dict):
        return {k: sanitize(v) for k, v in value.items()
                if not re.search(r"password|secret|token|credential|api.?key|history|backup|user", k, re.I)}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str) and (value.startswith(("/", "~")) or "://" in value):
        raise RuntimeError("Nonportable path/endpoint in approved setting")
    return value


with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute("SHOW transaction_read_only")
        if cursor.fetchone()[0] != "on":
            raise RuntimeError("Database transaction is not read-only")
    if Category.objects.filter(reference_id__isnull=False).exists():
        raise RuntimeError("Reference-backed category requires document export, prohibited here")
    rules = list(CategoryRule.objects.all())
    objects = list(Category.objects.all()) + rules + list(Policy.objects.filter(archived=False))
    for setting in Setting.objects.filter(key__in=ALLOWED):
        setting.value = sanitize(setting.value)
        objects.append(setting)
    selected = {r.config["model_sha256"] for r in rules
                if r.kind == "ml" and r.config.get("model_sha256")}
    models, found = [], set()
    for model in MLModel.objects.defer("artifact").all().order_by("pk"):
        with connection.cursor() as cursor:
            cursor.execute("SELECT encode(sha256(artifact), 'hex'), octet_length(artifact) FROM ml_models WHERE id = %s", [model.pk])
            digest, size = cursor.fetchone()
        if not model.active and digest not in selected:
            continue
        if not model.eligible:
            raise RuntimeError("Selected model is ineligible: " + str(model.pk))
        if model.engine not in {"rubert", "setfit", "tfidf"}:
            raise RuntimeError("Unsupported model engine: " + model.engine)
        # Transfer binary data separately in bounded chunks: web has a 512 MiB cap.
        model.artifact = b""
        model.dataset_id = None
        model.metrics = {k: v for k, v in model.metrics.items() if k == "threshold"}
        model.name = "Offline inference " + model.engine + " " + digest[:12]
        objects.append(model)
        models.append({"id": model.pk, "engine": model.engine, "sha256": digest,
                       "size": size, "storage": "database-artifact"})
        found.add(digest)
    if selected - found:
        raise RuntimeError("Missing selected model hashes: " + ", ".join(sorted(selected - found)))
    fixture = json.loads(serializers.serialize("json", objects))
    detectors = next((obj for obj in fixture if obj["model"] == "records.setting" and obj["pk"] == "detectors"), None)
    if detectors is None:
        detectors = {"model": "records.setting", "pk": "detectors", "fields": {"value": {}}}
        fixture.append(detectors)
    detectors["fields"]["value"].update(horizon=False, semantic=False)
    print(json.dumps({"fixture": fixture,
                      "models": models, "transaction_read_only": True}))