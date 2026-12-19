from django.db import migrations

SCHEDULE = "9f644100-0000-4000-8000-000000000006"


def seed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).get_or_create(
        pk=SCHEDULE, defaults={"kind": "maintenance.communications", "interval_seconds": 30},
    )


def unseed(apps, schema_editor):
    apps.get_model("pipeline", "PeriodicSchedule").objects.using(schema_editor.connection.alias).filter(pk=SCHEDULE).delete()


class Migration(migrations.Migration):
    dependencies = [("pipeline", "0009_mail_thread_schedule"), ("records", "0029_communication_catalog")]
    operations = [migrations.RunPython(seed, unseed)]
