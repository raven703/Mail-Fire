"""Persist the staged group contract; leave rules, models and native categories intact."""
from django.db import migrations


def convert(apps, schema_editor):
    from app.rule_groups import upgrade_groups, validate_staged_groups
    Category = apps.get_model("records", "Category")
    Rule = apps.get_model("records", "CategoryRule")
    alias = schema_editor.connection.alias
    WorkItem = apps.get_model("pipeline", "WorkItem")
    if WorkItem.objects.using(alias).filter(
        kind__in=("horizon.infer", "llm.infer", "ml.infer", "neural.infer",
                  "analysis.grouped", "neural.grouped", "llm.grouped"),
        status__in=("PENDING", "RUNNING"),
    ).exists():
        raise ValueError("Дождитесь завершения активных заданий обнаружения перед обновлением.")
    for category in Category.objects.using(alias).filter(mode__in=("custom", "rules", "ml")).iterator():
        rows = list(Rule.objects.using(alias).filter(category_id=category.pk, deleted_at__isnull=True)
                    .order_by("priority", "created_at", "id").values("id", "kind", "enabled"))
        groups = upgrade_groups({"id": category.pk, "match_mode": category.match_mode,
                                "combination": category.combination}, rows)
        # Deleted rules are no longer active group members. Keep disabled rules
        # and all decision parameters. Invalid existing priority bindings must
        # be corrected before deployment, never silently changed to OR.
        live = {row["id"] for row in rows}
        for group in groups:
            group["rules"] = [key for key in group["rules"] if key in live]
        try:
            groups = validate_staged_groups(groups, rows)
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"Category {category.pk}: {exc}") from exc
        category.combination = {"groups": groups}
        category.match_mode = "any"
        category.save(using=alias, update_fields=["combination", "match_mode"])


class Migration(migrations.Migration):
    dependencies = [("records", "0014_repair_missing_inference_artifacts"), ("pipeline", "0001_initial")]
    operations = [migrations.RunPython(convert)]
