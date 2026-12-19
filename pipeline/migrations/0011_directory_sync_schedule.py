from django.db import migrations

SCHEDULE = "9f644100-0000-4000-8000-000000000007"


def seed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).get_or_create(
        pk=SCHEDULE, defaults={"kind": "maintenance.directory_sync", "interval_seconds": 60},
    )


def unseed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).filter(pk=SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [("pipeline", "0010_communication_schedule"), ("records", "0030_directory_sources")]
    operations = [migrations.RunPython(seed, unseed)]
