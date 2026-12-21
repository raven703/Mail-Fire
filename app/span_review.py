"""Coordinates are Unicode code points in the exact displayed training text."""
import hashlib
import json

from app.ml_multitask import validate_annotation


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def validate_review(text, positive, status, spans):
    if not isinstance(status, str) or not isinstance(spans, list) or len(spans) > 500:
        raise ValueError("Некорректная разметка или более 500 фрагментов.")
    review = {"span_annotation_status": status, "threat_spans": spans}
    try:
        validate_annotation({"text": text, **review})
    except ValueError as exc:
        raise ValueError("Проверьте границы и пересечения фрагментов.") from exc
    if status == "unannotated" and spans:
        raise ValueError("Выберите частичную или полную разметку.")
    if spans and not positive:
        raise ValueError("Сначала назначьте категорию этому примеру.")
    if not spans and (status == "partial" or (positive and status == "complete")):
        raise ValueError("Выделите фрагмент или выберите «Без разметки».")
    return review


def training_mode(mode, has_parent, rows):
    supervised = any(row.get("threat_spans") for row in rows)
    if mode not in ("auto", "classification", "both"):
        raise ValueError("Неизвестный режим обучения.")
    if not has_parent and (not supervised or mode == "classification"):
        raise ValueError("Для новой двухголовой модели нужны размеченные фрагменты в train.")
    if mode == "both" and not supervised:
        raise ValueError("В train нет размеченных положительных фрагментов.")
    return "both" if supervised and mode != "classification" else "classification"
