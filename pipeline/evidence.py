"""Snapshot ORM configuration; evaluate proven algorithms in secret-free sandbox."""

from records.models import Attachment, Category, CategoryRule, Content, Reference, Setting
from app.rule_groups import effective_groups
from pipeline.smtp_config import internal_domains


def configuration():
    settings = {row.pk: row.value for row in Setting.objects.filter(pk__in=["normalizer", "detectors", "semantic_detection", "horizon_detection", "visual_detection"])}
    groups = {}
    all_rows = {}
    for rule in CategoryRule.objects.filter(category__active=True).select_related("category").order_by(
        "priority", "created_at", "id"
    ):
        category = rule.category
        all_rows.setdefault(category.pk, []).append({"id": rule.pk, "kind": rule.kind, "enabled": rule.enabled})
        if not rule.enabled:
            continue
        bucket = groups.setdefault(category.pk, {
            "category": {"id": category.pk, "name": category.name, "mode": category.mode,
                         "match_mode": category.match_mode, "combination": category.combination,
                         "base_risk": category.base_risk, "mail_directions": category.mail_directions},
            "rules": [],
        })
        bucket['category'].update(unified_rules=category.unified_rules,
                                  override_builtin_risk=category.override_builtin_risk)
        bucket["rules"].append({
            "id": rule.pk, "kind": rule.kind, "title": rule.title, "risk": rule.risk, "config": rule.config,
            "inherit_risk": rule.inherit_risk,
            "version": str(rule.created_at.isoformat()),
        })
    for bucket in groups.values():
        category = bucket["category"]
        if category["mode"] in {"custom", "rules", "ml"} or category.get('unified_rules'):
            category["combination"] = {"groups": effective_groups(category, all_rows[category["id"]])}
            category["match_mode"] = "any"
    return {
        'explicit_native_rules': True,
        'explicit_ml_bindings': True,
        'internal_domains': internal_domains(),
        "builtin_mail_directions": dict(Category.objects.filter(active=True, mode="builtin", unified_rules=False)
            .exclude(mail_directions=[]).values_list("pk", "mail_directions")),
        "inactive_categories": list(Category.objects.filter(active=False).values_list("pk", flat=True)),
        "settings": settings,
        "groups": list(groups.values()),
        "references": list(Reference.objects.values("id", "text", "fingerprint")),
    }

def without_grouped(config):
    from app.rule_groups import grouped
    return {**config, "groups": [bucket for bucket in config.get("groups", []) if not grouped(bucket)]}


def same_generation(message, source):
    return (message.status != "PENDING" and message.content_id
            and message.content.text == source.text
            and message.content.analysis.get("analysis_generation") == source.analysis.get("analysis_generation")
            and message.content.analysis.get("configuration_snapshot") == source.analysis.get("configuration_snapshot"))


def snapshot_attachments(message):
    """Retain the previous attachment evidence before reanalysis replaces rows."""
    if message.content_id:
        previous = Content.objects.select_for_update().get(pk=message.content_id)
        if "attachment_snapshot" not in previous.analysis:
            previous.analysis = {**previous.analysis, "attachment_snapshot": list(
                Attachment.objects.filter(message=message).order_by("pk").values(
                    "id", "blob_sha_ref_id", "name", "mime", "text", "status", "details",
                )
            )}
            previous.save(update_fields=["analysis"])
