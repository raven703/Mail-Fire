"""One level of category rule groups stored in the existing combination field."""
from math import isfinite

OFFICE_CATEGORY = "pack-ru2-explosive-threat"
ACTIONS = {"incident", "review", "diagnostic"}


def validate_groups(value, rule_ids):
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
        if (not isinstance(rules, list) or not rules or any(
                not isinstance(rule, str) or rule not in rule_ids for rule in rules)
                or len(set(rules)) != len(rules) or assigned.intersection(rules)):
            raise ValueError("Каждое правило должно принадлежать только одной группе.")
        assigned.update(rules)
        item = {"title": title.strip(), "mode": mode, "rules": rules}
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
        clean.append(item)
    return clean


def grouped(bucket):
    return bool(bucket["category"].get("combination", {}).get("groups"))
