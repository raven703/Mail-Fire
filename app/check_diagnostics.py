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
    "ml_excluded_text": "Весь фрагмент исключён из входа модели",
    "rut5_normalization_unavailable": "RuT5 недоступна; использован детерминированный текст",
    "ocr_unavailable": "Нет пригодного текста OCR",
    "ocr_low_confidence": "Низкая уверенность распознавания OCR",
    "ocr_alignment_unknown": "Не удалось сопоставить блоки OCR с извлечённым текстом",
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


def manual_review_only(trace):
    """Prove every relevant check executed; only a human decision remains.
    Conservative for older, partial, missing-score and unavailable LLM traces.
    """
    review = False
    for step in trace:
        if step.get("coverage") != "full":
            if not (step.get("coverage_before_arbitration") == "full"
                    and any(w.get("llm", {}).get("status") == "skipped" for w in step.get("windows", []))):
                return False
        if step.get("reason_code") or step.get("ocr", {}).get("reason") not in (None, "", "ocr_empty"):
            return False
        for window in step.get("windows", []):
            rules = window.get("rules", [])
            if not rules or any(r.get("error") or (r.get("score") is None and r.get("match_count") is None)
                                for r in rules):
                return False
            llm = window.get("llm", {}).get("status")
            if llm in {"unavailable", "error"} or window.get("state") == "incomplete":
                return False
            if window.get("state") in {"review", "disputed"}:
                review = True
    return review


def ocr_quality_summary(trace, rule_checks=()):
    """Prove OCR quality is the sole incomplete coverage reason.

    Old traces without explicit attribution remain incomplete. Never use a
    finding or a policy match as evidence that the remaining checks ran.
    Return small, non-sensitive counts once per attachment, not per category.
    """
    documents = {}
    if any(row.get("status") in {"error", "incomplete", "unavailable", "pending"}
           for row in rule_checks):
        return None
    for step in trace:
        coverage = step.get("coverage")
        ocr = step.get("ocr") or {}
        if step.get("reason_code") or ocr.get("reason") not in (None, "", "ocr_empty", "ocr_low_confidence"):
            return None
        if coverage == "incomplete":
            accepted, skipped = ocr.get("accepted"), ocr.get("skipped")
            key = step.get("document_id")
            if (step.get("ocr_quality_limited") is not True or ocr.get("reason") != "ocr_low_confidence"
                    or type(accepted) is not int or accepted <= 0 or type(skipped) is not int or skipped <= 0
                    or not key or key in {"subject", "body"} or not step.get("windows")):
                return None
            counts = (accepted, skipped)
            if key in documents and documents[key] != counts:
                return None
            documents[key] = counts
        elif coverage not in {"full", "targeted"} or ocr.get("reason") == "ocr_low_confidence":
            return None
        for window in step.get("windows", []):
            rules = window.get("rules", [])
            if (window.get("state") not in {"negative", "diagnostic", "detected", "confirmed",
                                            "incident", "llm_confirmed", "llm_rejected"}
                    or not rules or any(r.get("error") or r.get("check_status") not in {"matched", "not_matched"}
                                        or (r.get("score") is None and r.get("match_count") is None) for r in rules)
                    or (window.get("llm") or {}).get("status") not in {None, "llm_confirmed", "llm_rejected"}):
                return None
    if not documents:
        return None
    return {"documents": len(documents), "accepted": sum(a for a, _ in documents.values()),
            "skipped": sum(b for _, b in documents.values())}
