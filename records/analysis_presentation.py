"""Read-only summaries of one saved analysis, never live detector configuration."""
from collections import OrderedDict

from policy_engine.evidence_presentation import configuration_labels, method_label, prediction_display
from policy_engine.trial_presentation import STATES
from app.check_diagnostics import reason_label

CHECK_LABELS = {"matched": "Сработал", "not_matched": "Не сработал", "diagnostic": "Контекст",
                "not_applicable": "Не применяется",
                "error": "Ошибка", "incomplete": "Неполная проверка", "disabled": "Отключён",
                "skipped": "Пропущен", "unavailable": "Оценка не получена", "pending": "Ожидает проверки"}


def check_label(status, reason=""):
    if status in {"skipped", "not_applicable"}:
        if reason == "ml_excluded_text":
            return "Исключён"
        if reason in {"no_text", "ocr_empty"}:
            return "Нет текста"
    return CHECK_LABELS.get(status, "Нет данных")


def evaluation_analysis(entry):
    """Attach provenance from this evaluation only; never change the stored JSON."""
    return {**entry.analysis.results.get("analysis", {}),
            "_evaluation_findings": entry.risk_findings + [
                finding for hit in entry.hits for finding in hit.get("findings", [])]}


def evidence_identity(finding):
    """Policy risk enrichment is not detector evidence or run identity."""
    from app.evidence import ALIASES
    ignored = {"risk", "original_risk", "category_risk", "risk_source", "risk_source_label",
               "rule_deleted", "combination_display", "excerpt_parts", "excerpt_has_exact",
               "display_confidence", "display_threshold", "method_title", "document_label"}
    result = {key: value for key, value in finding.items() if key not in ignored and value != ""}
    result["category"] = ALIASES.get(result.get("category"), result.get("category"))
    return result


def detector_summary(analysis, cycle=None):
    analysis = analysis or {}
    categories, labels = configuration_labels(analysis)
    for finding in analysis.get("findings", []):
        if finding.get("historical_category"):
            categories.setdefault(finding.get("category"), finding["historical_category"])
    rows = OrderedDict()

    def row(category, identifier, title, kind):
        return rows.setdefault((category, identifier or kind), {
            "category_id": category, "rule_id": identifier, "kind": kind,
            "category": categories.get(category) or category or "Общие проверки",
            "title": title or identifier or method_label(kind), "method": method_label(kind),
            "statuses": OrderedDict(), "documents": [], "scores": [], "thresholds": [], "reasons": [],
        })

    def record(target, status, document=""):
        target["statuses"][status] = target["statuses"].get(status, 0) + 1
        if document and document not in target["documents"]:
            target["documents"].append(document)

    def scores(target, score, threshold):
        if type(score) in (int, float):
            target["scores"].append(score)
        if type(threshold) in (int, float) and threshold not in target["thresholds"]:
            target["thresholds"].append(threshold)

    def reason(target, code, error=None):
        if code or error:
            label = reason_label(code) if code else "Ошибка проверки"
            if error and error != code:
                label += " (" + str(error) + ")"
            if label not in target["reasons"]:
                target["reasons"].append(label)

    for check in analysis.get("rule_checks", []) + analysis.get("grouped_detection", {}).get("rule_checks", []):
        target = row(check.get("category"), check.get("rule_id"), check.get("title"), check.get("kind"))
        record(target, check_label(check.get("status"), check.get("reason_code")), check.get("document_id"))
        reason(target, check.get("reason_code"), check.get("error"))

    traced = set()
    for step in analysis.get("grouped_detection", {}).get("trace", []):
        for window in step.get("windows", []):
            for rule in window.get("rules", []):
                category, identifier = step.get("category"), rule.get("id")
                traced.add((category, identifier, step.get("document_id")))
                target = row(category, identifier, rule.get("title"), rule.get("kind"))
                count, score, threshold = rule.get("match_count"), rule.get("score"), rule.get("threshold")
                status = ("Сработал" if count > 0 else "Не сработал") if type(count) is int else (
                    ("Сработал" if score >= threshold else "Не сработал")
                    if type(score) in (float, int) and type(threshold) in (float, int)
                    else "Результат не сохранён / недоступен")
                explicit = rule.get("check_status")
                llm_status = (window.get("llm") or {}).get("status")
                if explicit == "pending" and score is None and llm_status in {"unavailable", "error", "skipped"}:
                    explicit = "unavailable"
                    reason(target, "llm_unavailable")
                if rule.get("error"):
                    status = "Ошибка" if explicit != "disabled" else "Отключён"
                elif explicit == 'not_applicable':
                    status = check_label(explicit, rule.get("reason_code"))
                elif explicit in {"error", "disabled", "skipped", "unavailable", "pending", "incomplete"} and score is None:
                    status = check_label(explicit, rule.get("reason_code"))
                elif score is None and count is None:
                    status = "Оценка не получена"
                reason(target, rule.get("reason_code"), rule.get("error"))
                if (status == "Сработал" and step.get("role") == "context"
                        and window.get("state") == "diagnostic" and not rule.get("independent_detection")):
                    status = "Контекст"
                elif (status == "Сработал" and step.get("mode") == "priority"
                        and not rule.get("independent_detection")):
                    status = {"diagnostic": "Контекст", "disputed": "Спорный результат",
                              "review": "Требуется проверка", "incomplete": "Требуется проверка",
                              "llm_rejected": "Не подтверждён", "negative": "Не сработал",
                              "confirmed": "Сработал", "detected": "Сработал", "incident": "Сработал",
                               "not_applicable": "Контекст",
                              "llm_confirmed": "Сработал"}.get(window.get("state"), "Требуется проверка")
                record(target, status, step.get("document"))
                scores(target, score, threshold)
                # Group coverage is not the status of each successful detector.
                if status in {"Ошибка", "Оценка не получена", "Неполная проверка"}:
                    target["coverage"] = "Неполная проверка детектора"
            if window.get("llm"):
                llm = window["llm"]
                record(row(step.get("category"), "arbitration", "Арбитраж LLM", "llm"),
                       {"skipped": "Пропущен", "unavailable": "Недоступен", "error": "Ошибка"}.get(
                           llm.get("status"), STATES.get(window.get("state"), "Результат не сохранён")),
                       step.get("document"))
    for prediction in prediction_display(analysis):
        if (prediction.get("category"), prediction.get("rule_id"), prediction.get("document_id")) in traced:
            continue
        target = row(prediction.get("category"), prediction.get("rule_id"), prediction["rule_title"],
                     labels.get(prediction.get("rule_id"), {}).get("kind") or prediction.get("engine"))
        scores(target, prediction.get("confidence"), prediction.get("threshold"))
        record(target,
               "Сработал" if prediction.get("matched") is True else
               "Не сработал" if prediction.get("matched") is False else "Результат не сохранён / недоступен",
               prediction["document_title"])
    for finding in analysis.get("findings", []):
        category, identifier = finding.get("category"), finding.get("rule_id")
        existing = [target for key, target in rows.items() if key[:2] == (category, identifier)]
        if existing:
            if (category, identifier, finding.get("document_id")) not in traced:
                record(existing[0], "Сработал", finding.get("filename") or finding.get("document_id"))
            continue
        label = labels.get(identifier, {})
        target = row(category, identifier, label.get("title") or (finding.get("historical_rule") or {}).get("title"), label.get("kind") or finding.get("ml_engine") or finding.get("source"))
        scores(target, finding.get("confidence"), finding.get("threshold"))
        record(target, "Сработал", finding.get("filename") or finding.get("document_id"))
    from app.rule_groups import grouped
    cycle = cycle or {}
    flags = analysis.get("configuration_snapshot", {}).get("settings", {}).get("detectors", {})
    for bucket in analysis.get("configuration_snapshot", {}).get("groups", []):
        for rule in bucket.get("rules", []):
            category, identifier = bucket["category"]["id"], rule.get("id")
            if not any(key[:2] == (category, identifier) for key in rows):
                status = "Нет данных"
                if flags.get(rule.get("kind")) is False:
                    status = "Отключён"
                elif grouped(bucket):
                    status = {"waiting": "Ожидает проверки", "running": "Проверяется",
                              "error": "Ошибка / отмена проверки"}.get(cycle.get("group_state"), status)
                record(row(category, identifier, rule.get("title"), rule.get("kind")), status)
    for issue in analysis.get("engine_errors", []):
        record(row(None, issue.get("engine"), None, issue.get("engine")), "Ошибка")
    for check in analysis.get("skipped_checks", []):
        name = check if isinstance(check, str) else str(check)
        record(row(None, name, name, ""), "Пропущен")
    for document in analysis.get("ml_skipped_documents", []):
        record(row(None, "ml-skipped", "ML: документы без проверки", "ml"), "Пропущен",
               document.get("filename") or document.get("document_id"))
    for target in rows.values():
        statuses = target["statuses"]
        target["result"] = ("Сработал" if "Сработал" in statuses else
                            "Спорный результат" if "Спорный результат" in statuses else
                            "Ошибка" if "Ошибка" in statuses else
                            "Контекст" if "Контекст" in statuses else
                            "Оценка не получена" if "Оценка не получена" in statuses else
                            "Неполная проверка" if "Неполная проверка" in statuses else
                            "Не сработал" if "Не сработал" in statuses and set(statuses) <= {"Не сработал", "Пропущен", "Отключён", "Нет текста", "Исключён", "Не применяется"} else
                            "Нет данных" if set(statuses) <= {"Нет данных", "Результат не сохранён / недоступен"} else
                            "Проверяется" if "Проверяется" in statuses else
                            "Ожидает проверки" if "Ожидает проверки" in statuses else
                            "Отключён" if set(statuses) == {"Отключён"} else
                            "Исключён" if "Исключён" in statuses and set(statuses) <= {"Исключён", "Нет текста", "Пропущен", "Отключён", "Не применяется"} else
                            "Нет текста" if "Нет текста" in statuses and set(statuses) <= {"Нет текста", "Пропущен", "Отключён", "Не применяется"} else
                            "Пропущен" if set(statuses) <= {"Пропущен", "Отключён", "Не применяется"} else "Требуется проверка")
        target["partial_result"] = bool(target.get("coverage")) or any(s in {"Ошибка", "Оценка не получена",
            "Неполная проверка", "Требуется проверка", "Спорный результат", "Нет данных",
            "Результат не сохранён / недоступен", "Ошибка / отмена проверки"} for s in statuses)
        target["max_score"] = max(target.pop("scores"), default=None)
        target["threshold"] = target["thresholds"][0] if len(target["thresholds"]) == 1 else None
    return list(rows.values())


def category_detector_summary(analysis, category_id):
    """Keep the important signals visible; quiet local rules are a count only."""
    from app.evidence import ALIASES
    category_id = ALIASES.get(category_id, category_id)
    rows = [r for r in detector_summary(analysis)
            if r["category_id"] is not None and ALIASES.get(r["category_id"], r["category_id"]) == category_id]
    visible, quiet, unknown = [], [], []
    for row in rows:
        statuses = row["statuses"]
        local = row["kind"] in {"keywords", "regex", "reference", "custom-keywords", "custom-regex", "custom-reference"}
        if (not local and row["max_score"] is not None) or (row["kind"] in {"ml", "rubert", "rubert_multitask", "rubert-multitask", "setfit", "tfidf", "horizon", "llm", "semantic"} and "Нет данных" not in statuses) or "Сработал" in statuses or "Ошибка" in statuses or "Недоступен" in statuses:
            visible.append(row)
        elif row["result"] == "Не сработал":
            quiet.append(row)
        else:
            unknown.append(row)
    return {"visible": visible, "quiet_count": len(quiet), "other_count": len(unknown), "total": len(rows)}
