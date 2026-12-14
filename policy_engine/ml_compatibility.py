"""Metadata-only validation of explicit model bindings in the rule editor.

Do not deserialize artifacts here, infer categories from names or reinterpret
legacy category IDs. Runtime diagnostics remain authoritative for inference.
"""


def incompatibility(model, category_id):
    """Return a user-facing reason, or an empty string for a compatible model."""
    if model is None:
        return "Привязанная модель отсутствует."
    if model.metrics.get("smoke_only"):
        return "Smoke-модели запрещены в правилах."
    if not category_id:
        return "Сначала сохраните категорию, затем выберите обученную модель."
    if model.engine == "tfidf":
        if model.category_id is not None:
            return "TF-IDF должна быть глобальной многоклассовой моделью."
        labels = model.metrics.get("labels")
        if not isinstance(labels, list) or not labels or any(not isinstance(label, str) for label in labels):
            return "В метаданных TF-IDF отсутствует корректный список обученных категорий."
        if category_id not in labels:
            return "TF-IDF не обучена для этой категории."
        return ""
    if model.engine not in {"rubert", "rubert-multitask", "setfit"}:
        return "Тип модели не поддерживается ML-правилом."
    if model.category_id != category_id:
        return "Модель обучена для другой категории или не имеет привязки к категории."
    return ""
