from django.db import migrations

SCHEDULE = "9f644100-0000-4000-8000-000000000008"


def seed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).get_or_create(
        pk=SCHEDULE, defaults={"kind": "maintenance.ueba", "interval_seconds": 20, "enabled": False},
    )


def unseed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).filter(pk=SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [("pipeline", "0011_directory_sync_schedule"), ("records", "0031_ueba")]
    operations = [migrations.RunPython(seed, unseed)]
