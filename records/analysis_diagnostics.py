"""Read-only explanation of current or explicitly selected saved analysis."""
from app.check_diagnostics import reason_label


def analysis_issues(analysis, processing=None):
    analysis, processing = analysis or {}, processing or {}
    issues = {}
    grouped = analysis.get("grouped_detection", {})

    def add(kind, category="", document="", rule="", code="", error=""):
        key = (kind, category, document, rule, code, error)
        if key not in issues:
            issues[key] = {"kind": kind, "category": category, "document": document,
                           "rule": rule, "reason": reason_label(code), "error": error if error != code else ""}

    for step in grouped.get("trace", []):
        category = step.get("category_name") or step.get("category") or ""
        document = step.get("document") or step.get("document_id") or ""
        issue_count = len(issues)
        for window in step.get("windows", []):
            rules = window.get("rules", [])
            for rule in rules:
                status = rule.get("check_status")
                if status in {"skipped", "disabled"}:
                    # A required but disabled engine can still make a group incomplete.
                    if step.get("coverage") == "incomplete" and status == "disabled":
                        add("Неполная проверка", category, document, rule.get("title", ""),
                            rule.get("reason_code") or "engine_disabled")
                    continue
                if rule.get("error") or status in {"error", "incomplete", "unavailable"} or (
                        rule.get("score") is None and rule.get("match_count") is None):
                    add("Ошибка" if rule.get("error") or status == "error" else "Неполная проверка",
                        category, document, rule.get("title", ""),
                        rule.get("reason_code") or ("inference_error" if rule.get("error") else "no_score"),
                        rule.get("error") or "")
            llm = window.get("llm") or {}
            if llm.get("status") in {"skipped", "unavailable", "error"}:
                optional = llm.get("status") == "skipped"
                add("Требуется проверка" if optional else "Неполная проверка",
                    category, document, "Арбитраж LLM",
                    llm.get("reason_code") or ("llm_optional_skipped" if optional else "llm_unavailable"))
            elif window.get("state") in {"review", "disputed"} and rules and all(
                    (r.get("score") is not None or r.get("match_count") is not None)
                    and not r.get("error") for r in rules):
                add("Требуется проверка", category, document, code="manual_review")
        if step.get("reason_code"):
            add("Неполная проверка", category, document, code=step["reason_code"])
        ocr = step.get("ocr") or {}
        if ocr.get("reason") == "ocr_low_confidence":
            accepted, skipped = ocr.get("accepted"), ocr.get("skipped")
            detail = (f"Принято блоков: {accepted}; исключено: {skipped}"
                      if type(accepted) is int and type(skipped) is int else "")
            add("Ограничение OCR" if type(accepted) is int and accepted > 0 else "Неполная проверка",
                category, document, "OCR", "ocr_low_confidence", detail)
        elif ocr.get("reason") not in (None, "", "ocr_empty"):
            add("Неполная проверка", category, document, "OCR", "ocr_unavailable", ocr["reason"])
        if step.get("coverage") == "incomplete" and len(issues) == issue_count:
            add("Неполная проверка", category, document, code="coverage_incomplete")
    for row in analysis.get("rule_checks", []) + grouped.get("rule_checks", []):
        if row.get("status") in {"error", "incomplete", "unavailable"}:
            add("Ошибка" if row["status"] == "error" else "Неполная проверка",
                row.get("category", ""), row.get("document_id", ""), row.get("title", ""),
                row.get("reason_code") or "no_score", row.get("error") or "")
    for error in analysis.get("engine_errors", []):
        if error.get("engine") == "grouped" and issues:
            continue
        add("Ошибка проверки", document=error.get("document_id", ""), rule=error.get("engine", ""),
            code="terminal_failure" if error.get("engine") == "grouped" else "inference_error",
            error=error.get("error", ""))
    if not issues and processing.get("state") in {"PARTIAL", "UNKNOWN", "FAILED"}:
        # Legacy records cannot be reconstructed from current settings.
        issues[("summary",)] = {"kind": processing.get("label") or "Неполная проверка",
            "reason": processing.get("reason") or reason_label("no_saved_result")}
    return list(issues.values())
