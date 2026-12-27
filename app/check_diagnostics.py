"""Stable diagnostic codes; no detector or policy decisions."""
LABELS = {
    "table_no_semantic_text": "В таблице нет смыслового текста для нейросети",
    "legacy_office_conversion_failed": "Не удалось преобразовать старый формат Office",
    "legacy_office_conversion_required": "Требуется преобразование старого формата Office",
    "legacy_office_pdf_fallback": "Старый документ Office проверен по представлению PDF",
    "mail_direction_excluded": "Правило не применяется к направлению письма",
    "group_scope_not_applicable": "Группа не применяется в заданной области проверки",
    "attachment_rule_limit": "Вложение превышает настроенный лимит правила",
    "ocr_reduced_raster": "OCR выполнен с уменьшенным разрешением после ошибки",
    "parser_failure": "Не выполнена подготовка документа сервисом parser",
    "unsupported_attachment_format": "Формат вложения не поддерживается",
    "unsupported_visual": "Формат не поддерживает визуальную проверку",
    "encrypted_attachment": "Вложение защищено паролем",
    "engine_disabled": "Детектор отключён в настройках",
    "deployment_disabled": "Детектор отключён в развёртывании",
    "no_active_model": "Нет подходящей активной модели",
    "no_model_binding": "Для правила не назначена модель",
    "model_not_found": "Привязанный артефакт модели недоступен",
    "model_category_mismatch": "Модель относится к другой категории",
    "category_not_in_model": "Модель не вернула оценку для этой категории",
    "content_not_applicable": "Проверка неприменима к этому содержимому",
    "inference_timeout": "Истекло время выполнения модели",
    "inference_memory": "Недостаточно памяти для выполнения модели",
    "inference_token_limit": "Вход модели превышает её токенный лимит",
    "ocr_quality_coverage": "Часть текста не проверена из-за качества OCR",
    "image_too_small": "Изображение слишком маленькое для визуальной проверки",
    "inference_error": "Ошибка выполнения модели",
    "no_score": "Оценка не получена; причина не сохранена",
    "exact_error": "Ошибка точного детектора",
    "subject_outside_scope": "Тема не входит в область проверки группы",
    "no_text": "Нет текста для проверки",
    "ml_excluded_text": "Вход модели исключён настройками правила",
    "rut5_normalization_unavailable": "RuT5 недоступна; использован детерминированный текст",
    "ocr_sampled": "Проверена выборка страниц OCR",
    "ocr_unavailable": "Нет пригодного текста OCR",
    "ocr_pending": "Распознавание вложений продолжается",
    "ocr_disabled": "Распознавание вложений отключено",
    "ocr_low_confidence": "Низкая уверенность распознавания OCR",
    "ocr_failed": "Распознавание изображения завершилось ошибкой",
    "ocr_empty": "OCR завершён, текст на изображении не обнаружен",
    "ocr_alignment_unknown": "Не удалось сопоставить блоки OCR с извлечённым текстом",
    "legacy_priority_unused": "Правило не входит в выбранную приоритетную пару",
    "no_native_match": "Нет исходной находки для контекстного уточнения",
    "not_routed": "Для правила не предусмотрен маршрут обнаружения",
    "attachment_sampling": "Выборочная проверка вложения; полный охват не достигнут",
    "attachment_expansion_limit": "Достигнут лимит извлечения вложенных файлов",
    "unsupported_nested_format": "Часть вложенных файлов имеет неподдерживаемый формат",
    "window_limit": "Достигнут лимит проверяемых фрагментов",
    "document_limit": "Достигнут лимит размера текста",
    "invalid_priority": "Некорректная конфигурация приоритетной группы",
    "llm_unavailable": "LLM-проверка не выполнена или недоступна",
    "llm_optional_skipped": "Арбитраж не выполнялся; требуется решение аналитика",
    "manual_review": "Детекторы не приняли окончательное решение",
    "coverage_incomplete": "Проверка неполная; точная причина не сохранена",
    "no_saved_result": "Нет сведений о выполнении в сохранённом анализе",
    "terminal_failure": "Задание групповой проверки завершилось ошибкой",
    "page_limit": "Не все необходимые страницы обработаны из-за лимита",
    "visual_page_limit": "Достигнут лимит визуально проверяемых страниц",
    "visual_region_limit": "Достигнут лимит проверяемых областей изображения",
    "visual_candidate_limit": "Достигнут лимит проверяемых визуальных кандидатов",
    "document_chunk_limit": "Достигнут лимит проверяемых частей документа",
    "match_limit": "Достигнут лимит семантических кандидатов",
    "finding_limit": "Достигнут лимит сохраняемых семантических результатов",
}


def reason_label(code):
    return LABELS.get(code, code or LABELS["no_saved_result"])


# These are explicit budgets, not guesses based on words such as "limit" in
# exception messages. Unknown/missing execution evidence remains unknown.
SCOPE_REASONS = {"inference_token_limit", "ocr_quality_coverage", "ocr_sampled", "ocr_disabled", "document_limit", "window_limit", "attachment_sampling",
                 "attachment_expansion_limit", "unsupported_nested_format", "legacy_office_pdf_fallback",
                 "unsupported_attachment_format", "unsupported_visual", "encrypted_attachment",
                 "page_limit", "visual_page_limit",
                 "visual_region_limit", "visual_candidate_limit", "document_chunk_limit",
                 "match_limit"}
OUTPUT_REASONS = {"finding_limit"}
QUALITY_REASONS = {"ocr_low_confidence", "low_quality", "low_confidence"}
SUCCESS_STATUSES = {"matched", "not_matched", "done", "ok", "success", "negative"}
OMISSION_STATUSES = {"skipped", "disabled", "not_applicable"}

EXTRACTION_LIMIT_ERRORS = {
    "attachment_expansion_limit": "attachment_expansion_limit",
    "Превышен лимит текста XLSX": "document_limit",
    "page limit": "document_limit",
    "Page limit": "document_limit",
    "office media depth": "document_limit",
    "archive depth": "document_limit",
    "mail depth": "document_limit",
}


def extraction_check(status, details):
    """Normalize parser/OCR execution without changing its technical status."""
    details = details or {}
    if details.get("ocr_failed") or details.get("ocr_state") == "error":
        return {"status": "error", "reason_code": "ocr_failed"}
    if details.get("ocr_state") == "sampled" and status == "ANALYZED":
        return {"status": "incomplete", "reason_code": "ocr_sampled"}
    if details.get("ocr_progress", {}).get("reduced_raster") and status == "ANALYZED":
        return {"status": "incomplete", "reason_code": "ocr_reduced_raster"}
    if status == "ANALYZED":
        if details.get("legacy_office_pdf_fallback"):
            return {"status": "incomplete", "reason_code": "legacy_office_pdf_fallback"}
        return {"status": "done"}
    if details.get("error") in {"legacy_office_conversion_failed", "legacy_office_conversion_required"}:
        return {"status": "error", "reason_code": details["error"]}
    format_code = {"UNSUPPORTED": "unsupported_attachment_format", "ENCRYPTED": "encrypted_attachment"}.get(status)
    if format_code:
        return {"status": "incomplete", "reason_code": format_code}
    code = details.get("reason_code") or EXTRACTION_LIMIT_ERRORS.get(details.get("error"))
    if code in SCOPE_REASONS:
        return {"status": "incomplete", "reason_code": code}
    if details.get("ocr_required") and not details.get("error"):
        if details.get("ocr_state") == "pending":
            return {"status": "pending", "reason_code": "ocr_pending"}
        if details.get("ocr_state") == "skipped":
            return {"status": "incomplete", "reason_code": "ocr_disabled"}
        return {"status": "unavailable", "reason_code": "ocr_unavailable"}
    if status == "FAILED" or details.get("error"):
        return {"status": "error", "reason_code": "parser_failure"}
    return {"status": "incomplete", "reason_code": "no_saved_result"}


def retained_risk(calculated, previous, incomplete):
    """Execution uncertainty must never lower a previously confirmed risk."""
    return max(calculated, previous or 0) if incomplete else calculated


def ocr_coverage_lost(ocr):
    return (ocr.get("reason") == "ocr_low_confidence"
            and type(ocr.get("skipped")) is int and ocr["skipped"] > 0)


def execution_diagnostics(analysis):
    """Interpret saved execution evidence, independently of findings and risk.

    All engines use this vocabulary. No current settings or detection thresholds
    are consulted, and an absent score alone is never a negative detection.
    """
    result = {key: [] for key in ("errors", "scope", "review", "quality", "unknown")}

    def add(bucket, code):
        if code and code not in result[bucket]:
            result[bucket].append(code)

    def reason(code, *, fallback="unknown"):
        if code in OUTPUT_REASONS:
            return  # Result retention is not input coverage or execution failure.
        add("quality" if code in QUALITY_REASONS else "scope" if code in SCOPE_REASONS
            else "review" if code in {"manual_review", "llm_optional_skipped"} else fallback, code)

    def check(row):
        if row.get("optional_omission"):
            return
        status = row.get("check_status", row.get("status"))
        if status == "pending":
            add("unknown", row.get("reason_code"))
            return
        code = row.get("reason_code") or row.get("reason") or "no_saved_result"
        if status in OMISSION_STATUSES:
            if row.get("required") or row.get("required_omission"):
                add("errors", code)
            return
        if row.get("error") or status in {"error", "unavailable", "failed"}:
            reason(code if code != "no_saved_result" else "inference_error", fallback="errors")
        elif status == "incomplete":
            reason(code, fallback="errors" if code in {"ocr_failed", "ocr_unavailable", "model_not_found"} else "unknown")
        elif status not in SUCCESS_STATUSES and row.get("score") is None and row.get("match_count") is None:
            add("unknown", code)

    grouped = analysis.get("grouped_detection") or {}
    for row in analysis.get("rule_checks", []) + grouped.get("rule_checks", []):
        check(row)
    for row in analysis.get("extraction_checks", []):
        check(row)
    for error in analysis.get("engine_errors", []):
        if error.get("engine") == "visual" and error.get("error") == "image_too_small":
            continue  # Compatibility with saved evidence from older visual parsers.
        if error.get("engine") == "grouped" and error.get("error") == "incomplete_detection":
            continue  # Explained by the saved per-rule trace below, never a technical error itself.
        reason(error.get("reason_code") or error.get("error") or "inference_error", fallback="errors")
    for step in grouped.get("trace", []):
        code = step.get("reason_code")
        ocr = step.get("ocr") or {}
        ocr_code = ocr.get("reason")
        if ocr_code not in {None, "", "ocr_empty"}:
            reason(ocr_code, fallback="errors" if ocr_code in {"ocr_failed", "ocr_unavailable"} else "unknown")
        if ocr_coverage_lost(ocr):
            add("scope", "ocr_quality_coverage")
        if code:
            reason(code, fallback="errors" if code == "invalid_priority" else "unknown")
        explained = bool(code or ocr_code)
        for window in step.get("windows", []):
            rules = window.get("rules", [])
            for row in rules:
                # ANY can omit optional unavailable engines; ALL/Priority and
                # explicit bindings keep their saved required omission.
                if (step.get("coverage") == "incomplete" and row.get("check_status") in OMISSION_STATUSES
                        and not row.get("optional_omission")):
                    add("errors", row.get("reason_code") or "engine_disabled")
                else:
                    check(row)
            llm = window.get("llm") or {}
            if llm.get("status") in {"error", "unavailable"}:
                add("errors", llm.get("reason_code") or "llm_unavailable")
            if window.get("state") in {"review", "disputed"} or llm.get("status") == "skipped":
                # A scope-budget placeholder is not a request for human arbitration.
                if not (code in SCOPE_REASONS and not rules):
                    add("review", "manual_review")
            if window.get("state") == "incomplete" and not rules:
                add("unknown", "no_saved_result")
            explained |= bool(rules or llm)
        if step.get("coverage") == "incomplete" and not explained:
            add("unknown", "coverage_incomplete")
    if grouped.get("needs_review") and not grouped.get("trace"):
        add("review", "manual_review")
    return result


def unavailable(reason, errors=()):
    # Prefer a specific reason only if all failing checks agree. Mixed
    # failures must not hide a genuine error behind a scope limitation.
    codes = {e.get("reason_code") for e in errors}
    if reason == "inference_error":
        if len(codes) == 1 and None not in codes:
            reason = next(iter(codes))
        elif codes and codes <= SCOPE_REASONS:
            reason = "document_limit" if "document_limit" in codes else sorted(codes)[0]
    diagnostics = next((e["inference_diagnostics"] for e in errors
                        if e.get("inference_diagnostics") and (e.get("reason_code") == reason
                        or reason == "inference_error" and e.get("reason_code") not in SCOPE_REASONS)), None)
    return {"coverage": "incomplete", "reason_code": reason,
            **({"inference_diagnostics": diagnostics} if diagnostics else {}),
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


def analysis_limit_summary(trace, rule_checks=()):
    """Prove that OCR quality and/or explicit input budgets are the only limits.

    Unknown causes, missing results, technical errors and human review win.
    Older incomplete traces without explicit provenance are not reclassified.
    """
    documents, scope = {}, set()
    if any(row.get("status") in {"error", "incomplete", "unavailable", "pending"}
           for row in rule_checks):
        return None
    for step in trace:
        coverage = step.get("coverage")
        ocr = step.get("ocr") or {}
        reason = step.get("reason_code")
        limited_scope = (step.get("scope_limited") is True
                         and reason in {"document_limit", "window_limit"})
        if (reason and not limited_scope) or ocr.get("reason") not in (None, "", "ocr_empty", "ocr_low_confidence"):
            return None
        windows = step.get("windows", [])
        if coverage == "incomplete":
            limited_ocr = ocr.get("reason") == "ocr_low_confidence"
            if limited_ocr:
                accepted, skipped = ocr.get("accepted"), ocr.get("skipped")
                key = step.get("document_id")
                if (step.get("ocr_quality_limited") is not True
                        or type(accepted) is not int or accepted <= 0 or type(skipped) is not int or skipped <= 0
                        or not key or key in {"subject", "body"} or not windows):
                    return None
                counts = (accepted, skipped)
                if key in documents and documents[key] != counts:
                    return None
                documents[key] = counts
            if limited_scope:
                selected = step.get("windows_selected")
                total = step.get("windows_total")
                if (type(selected) is not int or selected <= 0 or type(total) is not int or total < selected
                        or not step.get("document_id") or not windows):
                    return None
                # A budget-truncation placeholder is not a failed inference.
                # All actually selected windows must still have saved results.
                placeholders = [w for w in windows if w == {"state": "review"}]
                if placeholders and (len(placeholders) != 1 or selected >= total):
                    return None
                windows = [w for w in windows if w != {"state": "review"}]
                if len(windows) != selected:
                    return None
                scope.add(reason)
            if not (limited_ocr or limited_scope):
                return None
        elif coverage not in {"full", "targeted"} or limited_scope or ocr.get("reason") == "ocr_low_confidence":
            return None
        for window in windows:
            rules = window.get("rules", [])
            if (window.get("state") not in {"negative", "diagnostic", "detected", "confirmed",
                                            "incident", "llm_confirmed", "llm_rejected"}
                    or not rules or any(r.get("error") or r.get("check_status") not in {"matched", "not_matched"}
                                        or (r.get("score") is None and r.get("match_count") is None) for r in rules)
                    or (window.get("llm") or {}).get("status") not in {None, "llm_confirmed", "llm_rejected"}):
                return None
    if not documents and not scope:
        return None
    return {"ocr": {"documents": len(documents), "accepted": sum(a for a, _ in documents.values()),
                    "skipped": sum(b for _, b in documents.values())} if documents else None,
            "scope": sorted(scope) if scope else None}


def ocr_quality_summary(trace, rule_checks=()):
    """OCR-only summary (kept for the targeted regression)."""
    limits = analysis_limit_summary(trace, rule_checks)
    return limits["ocr"] if limits and not limits["scope"] else None
