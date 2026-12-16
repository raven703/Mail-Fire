"""One level of category rule groups stored in the existing combination field."""
from math import isfinite

OFFICE_CATEGORY = "pack-ru2-explosive-threat"
CONTEXT_KINDS = {"keywords", "regex", "reference", "native", "visual", "semantic"}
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
    groups = [g for g in combination.get('groups', []) if g.get('rules')]
    group = document_group(groups)
    if group and group.get('role') and (group.get('role') != 'context' or not group.get('context_only', True)):
        group = {k: v for k, v in group.items() if k != 'role'}
    if group is None or group.get("role"):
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
        if role is not None and role not in ("context", "neural"):
            raise ValueError("Недопустимый этап анализа для категории.")
        if (not isinstance(rules, list) or (not rules and role not in {"context", "neural"}) or any(
                not isinstance(rule, str) or rule not in rule_ids for rule in rules)
                or len(set(rules)) != len(rules) or assigned.intersection(rules)):
            raise ValueError("Каждое правило должно принадлежать только одной группе.")
        assigned.update(rules)
        item = {"title": title.strip(), "mode": mode, "rules": rules}
        if not stages and group.get("scope") == "document" and role is None:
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
            if role == "context":
                if type(group.get("context_only", True)) is not bool:
                    raise ValueError("Некорректное назначение контекстной группы.")
                item["context_only"] = group.get("context_only", True)
            if group.get("scope") == "document":
                item["scope"] = "document"
                if mode == "priority" and group.get("legacy_priority") is True:
                    from app.detector_combination import validate
                    item.update(validate({key: group.get(key) for key in PRIORITY_KEYS},
                                         set(rules) & (enabled_ids if enabled_ids is not None else set(rule_ids))))
                    item["legacy_priority"] = True
                    clean.append(item)
                    continue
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
    category = bucket["category"]
    return ((category.get("mode") not in {"builtin", "label"} or category.get('unified_rules'))
            and bool(category.get("combination", {}).get("groups")))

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


def upgrade_groups(category, rules):
    """Convert persisted pre-stage settings during migration or import."""
    combination = category.get("combination") or {}
    stored = combination.get("groups")
    if category.get("id") == OFFICE_CATEGORY and stored != [] and not any(g.get("role") for g in stored or []):
        category = {**category, "combination": {"groups": threat_groups(combination, rules)}}
    return staged_groups(category, rules)


def staged_groups(category, rules):
    """Keep mixed logic intact when projecting rules into the editor stages."""
    combination = category.get("combination") or {}
    stored = combination.get("groups")
    if stored is None:
        stored = []
        if rules:
            group = {"title": "Правила категории", "mode": category.get("match_mode", "any"),
                     "rules": [r["id"] for r in rules], "scope": "document"}
            if group["mode"] == "priority":
                group.update({key: combination.get(key) for key in PRIORITY_KEYS})
            stored.append(group)
    kinds = {r["id"]: r["kind"] for r in rules}
    result = []
    assigned = set()
    for source in stored:
        group = dict(source)
        # Keep disabled members in persisted configuration; snapshots carry
        # only enabled rows, so do not strip unknown IDs here.
        members = group["rules"] = list(source["rules"])
        known = [kinds[key] for key in members if key in kinds]
        role = group.get("role") or ("neural" if any(k in NEURAL_KINDS for k in known) else "context")
        group["role"] = role
        if role == "context":
            # Old exact-only OR/AND categories already created findings.
            # Preserve this explicitly rather than enabling every rule.
            group.setdefault("context_only", bool(source.get("role")))
        if source.get("scope") == "document" and group["mode"] == "priority":
            group.setdefault("legacy_priority", "strong_action" not in source)
        assigned.update(members)
        result.append(group)
    for role, kinds_set, title in (("context", CONTEXT_KINDS, "Подготовка контекста"),
                                   ("neural", NEURAL_KINDS, "Нейросетевое обнаружение")):
        remaining = [r["id"] for r in rules if r["id"] not in assigned and r["kind"] in kinds_set]
        if remaining:
            target = next((g for g in result if g["role"] == role and g["mode"] != "priority"
                           and g.get("scope") != "document"), None)
            if target:
                target["rules"].extend(remaining)
            else:
                group = {"title": title, "mode": "any", "role": role, "rules": remaining}
                if role == "context":
                    group["context_only"] = True
                result.append(group)
    return result


def validate_staged_groups(value, rows):
    kinds = {r["id"]: r["kind"] for r in rows}
    enabled = {r["id"] for r in rows if r.get("enabled", True)}
    if value == [] and not enabled:
        return []
    clean = validate_groups(value, set(kinds), enabled_ids=enabled)
    if enabled - {key for group in clean for key in group["rules"]}:
        raise ValueError("Распределите все включённые правила по группам.")
    for group in clean:
        role = group.get("role")
        if role not in {"context", "neural"}:
            raise ValueError("Укажите этап каждой группы.")
        if role == "context" and any(kinds[key] not in CONTEXT_KINDS for key in group["rules"]) and not (len(clean) == 2 and {g["role"] for g in clean} == {"context", "neural"}):
            raise ValueError("Нейросетевые правила должны находиться на втором этапе.")
        if group["mode"] == "priority" and not {group["leader"], group["supporter"]} <= enabled:
            raise ValueError("Выберите два включённых детектора.")
    roles = [g.get('role') for g in clean]
    if len(set(roles)) != len(roles):
        raise ValueError('Каждый этап может встречаться только один раз.')
    return clean


STAGE_TITLES = {"context": "Подготовка контекста", "neural": "Нейросетевое обнаружение"}


def fixed_groups(category, rows):
    """Two editable stages. Keep existing decisions, assign new rules left.

    Never silently merge independent legacy groups: their OR/AND/priority
    decisions could change. Existing analysis stays intact in that case.
    """
    stored = (category.get("combination") or {}).get("groups")
    if stored is None or any(not group.get('role') for group in stored):
        stored = staged_groups(category, rows)
    by_role = {}
    live = {row["id"] for row in rows}
    for group in stored:
        role = group.get("role")
        if role not in STAGE_TITLES or role in by_role:
            raise ValueError("Существующая конфигурация содержит несколько групп одного этапа. "
                             "Нельзя объединить их автоматически без изменения логики обнаружения.")
        by_role[role] = {**group, "rules": [key for key in group["rules"] if key in live]}
    groups = []
    for role, title in STAGE_TITLES.items():
        group = by_role.get(role)
        if group is None:
            group = {"title": title, "role": role, "mode": "any", "rules": []}
            if role == "context":
                group["context_only"] = True
        groups.append(group)
    assigned = {key for group in groups for key in group["rules"]}
    groups[0]["rules"].extend(row["id"] for row in rows if row["id"] not in assigned)
    return groups


def validate_fixed_groups(value, rows):
    if (not isinstance(value, list) or len(value) != 2 or
            not all(isinstance(group, dict) for group in value) or
            [group.get("role") for group in value] != ["context", "neural"]):
        raise ValueError("Необходимы ровно две группы: подготовка контекста и нейросетевое обнаружение.")
    return validate_staged_groups(value, rows)


def effective_groups(category, rows):
    # A blank stage is an editor setting, not an additional analysis route.
    # In particular it must not change document scope, OCR or subject coverage.
    enabled = {row["id"] for row in rows if row.get("enabled", True)}
    return [group for group in staged_groups(category, rows) if enabled.intersection(group["rules"])]
