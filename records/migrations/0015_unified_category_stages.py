"""Persist the staged group contract; leave rules, models and native categories intact."""
from django.db import migrations


def convert(apps, schema_editor):
    from app.rule_groups import staged_groups
    Category = apps.get_model("records", "Category")
    Rule = apps.get_model("records", "CategoryRule")
    alias = schema_editor.connection.alias
    for category in Category.objects.using(alias).filter(mode__in=("custom", "rules", "ml")).iterator():
        rows = list(Rule.objects.using(alias).filter(category_id=category.pk, deleted_at__isnull=True)
                    .order_by("priority", "created_at", "id").values("id", "kind", "enabled"))
        groups = staged_groups({"id": category.pk, "match_mode": category.match_mode,
                                "combination": category.combination}, rows)
        # Preserve old logical membership, thresholds and scope. No rule/model
        # row is modified. Invalid pre-existing configurations remain visible
        # for correction rather than being silently normalized to OR.
        category.combination = {"groups": groups}
        category.match_mode = "any"
        category.save(using=alias, update_fields=["combination", "match_mode"])


class Migration(migrations.Migration):
    dependencies = [("records", "0014_repair_missing_inference_artifacts")]
    operations = [migrations.RunPython(convert)]
