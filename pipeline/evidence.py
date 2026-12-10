"""Snapshot ORM configuration; evaluate proven algorithms in secret-free sandbox."""

from records.models import Category, CategoryRule, Reference, Setting
from app.rule_groups import detection_combination


def configuration():
    settings = {row.pk: row.value for row in Setting.objects.filter(pk__in=["normalizer", "detectors", "semantic_detection", "horizon_detection"])}
    groups = {}
    for rule in CategoryRule.objects.filter(enabled=True, category__active=True).select_related("category").order_by(
        "priority", "created_at", "id"
    ):
        category = rule.category
        bucket = groups.setdefault(category.pk, {
            "category": detection_combination({"id": category.pk, "name": category.name, "mode": category.mode,
                         "match_mode": category.match_mode, "combination": category.combination,
                         "base_risk": category.base_risk}),
            "rules": [],
        })
        bucket["rules"].append({
            "id": rule.pk, "kind": rule.kind, "title": rule.title, "risk": rule.risk, "config": rule.config,
            "inherit_risk": rule.inherit_risk,
            "version": str(rule.created_at.isoformat()),
        })
    from app.rule_groups import OFFICE_CATEGORY
    threat = Category.objects.filter(pk=OFFICE_CATEGORY, active=True).first()
    if threat and threat.pk not in groups:
        groups[threat.pk] = {"category": {"id": threat.pk, "name": threat.name,
            "mode": threat.mode, "match_mode": threat.match_mode, "combination": threat.combination,
            "base_risk": threat.base_risk}, "rules": []}
    return {
        "inactive_categories": list(Category.objects.filter(active=False).values_list("pk", flat=True)),
        "settings": settings,
        "groups": list(groups.values()),
        "references": list(Reference.objects.values("id", "text", "fingerprint")),
    }

def without_grouped(config):
    from app.rule_groups import grouped
    return {**config, "groups": [bucket for bucket in config.get("groups", []) if not grouped(bucket)]}
