"""Read-only diagnostic cards shared by trial and incident pages."""

from collections import OrderedDict
from app.check_diagnostics import reason_label

LABELS = {
    "context": ("Подготовка контекста", "Вспомогательные и самостоятельные совпадения"),
    "neural": ("Нейросетевое обнаружение", "Оценки, пороги и фрагменты"),
    "exact": ("Точные правила", "Совпадения правил"),
}
STATES = {
    "not_applicable": "Не применяется",
    "detected": "Обнаружено", "incident": "Обнаружено", "confirmed": "Подтверждено",
    "llm_confirmed": "Подтверждено LLM", "llm_rejected": "Не подтверждено LLM",
    "negative": "Не обнаружено", "review": "Требуется проверка",
    "disputed": "Требуется проверка", "incomplete": "Неполная проверка",
    "diagnostic": "Контекст", "not_applicable": "Не применяется",
}


def trace_sections(trace, category_names=None):
    sections = OrderedDict()
    arbitration = []
    for raw in trace:
        step = dict(raw)
        step["category_title"] = step.get("category_name") or (category_names or {}).get(step.get("category")) or step.get("category")
        role = step.get("role") or ("context" if step.get("group") == "Подготовка контекста" else
                                   "neural" if step.get("group") == "Нейросетевое обнаружение" else "other")
        label, hint = LABELS.get(role, (step.get("group", "Обнаружение"), "Детекторы и результаты"))
        section = sections.setdefault((role, label), {
            "role": role, "title": label, "hint": hint, "steps": [], "incomplete": False,
            "targeted": False, "matches": 0, "selected": 0, "total": 0, "completed": 0,
            "counts_known": True, "positive": 0, "review": 0,
        })
        windows = []
        section["incomplete"] |= step.get("coverage") == "incomplete"
        section["targeted"] |= step.get("coverage") == "targeted"
        section["counts_known"] &= "windows_total" in step and "windows_selected" in step
        section["selected"] += step.get("windows_selected", 0)
        section["total"] += step.get("windows_total", 0)
        for raw_window in step.get("windows", []):
            window = dict(raw_window)
            state = window.get("state")
            window["state_label"] = STATES.get(state, "Неизвестный результат")
            window["positive"] = state in {"detected", "incident", "confirmed", "llm_confirmed"}
            window["diagnostic"] = state == "diagnostic"
            window["error"] = state in {"error", "unavailable"} or any(
                rule.get("error") for rule in window.get("rules", [])) or window.get("llm", {}).get("status") in {"error", "unavailable"}
            window["incomplete"] = state == "incomplete"
            window["review"] = state in {"review", "disputed"} and not window["error"] and (
                bool(window.get("llm", {}).get("status") == "skipped") or bool(window.get("rules")) and
                all(r.get("score") is not None or r.get("match_count") is not None for r in window["rules"]))
            section["positive"] += int(window["positive"])
            section["review"] += int(window["review"])
            rules = [{**rule, "reason_label": reason_label(rule["reason_code"]) if rule.get("reason_code") else ""}
                     for rule in window.get("rules", [])]
            window["rules"] = rules
            section["matches"] += sum(rule.get("match_count", 0) for rule in rules)
            required = [rule for rule in rules if rule.get("check_status") not in {"skipped", "disabled", "not_applicable"}]
            if required and all((rule.get("score") is not None or rule.get("match_count") is not None)
                                and not rule.get("error") for rule in required):
                section["completed"] += 1
            if window.get("llm"):
                arbitration.append({"document": step.get("document"), "category_title": step["category_title"],
                                    "positive": window["positive"], "diagnostic": window["diagnostic"],
                                    "error": window["error"], "review": window["review"], "start": window.get("start"),
                                    "end": window.get("end"), "state_label": window["state_label"],
                                    "llm": window["llm"]})
            windows.append(window)
        step["positive"] = sum(bool(w["positive"]) for w in windows)
        step["incomplete"] = step.get("coverage") == "incomplete"
        step["review"] = any(w["review"] for w in windows)
        step["context_matches"] = sum(r.get("match_count") or 0 for w in windows for r in w.get("rules", [])) if role == "context" else 0
        step["windows"] = windows
        step["diagnostic"] = bool(step["context_matches"]) or any(w["diagnostic"] for w in windows)
        step["error"] = any(w["error"] for w in windows)
        section["diagnostic"] = section.get("diagnostic", False) or step["diagnostic"]
        section["error"] = section.get("error", False) or step["error"]
        section["steps"].append(step)
    result = list(sections.values())
    if arbitration:
        result.append({"role": "arbitration", "title": "Арбитраж LLM",
                       "positive": any(row["positive"] for row in arbitration),
                       "diagnostic": any(row["diagnostic"] for row in arbitration),
                       "error": any(row["error"] for row in arbitration),
                       "review": any(row["review"] for row in arbitration),
                       "hint": "Решения по спорным результатам", "arbitration": arbitration,
                       "incomplete": any(row["llm"].get("status") in {"unavailable", "skipped"} for row in arbitration)})
    elif any(section["role"] == "neural" for section in result):
        result.append({"role": "arbitration", "title": "Арбитраж LLM",
                       "hint": "Спорных результатов для арбитража нет", "arbitration": []})
    return result


def extraction_incomplete(rows):
    return any(row.get("status") != "ANALYZED" for row in rows)
