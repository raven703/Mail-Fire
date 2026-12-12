"""Read-only diagnostic cards shared by trial and incident pages."""

from collections import OrderedDict

LABELS = {
    "context": ("Подготовка контекста", "Ключевые слова и Regex не создают инцидент"),
    "neural": ("Нейросетевое обнаружение", "Оценки, пороги и фрагменты"),
    "exact": ("Точные правила", "Совпадения правил"),
}
STATES = {
    "detected": "Обнаружено", "incident": "Обнаружено", "confirmed": "Подтверждено",
    "llm_confirmed": "Подтверждено LLM", "llm_rejected": "Не подтверждено LLM",
    "negative": "Не обнаружено", "review": "Требуется проверка",
    "disputed": "Требуется проверка", "incomplete": "Неполная проверка",
    "diagnostic": "Диагностический сигнал",
}


def trace_sections(trace):
    sections = OrderedDict()
    arbitration = []
    for raw in trace:
        step = dict(raw)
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
            section["positive"] += int(window["positive"])
            section["review"] += int(state in {"review", "disputed", "incomplete"})
            rules = window.get("rules", [])
            section["matches"] += sum(rule.get("match_count", 0) for rule in rules)
            if rules and all(rule.get("score") is not None for rule in rules):
                section["completed"] += 1
            if window.get("llm"):
                arbitration.append({"document": step.get("document"), "start": window.get("start"),
                                    "end": window.get("end"), "state_label": window["state_label"],
                                    "llm": window["llm"]})
            windows.append(window)
        step["positive"] = sum(bool(w["positive"]) for w in windows)
        step["review"] = any(w.get("state") in {"review", "disputed", "incomplete"} for w in windows) or step.get("coverage") == "incomplete"
        step["context_matches"] = sum(r.get("match_count") or 0 for w in windows for r in w.get("rules", [])) if role == "context" else 0
        step["windows"] = windows
        section["steps"].append(step)
    result = list(sections.values())
    if arbitration:
        result.append({"role": "arbitration", "title": "Арбитраж LLM",
                       "hint": "Решения по спорным результатам", "arbitration": arbitration,
                       "incomplete": any(row["llm"].get("status") in {"unavailable", "skipped"} for row in arbitration)})
    elif any(section["role"] == "neural" for section in result):
        result.append({"role": "arbitration", "title": "Арбитраж LLM",
                       "hint": "Спорных результатов для арбитража нет", "arbitration": []})
    return result


def extraction_incomplete(rows):
    return any(row.get("status") != "ANALYZED" for row in rows)
