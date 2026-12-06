from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models.fields.json import KeyTextTransform

SCHEDULE = "9f644100-0000-4000-8000-000000000004"


def seed(apps, schema_editor):
    alias = schema_editor.connection.alias
    schedules = apps.get_model("pipeline", "PeriodicSchedule").objects.using(alias)
    settings = apps.get_model("records", "Setting").objects.using(alias)
    legacy = settings.filter(pk="retention").values_list("value", flat=True).first() or {}
    custom = {field: value for field in ("metrics_days", "logs_days")
              if type(value := legacy.get(field)) is int and 1 <= value <= 36500 and value != 30}
    config, _ = settings.get_or_create(pk="technical_retention", defaults={"value": custom})
    interval = config.value.get("interval_minutes", 60)
    if type(interval) is not int or not 15 <= interval <= 10080:
        interval = 60
    schedules.get_or_create(pk=SCHEDULE, defaults={
        "kind": "maintenance.technical_retention", "interval_seconds": interval * 60,
        "enabled": config.value.get("mode") != "off",
    })


def unseed(apps, schema_editor):
    alias = schema_editor.connection.alias
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(alias).filter(pk=SCHEDULE).delete()


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("pipeline", "0007_analysis_terminal_messages"), ("records", "0013_merge_deployed_category_risk")]
    operations = [
        AddIndexConcurrently(model_name="workitem", index=models.Index(
            fields=["finished_at", "id"], name="work_retention_finished_idx",
            condition=models.Q(status__in=["DONE", "DEAD"]),
        )),
        AddIndexConcurrently(model_name="workitem", index=models.Index(
            KeyTextTransform("message_id", "payload"), name="work_unresolved_mail_idx",
            condition=~models.Q(status="DONE"),
        )),
        AddIndexConcurrently(model_name="attempt", index=models.Index(
            fields=["job"], name="attempt_open_job_idx", condition=models.Q(finished_at__isnull=True),
        )),
        migrations.RunPython(seed, unseed, atomic=True),
    ]
