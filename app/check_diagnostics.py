"""Stable diagnostic codes; no detector or policy decisions."""
LABELS = {
    "engine_disabled": "Детектор отключён в настройках",
    "deployment_disabled": "Детектор отключён в развёртывании",
    "no_active_model": "Нет подходящей активной модели",
    "model_not_found": "Привязанный артефакт модели недоступен",
    "model_category_mismatch": "Модель относится к другой категории",
    "category_not_in_model": "Модель не вернула оценку для этой категории",
    "inference_error": "Ошибка выполнения модели",
    "no_score": "Оценка не получена; причина не сохранена",
    "exact_error": "Ошибка точного детектора",
    "subject_outside_scope": "Тема не входит в область проверки группы",
    "no_text": "Нет текста для проверки",
    "ocr_unavailable": "Нет пригодного текста OCR",
    "legacy_priority_unused": "Правило не входит в выбранную приоритетную пару",
    "no_native_match": "Нет исходной находки для контекстного уточнения",
    "not_routed": "Для правила не предусмотрен маршрут обнаружения",
    "window_limit": "Достигнут лимит проверяемых фрагментов",
    "document_limit": "Достигнут лимит размера текста",
    "invalid_priority": "Некорректная конфигурация приоритетной группы",
    "llm_unavailable": "LLM-проверка не выполнена или недоступна",
    "llm_optional_skipped": "Арбитраж не выполнялся; требуется решение аналитика",
    "manual_review": "Детекторы не приняли окончательное решение",
    "coverage_incomplete": "Проверка неполная; точная причина не сохранена",
    "no_saved_result": "Нет сведений о выполнении в сохранённом анализе",
    "terminal_failure": "Задание групповой проверки завершилось ошибкой",
}


def reason_label(code):
    return LABELS.get(code, code or LABELS["no_saved_result"])


def unavailable(reason, errors=()):
    return {"coverage": "incomplete", "reason_code": reason,
            "error": ", ".join(dict.fromkeys(str(e.get("error", ""))[:100]
                    for e in errors if e.get("error"))) or reason}


def rule_record(category, rule, document_id, status, reason="", match_count=None):
    row = {"category": category.id, "rule_id": rule.id, "title": rule.title,
           "kind": rule.kind, "document_id": document_id, "status": status, "reason_code": reason}
    if match_count is not None:
        row["match_count"] = match_count
    return row
