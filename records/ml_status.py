"""ML usage reported from explicit rule bindings."""

from app.ml_bindings import model_hashes
from pipeline.inference import enabled
from records.models import CategoryRule, MLModel


def classify_ml_status(total, assigned, inference_enabled):
    if not total:
        return "Нет модели"
    if not assigned:
        return "Нет назначений"
    if not inference_enabled:
        return "Отключён"
    return "Включён"


def ml_status():
    models = list(MLModel.objects.values("artifact_sha256", "name", "engine"))
    configs = CategoryRule.objects.filter(kind="ml", enabled=True, category__active=True).values_list("config", flat=True)
    hashes = {sha for config in configs for sha in model_hashes(config)}
    assigned = [model for model in models if model["artifact_sha256"] in hashes]
    for model in assigned:
        model["engine_label"] = {
            "tfidf": "TF-IDF / Logistic Regression", "setfit": "SetFit", "rubert": "RuBERT-tiny2",
        }.get(model["engine"], model["engine"])
    gate = enabled("ml")
    return {
        "status_label": classify_ml_status(len(models), len(assigned), gate),
        "total_count": len(models),
        "assigned_count": len(assigned),
        "assigned_models": assigned,
        "inference_enabled": gate,
        "available": bool(assigned),
        "enabled": bool(assigned) and gate,
    }
