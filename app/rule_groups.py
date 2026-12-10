"""One level of category rule groups stored in the existing combination field."""
from math import isfinite

OFFICE_CATEGORY = "pack-ru2-explosive-threat"
CONTEXT_KINDS = {"keywords", "regex"}
NEURAL_KINDS = {"ml", "horizon", "llm"}
ACTIONS = {"incident", "review", "diagnostic"}
DEFAULT_THREAT_CRITERION = "Определить наличие угрозы взрыва или минирования с учётом контекста."
PRIORITY_KEYS = ("leader", "supporter", "upper", "lower", "support_threshold")


def document_group(groups):
    if len(groups) == 1 and groups[0].get("scope") == "document":
        return groups[0]
    return None


def detection_combination(category):
    """Keep the original detector routing and snapshot for a document group."""
    combination = category["combination"]
    group = document_group(combination.get("groups", []))
    if group is None:
        return category
    settings = {key: group[key] for key in PRIORITY_KEYS} if group["mode"] == "priority" else {}
    return {**category, "match_mode": group["mode"], "combination": settings}


def validate_groups(value, rule_ids, *, stages=False, enabled_ids=None):
    if not isinstance(value, list) or not 1 <= len(value) <= 24:
        raise ValueError("Добавьте от 1 до 24 групп.")
    assigned = set()
    clean = []
    for group in value:
        if not isinstance(group, dict):
            raise ValueError("Некорректная группа.")
        title, mode, rules = (group.get(k) for k in ("title", "mode", "rules"))
        if not isinstance(title, str) or not title.strip() or len(title) > 160 or mode not in ("any", "all", "priority"):
            raise ValueError("Укажите название и режим каждой группы.")
        role = group.get("role")
        if role is not None and (not stages or role not in ("context", "neural")):
            raise ValueError("Недопустимый этап анализа для категории.")
        if (not isinstance(rules, list) or (not rules and role != "context") or any(
                not isinstance(rule, str) or rule not in rule_ids for rule in rules)
                or len(set(rules)) != len(rules) or assigned.intersection(rules)):
            raise ValueError("Каждое правило должно принадлежать только одной группе.")
        assigned.update(rules)
        item = {"title": title.strip(), "mode": mode, "rules": rules}
        if not stages and group is document_group(value):
            if enabled_ids is not None and enabled_ids - set(rules):
                raise ValueError("Распределите все включённые правила по группам.")
            if mode == "priority":
                from app.detector_combination import validate
                item.update(validate({key: group.get(key) for key in PRIORITY_KEYS},
                                     set(rules) & (enabled_ids if enabled_ids is not None else set(rule_ids))))
            clean.append({**item, "scope": "document"})
            continue
        if role:
            item["role"] = role
        if mode == "priority":
            leader, supporter = group.get("leader"), group.get("supporter")
            if leader not in rules or supporter not in rules or leader == supporter or len(rules) != 2:
                raise ValueError("Приоритетная группа требует два разных правила.")
            thresholds = {key: group.get(key) for key in ("lower", "upper", "support_threshold", "llm_threshold")}
            if any(type(n) not in (int, float) or not isfinite(n) or not 0 < n <= 1
                   for n in thresholds.values()) or thresholds["lower"] > thresholds["upper"]:
                raise ValueError("Пороги должны быть больше 0 и не выше 1. Нижний порог не выше верхнего.")
            action = group.get("strong_action")
            if action not in ("incident", "review", "diagnostic") or type(group.get("llm")) is not bool:
                raise ValueError("Выберите действие при одиночном сигнале.")
            criterion = group.get("llm_criterion", "")
            if not isinstance(criterion, str) or len(criterion) > 2000 or (group["llm"] and not criterion.strip()):
                raise ValueError("Укажите критерий оценки для LLM.")
            item.update(leader=leader, supporter=supporter, strong_action=action,
                        llm=group["llm"], llm_criterion=criterion.strip(), **thresholds)
            if isinstance(group.get("llm_model"), str):
                item["llm_model"] = group["llm_model"]
        clean.append(item)
    return clean


def grouped(bucket):
    return bucket["category"]["id"] == OFFICE_CATEGORY or bool(bucket["category"].get("combination", {}).get("groups"))


def threat_groups(combination, rules):
    """Project legacy groups onto the two fixed stages without modifying the DB."""
    groups = combination.get("groups", [])
    context = [r["id"] for r in rules if r["kind"] in CONTEXT_KINDS]
    neural = [r["id"] for r in rules if r["kind"] in NEURAL_KINDS]
    def ordered(ids, role):
        prior = next((g.get("rules", []) for g in groups if g.get("role") == role), [])
        return [i for i in prior if i in ids] + [i for i in ids if i not in prior]
    context = ordered(context, "context")
    neural = ordered(neural, "neural")
    old = next((g for g in groups if g.get("role") == "neural"), None)
    if old is None:
        old = next((g for g in groups if g.get("mode") == "priority" and
                    {g.get("leader"), g.get("supporter")} <= set(neural)), {})
    if not old and {"leader", "supporter"} <= combination.keys():
        old = dict(combination, mode="priority")
    detection = {**old, "title": "Нейросетевое обнаружение", "role": "neural",
                 "rules": neural, "mode": "priority" if old.get("mode") == "priority" else "any"}
    if detection["mode"] == "priority":
        detection.update(llm=True, strong_action="review")
        # Use the currently connected LLM, not a stored model name.
        detection["llm_model"] = ""
        detection.setdefault("llm_threshold", .75)
        if not detection.get("llm_criterion"):
            detection["llm_criterion"] = DEFAULT_THREAT_CRITERION
    return [{"title": "Подготовка контекста", "role": "context", "mode": "any", "rules": context}, detection]


def validate_threat_groups(value, rules):
    if not isinstance(value, list) or len(value) != 2 or not all(isinstance(g, dict) for g in value):
        raise ValueError("Необходимы два этапа анализа.")
    if [g.get("role") for g in value] != ["context", "neural"]:
        raise ValueError("Неверные этапы анализа.")
    context, neural = value
    expected = threat_groups({}, rules)
    enabled = {r["id"] for r in rules if r.get("enabled", True)}
    for group, target in zip(value, expected):
        members = group.get("rules")
        allowed = set(target["rules"])
        if (not isinstance(members, list) or any(not isinstance(i, str) for i in members)
                or len(members) != len(set(members)) or not allowed.intersection(enabled) <= set(members) <= allowed):
            raise ValueError("Тип правила не соответствует этапу анализа.")
    active = {r["id"] for r in rules if r["kind"] in NEURAL_KINDS and r.get("enabled", True)}
    if not active:
        raise ValueError("Добавьте хотя бы одно включённое нейросетевое правило.")
    if any(r["kind"] not in CONTEXT_KINDS | NEURAL_KINDS and r.get("enabled", True) for r in rules):
        raise ValueError("Отключите правила, не поддерживаемые двухэтапным анализом.")
    if context.get("mode") != "any" or neural.get("mode") not in ("any", "priority"):
        raise ValueError("Допустимы OR и приоритетное обнаружение.")
    if neural["mode"] == "priority":
        leader, supporter = neural.get("leader"), neural.get("supporter")
        if (len(active) != 2 or not isinstance(leader, str) or not isinstance(supporter, str)
                or active != {leader, supporter}):
            raise ValueError("Выберите два включённых детектора: ведущий и подтверждающий.")
        # Arbitration is automatic if an allowed LLM is available, otherwise skipped.
        neural = {**neural, "llm": True, "strong_action": "review", "llm_model": "",
                  "rules": [i for i in neural["rules"] if i in active]}
        neural.setdefault("llm_threshold", .75)
        if not neural.get("llm_criterion"):
            neural["llm_criterion"] = DEFAULT_THREAT_CRITERION
        value = [context, neural]
    return validate_groups(value, {r["id"] for r in rules}, stages=True)


def threat_rule_error(combination, rows):
    active = {r["id"] for r in rows if r.get("enabled") and r["kind"] in NEURAL_KINDS}
    if not active:
        return "Необходимо хотя бы одно включённое нейросетевое правило."
    if any(r.get("enabled") and r["kind"] not in CONTEXT_KINDS | NEURAL_KINDS for r in rows):
        return "Допустимы только правила подготовки контекста и нейросетевого обнаружения."
    group = threat_groups(combination, rows)[1]
    if group["mode"] == "priority" and (len(active) != 2 or active != {group.get("leader"), group.get("supporter")}):
        return "Сначала измените ведущий и подтверждающий детекторы или выберите OR в настройках обнаружения."
    return ""
