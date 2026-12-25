"""Read-only explanation of current or explicitly selected saved analysis."""
from uuid import UUID

from app.check_diagnostics import ocr_coverage_lost, reason_label

OCR_REASONS = {"ocr_unavailable", "ocr_alignment_unknown", "ocr_low_confidence", "ocr_quality_coverage", "ocr_failed"}


def analysis_issues(analysis, processing=None):
    analysis, processing = analysis or {}, processing or {}
    if isinstance(analysis.get("execution_diagnostics"), dict):
        from app.check_diagnostics import execution_diagnostics
        diagnostics = execution_diagnostics(analysis)
        labels = {"errors": "Техническая ошибка", "scope": "Ограничение охвата",
                  "review": "Требуется проверка", "quality": "Предупреждение о качестве",
                  "unknown": "Полнота не подтверждена"}
        rows = [{"kind": labels[key], "reason": reason_label(code)}
                for key in labels for code in diagnostics[key]]
        # Preserve per-document OCR counts independently of completion status.
        seen = set()
        for step in (analysis.get("grouped_detection") or {}).get("trace", []):
            ocr = step.get("ocr") or {}
            identifier = step.get("document_id")
            if ocr.get("reason") == "ocr_low_confidence" and identifier not in seen:
                seen.add(identifier)
                rows.append({"kind": labels["quality"], "document": step.get("document", ""),
                             "rule": "OCR", "reason": reason_label("ocr_low_confidence"),
                             "error": f"Принято блоков: {ocr.get('accepted', 0)}; исключено: {ocr.get('skipped', 0)}"})
        return rows
    issues = {}
    grouped = analysis.get("grouped_detection", {})
    trace = grouped.get("trace", [])
    categories = {}
    for bucket in analysis.get("configuration_snapshot", {}).get("groups", []):
        category = bucket.get("category") or {}
        if category.get("id") and category.get("name"):
            categories[category["id"]] = category["name"]
    documents = {"subject": "Тема письма", "body": "Тело письма"}
    for row in analysis.get("attachment_snapshot", []):
        if row.get("id") and row.get("name"):
            documents[str(row["id"])] = row["name"]
    for step in trace:
        if step.get("category") and step.get("category_name"):
            categories[step["category"]] = step["category_name"]
        if step.get("document_id") and step.get("document"):
            documents.setdefault(str(step["document_id"]), step["document"])

    def document_label(identifier):
        identifier = str(identifier or "")
        if identifier in documents:
            return documents[identifier]
        try:
            UUID(identifier)
        except ValueError:
            return identifier
        return "Вложение (название не сохранено)"

    ocr_issues = {}
    ocr_pairs = set()

    def add_ocr(kind, category, identifier, code, error=""):
        # One cause per attachment, even if it blocked multiple groups/rules.
        key = (str(identifier or ""), code)
        ocr_pairs.add((str(identifier or ""), category))
        if key not in ocr_issues:
            ocr_issues[key] = {"kind": kind, "category": "", "document": document_label(identifier),
                               "rule": "OCR", "reason": reason_label(code), "error": error, "_categories": []}
        item = ocr_issues[key]
        if category and category not in item["_categories"]:
            item["_categories"].append(category)

    def add(kind, category="", document="", rule="", code="", error=""):
        key = (kind, category, document, rule, code, error)
        if key not in issues:
            issues[key] = {"kind": kind, "category": category, "document": document,
                           "rule": rule, "reason": reason_label(code), "error": error if error != code else ""}

    for step in trace:
        category = categories.get(step.get("category"), step.get("category_name") or step.get("category") or "")
        identifier = step.get("document_id") or step.get("document") or ""
        document = document_label(identifier)
        ocr = step.get("ocr") or {}
        has_ocr_issue = ocr.get("reason") not in (None, "", "ocr_empty")
        issue_count = len(issues)
        for window in step.get("windows", []):
            rules = window.get("rules", [])
            for rule in rules:
                status = rule.get("check_status")
                if status in {"skipped", "disabled", "not_applicable"}:
                    # A required but disabled engine can still make a group incomplete.
                    if (step.get("coverage") == "incomplete" and status in {"disabled", "not_applicable"}
                            and not rule.get('optional_omission')):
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
        if ocr.get("reason") == "ocr_low_confidence":
            accepted, skipped = ocr.get("accepted"), ocr.get("skipped")
            detail = (f"Принято блоков: {accepted}; исключено: {skipped}"
                      if type(accepted) is int and type(skipped) is int else "")
            add_ocr("Предупреждение о качестве",
                    category, identifier, "ocr_low_confidence", detail)
            if ocr_coverage_lost(ocr):
                add_ocr("Ограничение охвата", category, identifier, "ocr_quality_coverage", detail)
        elif has_ocr_issue:
            add_ocr("Неполная проверка", category, identifier, ocr["reason"])
        if step.get("coverage") == "incomplete" and not has_ocr_issue and len(issues) == issue_count:
            add("Неполная проверка", category, document, code="coverage_incomplete")
    for row in analysis.get("rule_checks", []) + grouped.get("rule_checks", []):
        if row.get("status") in {"error", "incomplete", "unavailable"}:
            category = categories.get(row.get("category"), row.get("category", ""))
            identifier = row.get("document_id", "")
            code = row.get("reason_code") or "no_score"
            if code in OCR_REASONS and row["status"] != "error" and not row.get("error"):
                if (str(identifier or ""), category) not in ocr_pairs:
                    add_ocr("Неполная проверка", category, identifier, code)
                continue
            add("Ошибка" if row["status"] == "error" else "Неполная проверка",
                category, document_label(identifier), row.get("title", ""), code, row.get("error") or "")
    for key, item in ocr_issues.items():
        item["category"] = ", ".join(item.pop("_categories"))
        issues[("ocr", *key)] = item
    for error in analysis.get("engine_errors", []):
        if error.get("engine") == "visual" and error.get("error") == "image_too_small":
            continue
        if error.get("engine") == "grouped" and issues:
            continue
        parser_failure = error.get('component') in {'parser', 'ocr-parser', 'surya'}
        add("Ошибка обработки документа" if parser_failure else "Ошибка проверки",
            document=document_label(error.get("document_id", "")),
            rule=error.get('component') if parser_failure else error.get("engine", ""),
            code="parser_failure" if parser_failure else "terminal_failure" if error.get("engine") == "grouped" else "inference_error",
            error=error.get("reason") or error.get("error", ""))
    if not issues and processing.get("state") in {"PARTIAL", "UNKNOWN", "FAILED"}:
        # Legacy records cannot be reconstructed from current settings.
        issues[("summary",)] = {"kind": processing.get("label") or "Неполная проверка",
            "reason": processing.get("reason") or reason_label("no_saved_result")}
    return list(issues.values())
