"""Shared trusted import service; no training or activation paths."""
import hashlib
import json
import zipfile
from types import SimpleNamespace

from django.db import transaction

from app.ml_runtime import infer_models
from app.trainer_package import MAX_FILE, MAX_MANIFEST, check_versions, inspect_package, validate_model
from records.models import Category, MLModel


def check_categories(meta, *, check_runtime=True):
    labels = set(meta["categories"])
    missing = labels - set(Category.objects.filter(pk__in=labels).values_list("pk", flat=True))
    if missing:
        raise ValueError(f"Create categories first: {sorted(missing)}")
    if check_runtime:
        check_versions(meta)


def preview(source, *, check_runtime=True):
    manifest = inspect_package(source)
    for meta in manifest["models"]:
        check_categories(meta, check_runtime=check_runtime)
    return manifest


def import_models(source, selected=None, *, trusted=False, commit=False, name="MICE Trainer import", idempotent=False):
    if not trusted:
        raise ValueError("Explicit trust confirmation is required before deserialization")
    if hasattr(source, "is_dir") and source.is_dir():
        if (source / "training.json").stat().st_size > MAX_MANIFEST:
            raise ValueError("Metadata too large")
        meta = json.loads((source / "training.json").read_text())
        if meta.get("format", 1) != 1:
            raise ValueError("Unsupported model format")
        filename = "model.pkl" if meta["engine"] == "tfidf" else "model.zip"
        if meta["artifact"] != filename:
            raise ValueError("Invalid artifact filename")
        if (source / filename).stat().st_size > MAX_FILE:
            raise ValueError("Artifact too large")
        raw = (source / filename).read_bytes()
        if hashlib.sha256(raw).hexdigest() != meta["artifact_sha256"]:
            raise ValueError("Artifact digest mismatch")
        # Trainer C2 development exports identify the category at top level,
        # unlike older binary exports which repeat it in metrics.labels.
        if meta['engine'] == 'rubert-multitask' and 'labels' not in meta['metrics']:
            meta['metrics']['labels'] = [meta['category_id']]
        meta.update(categories=meta["metrics"]["labels"],
                    thresholds=meta["metrics"].get("thresholds", [meta["metrics"].get("threshold")]))
        validate_model(meta)
        check_categories(meta)
        entries = [(meta, raw)]
    else:
        manifest = preview(source)
        available = {m["id"] for m in manifest["models"]}
        selected = available if selected is None else set(selected)
        if not selected or selected - available:
            raise ValueError("Select valid models")
        if hasattr(source, "seek"):
            source.seek(0)
        with zipfile.ZipFile(source) as archive:
            entries = [(m, archive.read(m["artifact"])) for m in manifest["models"] if m["id"] in selected]
    if idempotent:
        installed = {}
        for row in MLModel.objects.defer('artifact').iterator(chunk_size=100):
            installed.setdefault(row.artifact_sha256, []).append(row)
        pending = []
        for meta, raw in entries:
            existing = installed.get(hashlib.sha256(raw).hexdigest(), [])
            if existing:
                if not any(row.eligible == meta['eligible'] and row.engine == meta['engine']
                           and row.category_id == meta['category_id']
                           and row.metrics.get('versions') == meta['versions'] for row in existing):
                    raise ValueError('Existing checksum has incompatible model metadata')
            else:
                pending.append((meta, raw))
        entries = pending
    for meta, raw in entries:
        model = SimpleNamespace(id="import-check", engine=meta["engine"], category_id=meta["category_id"],
                                artifact=raw, metrics=meta["metrics"])
        predictions, errors = infer_models([model], "Проверка импорта обученной модели",
                                          **({'experimental': True} if meta['engine'] == 'rubert-multitask' else {}))
        if meta['engine'] == 'rubert-multitask':
            from app.model_cache import cache
            from app.ml_engines import _load_binary
            with cache.use(raw, 'neural', _load_binary) as loaded:
                if loaded[1].config.mice_multitask['threshold'] != meta['metrics']['threshold']:
                    raise ValueError('Multi-task artifact threshold differs from training metadata')
        if errors or {p["category"] for p in predictions} != set(meta["categories"]):
            raise ValueError(f"CPU inference/labels check failed: {errors}")
        expected = dict(zip(meta["categories"], meta["thresholds"]))
        if any(p.get("threshold") != expected[p["category"]] for p in predictions):
            raise ValueError("Artifact thresholds differ from manifest")
    if not commit:
        return []
    with transaction.atomic():
        if idempotent:
            from django.db import connection
            with connection.cursor() as cursor:
                cursor.execute('LOCK TABLE ml_models IN SHARE ROW EXCLUSIVE MODE')
            existing = set(MLModel.objects.values_list('artifact_sha256', flat=True))
            entries = [(meta, raw) for meta, raw in entries if hashlib.sha256(raw).hexdigest() not in existing]
        return [MLModel.objects.create(engine=meta["engine"], category_id=meta["category_id"],
                name=f"{name}: {meta['engine']} {meta['category_id'] or 'global'}", artifact=raw,
                metrics={**meta['metrics'], 'artifact_sha256': meta['artifact_sha256'],
                         'versions': meta['versions'], 'format': meta.get('format', 1)}, eligible=meta["eligible"], active=False)
                for meta, raw in entries]